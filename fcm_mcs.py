"""MCS push listener for MB Bank realtime nudges — runs inside the bot process.

Chain (all links verified live 2026-11-17, see .fcm_credentials.json + memory):
  1. GCM checkin + c2dm/register3 + FIS installations + fcmregistrations
     -> FCM token (done once; _fcm_v2d_test.py refreshes it)
  2. Bank accepts token via registerPushMessages {acctNo, otp, deviceToken}
     (otp = SMS OTP via /retail_web/common/generateSMSOTP — blocked on SMS delivery)
  3. THIS module: MCS socket mtalk.google.com:5228 (protocol verified: LoginResponse OK)

Behaviour:
  - daemon thread, reconnect w/ backoff (Google closes idle MCS ~27min; we send
    HeartbeatPing every 4 min — tag 4, empty payload)
  - on any DataMessageStanza / MessageStanza carrying our app category or any
    notification for our token -> call on_push() (thread-safe cb, e.g. tracker.kick)
  - status() for diagnostics; safe to start even when credentials incomplete
    (it will log and idle).

Usage (inside bot):
    from fcm_mcs import McsListener
    listener = McsListener(on_push=tracker.kick, log=tracker._flog)
    listener.start()          # non-blocking
    ...
    listener.stop()

No third-party deps (hand-rolled protobuf wire, stdlib ssl).
"""
from __future__ import annotations

import base64
import json
import socket
import ssl
import struct
import threading
import time
import traceback
from pathlib import Path

MCS_HOST = "mtalk.google.com"
MCS_PORT = 5228
MCS_VERSION = 41

# packet tags (mcs.proto, push_receiver source)
TAG_HEARTBEAT_PING = 4
TAG_HEARTBEAT_ACK = 5
TAG_LOGIN_REQUEST = 2
TAG_LOGIN_RESPONSE = 3
TAG_CLOSE = 1
TAG_DATA_STANZA = 6
TAG_MESSAGE_STANZA = 7

HEARTBEAT_SECONDS = 240          # < NAT idle; Google closes ~27min
RECONNECT_BASE = 5.0
RECONNECT_MAX = 300.0

DEFAULT_CREDS = Path(__file__).with_name(".fcm_credentials.json")


# ---------------------------------------------------------------- protobuf wire

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _len_field(field: int, data: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(data)) + data


def _var_field(field: int, n: int) -> bytes:
    return _tag(field, 0) + _varint(n)


def _read_varint(sock) -> int:
    shift = res = 0
    while True:
        b = sock.recv(1)
        if not b:
            raise ConnectionError("MCS eof while reading varint")
        res |= (b[0] & 0x7F) << shift
        if not (b[0] & 0x80):
            return res
        shift += 7


def _read_packet(sock) -> tuple[int, bytes]:
    ver = sock.recv(1)
    if not ver:
        raise ConnectionError("MCS eof (header)")
    tg = sock.recv(1)
    if not tg:
        raise ConnectionError("MCS eof (tag)")
    ln = _read_varint(sock)
    buf = bytearray()
    while len(buf) < ln:
        chunk = sock.recv(ln - len(buf))
        if not chunk:
            raise ConnectionError("MCS eof in body")
        buf.extend(chunk)
    return tg[0], bytes(buf)


def _parse_fields(buf: bytes) -> dict[int, list]:
    out: dict[int, list] = {}
    i = 0
    while i < len(buf):
        key = 0
        shift = 0
        while True:
            b = buf[i]; i += 1
            key |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        field, wire = key >> 3, key & 7
        if wire == 0:
            v = 0; shift = 0
            while True:
                b = buf[i]; i += 1
                v |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
        elif wire == 2:
            ln = 0; shift = 0
            while True:
                b = buf[i]; i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            v = buf[i:i + ln]; i += ln
        elif wire == 5:
            v = buf[i:i + 4]; i += 4
        elif wire == 1:
            v = buf[i:i + 8]; i += 8
        else:
            raise ValueError(f"bad wire type {wire}")
        out.setdefault(field, []).append(v)
    return out


def _build_login(android_id: int, security_token: str) -> bytes:
    body = b"".join([
        _len_field(1, b"chrome-63.0.3234.0"),        # id  (chrome-63 checkin identity)
        _len_field(2, b"mcs.android.com"),           # domain
        _len_field(4, str(android_id).encode()),     # user
        _len_field(5, str(android_id).encode()),     # resource
        _len_field(6, str(security_token).encode()),  # auth_token (AidLogin)
        _var_field(7, 2),                            # auth_service = AidLogin
        _len_field(9, b""),                          # received_persistent_id
        _var_field(12, 1),                           # use_rmq2
        _len_field(13, b""),                         # account_id
    ])
    return bytes([MCS_VERSION, TAG_LOGIN_REQUEST]) + _varint(len(body)) + body


def _heartbeat_ping() -> bytes:
    # HeartbeatPing: last_stream_id_received=1, status=2; empty is fine per proto
    return bytes([MCS_VERSION, TAG_HEARTBEAT_PING, 0])


