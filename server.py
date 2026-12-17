"""Health endpoint plus the phone-side nudge receiver.

The MB app on the operator's phone receives the bank's FCM push; an
automation app (iOS Shortcuts / Macrodroid) forwards that notification as a
request to /nudge, which wakes the tracker's poll loop immediately - the
same fetch-after-push chain the native app uses, minus FCM itself.

Nudge auth: send ``Authorization: Bearer <NUDGE_TOKEN>`` or the ``X-Nudge-Token``
header. The legacy ``k`` query parameter remains accepted for deployed senders;
prefer headers so tokens are not written to URL/proxy logs.
"""

import os
import secrets
import threading

from flask import Flask, abort, jsonify, request

app = Flask("")

# The tracker instance registers itself here from main.on_ready so the HTTP
# thread can wake the asyncio loop through tracker.kick() (thread-safe: it
# only sets an asyncio.Event via loop.call_soon_threadsafe).
TRACKER = {"ref": None}


def register_tracker(tracker) -> None:
    TRACKER["ref"] = tracker


def _nudge_token() -> str:
    # Cache once: a random default must stay stable for the whole process,
    # and .env may not be loaded yet when the HTTP thread starts.
    global _TOKEN_CACHE
    if _TOKEN_CACHE is None:
        try:
            from dotenv import load_dotenv

            load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"), override=True)
        except Exception:
            pass
        _TOKEN_CACHE = os.environ.get("NUDGE_TOKEN") or secrets.token_hex(16)
    return _TOKEN_CACHE


_TOKEN_CACHE = None


def _authenticated() -> bool:
    """Authenticate without putting the token in the request URL."""
    expected = _nudge_token()
    authorization = request.headers.get("Authorization", "")
    scheme, _, credential = authorization.partition(" ")
    supplied = credential if scheme.lower() == "bearer" else request.headers.get("X-Nudge-Token", "")
    if not supplied:
        # Backwards compatibility for already-configured phone shortcuts.
        supplied = request.args.get("k", "")
    return bool(supplied) and secrets.compare_digest(supplied, expected)


@app.route("/")
def main():
    return "Bot ready!"


@app.route("/nudge", methods=["POST", "GET"])
def nudge():
    if not _authenticated():
        abort(403)
    tracker = TRACKER["ref"]
    if tracker is None:
        return jsonify(ok=False, error="tracker chưa sẵn sàng"), 503
    tracker.kick()
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# Full-content push channel: the Android device forwards the MB app's own
# notification (title + body - the bank composes amount/description/counterparty
# into the FCM payload, so the tray shows it even when the app is dead).
# The phone posts it here; /push_tx parses it into a Transaction-shaped dict
# and hands it to the Discord layer, which dedupes against the polling path
# by refNo/docId.
PUSH_TX = {"handler": None}


def register_push_tx_handler(handler) -> None:
    """main.py registers an async callable(transactions: list[dict]) -> None."""
    PUSH_TX["handler"] = handler


_VND_RE = r"(\d[\d.,]*)\s*(VND|vnd|đ|VNĐ)"


def parse_push_notification(title: str, body: str) -> dict | None:
    """Extract a transaction dict from an MB notification's title+body.

    Evidence for the shapes handled here: tracker.log rows carry the same
    segments the tray shows - "GD: +20,000VND ... |SD: ...|TU: ...|ND: ...".
    Returns None when the text does not look like a transaction notification.
    """
    import re

    text = f"{title}\n{body}"
    # amount: signed number + currency
    m = re.search(r"([+-]?)\s*(\d[\d.,]*)\s*(?:VND|vnd|đ|VNĐ)", text)
    if not m:
        return None
    sign = -1 if m.group(1) == "-" else 1
    raw = m.group(2).replace(".", "").replace(",", "")
    try:
        amount = sign * int(raw)
    except ValueError:
        return None

    # segments the bank uses in its own inbox rows
    def seg(name: str) -> str:
        mm = re.search(rf"{name}:\s*([^|\n]+)", text)
        return mm.group(1).strip() if mm else ""

    gd = seg("GD")
    sd = seg("SD")
    tu = seg("TU") or seg("DEN") or seg("từ")
    nd = seg("ND") or body
    # account mask: "TK 00xxx456" pattern
    tk = re.search(r"[Tt][Kk]\s*([\dxX*]{6,14})", text)
    mask = tk.group(1) if tk else ""

    # refNo when the notification carries one (Android tray often shows it)
    ref = re.search(r"\b(FT\d{12,16}|[A-Z]{2,4}\d{12,16})\b", text)

    from datetime import datetime

    when = datetime.now()
    md = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})\s+(\d{1,2}:\d{2}(?::\d{2})?)", text)
    stamp = f"{when.strftime('%d/%m/%Y')} {when.strftime('%H:%M:%S')}"
    if md:
        d, t = md.group(1), md.group(2)
        if len(d.split("/")[2]) == 2:
            d = d[:6] + "20" + d[6:]
        stamp = f"{d} {t if t.count(':') == 2 else t + ':00'}"

    return {
        "postingDate": stamp,
        "transactionDate": stamp,
        "accountNo": mask,
        "creditAmount": str(abs(amount)) if amount > 0 else "0",
        "debitAmount": str(abs(amount)) if amount < 0 else "0",
        "currency": "VND",
        "description": nd or gd,
        "addDescription": f"push:{title}",
        "availableBalance": sd or "0",
        "beneficiaryAccount": tu,
        "refNo": ref.group(1) if ref else "",
        "benAccountName": tu,
        "bankName": "",
        "benAccountNo": tu,
        "dueDate": "",
        "docId": "",
        "transactionType": "PUSH_TRAY",
        "pos": "",
        "tracingType": "",
        "_source": "android-push",
    }


@app.route("/push_tx", methods=["POST"])
def push_tx():
    if not _authenticated():
        abort(403)
    handler = PUSH_TX["handler"]
    if handler is None:
        return jsonify(ok=False, error="handler chưa sẵn sàng"), 503
    payload = request.get_json(silent=True) or {}
    title = str(payload.get("title", ""))
    body = str(payload.get("body", ""))
    parsed = parse_push_notification(title, body)
    if parsed is None:
        return jsonify(ok=False, error="không parse được giao dịch từ notification"), 422
    import asyncio as _asyncio

    try:
        loop = TRACKER["ref"]._loop if TRACKER["ref"] else None
    except Exception:
        loop = None
    if loop is not None and loop.is_running():
        try:
            _asyncio.run_coroutine_threadsafe(handler([parsed]), loop).result(timeout=15)
        except Exception:
            return jsonify(ok=False, error="giao dịch chưa được đăng lên Discord"), 503
    else:
        # No tracker loop: the sender must retry instead of losing the event.
        return jsonify(ok=False, error="event loop không chạy"), 503
    return jsonify(ok=True)


def run():
    app.run(host="0.0.0.0", port=8888)


def b():
    if getattr(b, "_started", False):
        return
    b._started = True
    server = threading.Thread(target=run, daemon=True)
    server.start()