class McsListener:
    """Background MCS listener. on_push(payload_dict|None) called on any data stanza."""

    def __init__(self, on_push, log=None, creds_path: Path = DEFAULT_CREDS):
        self.on_push = on_push
        self._log = log or (lambda *a: None)
        self._creds_path = Path(creds_path)
        self._creds: dict | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.state = "init"           # init|no-creds|listening|reconnecting|stopped|error
        self.last_event = ""
        self.last_event_at = 0.0
        self.packets = 0

    # ------------------------------------------------------------------ api
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            self._log("info", "MCS listener đã chạy")
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mcs-listener", daemon=True)
        self._thread.start()
        self._log("info", "MCS listener thread started")

    def stop(self) -> None:
        self._stop.set()
        self.state = "stopped"
        self._log("info", "MCS listener stop requested")

    def status(self) -> dict:
        return {
            "state": self.state,
            "last_event": self.last_event,
            "last_event_age_s": round(time.time() - self.last_event_at, 1) if self.last_event_at else None,
            "packets": self.packets,
        }

    # -------------------------------------------------------------- internals
    def _load_creds(self) -> bool:
        try:
            c = json.loads(self._creds_path.read_text(encoding="utf-8"))
            for k in ("android_id", "security_token"):
                if not c.get(k):
                    raise KeyError(k)
            self._creds = c
            return True
        except Exception as e:
            self.state = "no-creds"
            self._log("warn", f"MCS creds chưa sẵn sàng ({e}); listener idle")
            return False

    def _run(self) -> None:
        backoff = RECONNECT_BASE
        while not self._stop.is_set():
            if not self._load_creds():
                self._stop.wait(60.0)
                continue
            try:
                self._connect_loop()
                backoff = RECONNECT_BASE
            except Exception as e:
                self.state = "reconnecting"
                self._log("warn", f"MCS lỗi: {type(e).__name__} {e}; reconnect sau {backoff:.0f}s")
                if self._stop.wait(backoff):
                    return
                backoff = min(RECONNECT_MAX, backoff * 2)

    def _connect_loop(self) -> None:
        creds = self._creds
        aid = int(creds["android_id"])
        stok = str(creds["security_token"])

        ctx = ssl.create_default_context()
        raw = socket.create_connection((MCS_HOST, MCS_PORT), timeout=20)
        raw.settimeout(30)
        tls = ctx.wrap_socket(raw, server_hostname=MCS_HOST)
        tls.settimeout(30)
        try:
            tls.sendall(_build_login(aid, stok))
            tg, buf = _read_packet(tls)
            if tg == TAG_CLOSE:
                raise ConnectionError("MCS login bị từ chối (Close)")
            if tg != TAG_LOGIN_RESPONSE:
                raise ConnectionError(f"MCS packet đầu tiên không phải LoginResponse (tag={tg})")
            self.state = "listening"
            self._log("info", "MCS đăng nhập OK — chờ push ngân hàng")

            last_hb = time.time()
            tls.settimeout(60)
            while not self._stop.is_set():
                if time.time() - last_hb >= HEARTBEAT_SECONDS:
                    tls.sendall(_heartbeat_ping())
                    last_hb = time.time()
                try:
                    tg2, buf2 = _read_packet(tls)
                except (socket.timeout, ssl.SSLError):
                    continue
                self.packets += 1
                self.last_event = f"tag{tg2}"
                self.last_event_at = time.time()
                if tg2 == TAG_DATA_STANZA or tg2 == TAG_MESSAGE_STANZA:
                    self._handle_stanza(buf2)
                elif tg2 == TAG_CLOSE:
                    raise ConnectionError("MCS server Close")
                elif tg2 == TAG_HEARTBEAT_PING:
                    # must answer ping with ack (tag5); empty ack ok
                    tls.sendall(bytes([MCS_VERSION, TAG_HEARTBEAT_ACK, 0]))
        finally:
            try:
                tls.close()
            except Exception:
                pass

    def _handle_stanza(self, buf: bytes) -> None:
        """Extract appData k/v + raw payload, then notify. Decryption (http_ece)
        chỉ cần khi bank gửi payload webpush-encrypted; nudge chỉ cần SỰ KIỆN."""
        info: dict = {}
        try:
            fields = _parse_fields(buf)
            appdata = []
            for ad in fields.get(5, []):
                adf = _parse_fields(ad)
                k = adf.get(1, [b""])[0].decode("utf-8", "replace")
                v = adf.get(2, [b""])[0].decode("utf-8", "replace")
                appdata.append({k: v})
            info["app_data"] = appdata
            info["category"] = fields.get(4, [b""])[0].decode("utf-8", "replace")
            info["from"] = fields.get(2, [b""])[0].decode("utf-8", "replace")
            if 12 in fields:
                info["raw_len"] = len(fields[12][0])
        except Exception:
            self._log("warn", "MCS parse lỗi:\n" + traceback.format_exc(limit=3))
        self._log("info", f"MCS DATA: {json.dumps(info, ensure_ascii=False)[:300]}")
        try:
            self.on_push(info)
        except Exception:
            self._log("warn", "on_push callback lỗi:\n" + traceback.format_exc(limit=3))


# ------------------------------------------------------------------- self-test
if __name__ == "__main__":
    import sys as _sys
    ev = threading.Event()

    def cb(info):
        print("PUSH:", info)

    def _print_log(lvl, msg):
        _sys.stdout.buffer.write((f"[{lvl}] {msg}\n").encode("utf-8", "replace"))
        _sys.stdout.buffer.flush()

    l = McsListener(on_push=cb, log=_print_log)
    l.start()
    print("listener started; status:", l.status())
    for _ in range(12):
        time.sleep(5)
        print("status:", l.status())
    l.stop()
