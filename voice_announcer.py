"""Optional voice announcements of MB Bank transactions.

When enabled (``VOICE_CHANNEL`` env var set to a voice channel name, e.g.
``voices``), every announced transaction is spoken into that channel:

- the bank's own voice sentence when the inbox row carried one
  (``NotificationEvent.voice_text`` -> ``Transaction.addDescription``),
- otherwise a sentence synthesised from the amount
  ("Đã nhận thành công năm mươi nghìn đồng").

Design notes
------------
* gTTS (Google Translate TTS, ``lang='vi'``) does the synthesis - it only
  needs internet access and produced correct Vietnamese audio in testing,
  while edge-tts was rejected by Microsoft with HTTP 403.
* Playback needs an ``ffmpeg`` binary (discord.py FFmpegPCMAudio; ffmpeg only
  decodes to raw PCM - discord.py itself encodes Opus through its libopus
  binding, the same path music bots use).  The Streamlit Cloud image has
  both; locally ffmpeg is optional - without it the announcer logs a clear
  error and the tracker keeps running.
* Announcements are serialised through an :class:`asyncio.Queue` so two
  transactions landing in the same poll never talk over each other.
* Every failure is swallowed and logged: voice must never take the tracker
  or the Discord thread posting down.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import tempfile
import traceback
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)
_log_sink: Optional[Callable[[str, str], None]] = None


def set_log_sink(sink: Optional[Callable[[str, str], None]]) -> None:
    """Route voice checkpoints through the same Cloud/Discord log bridge."""
    global _log_sink
    _log_sink = sink


def _log(level: str, message: str, *args: Any) -> None:
    rendered = message % args if args else message
    getattr(log, level)(rendered)
    if _log_sink is not None:
        try:
            _log_sink(level, rendered)
        except Exception:
            pass

# File extension per cached sound kind (see VoiceAnnouncer._cached_path).
SOUND_EXT = {"cash": ".wav", "tts": ".mp3"}

# discord.py's client.run() only configures the "discord.*" loggers (its
# setup_logging uses root_logger=False by default), so this module's INFO
# lines would otherwise never reach the console on Streamlit Cloud.  Attach
# our own handler so diagnostics like "voice connected: ... (UDP OK)" print.
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    log.addHandler(_handler)
    log.setLevel(logging.INFO)

# Amount -> Vietnamese words (up to billions, enough for bank transfers).
_UNITS = [
    "", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín",
]
_SCALES = ["", "nghìn", "triệu", "tỷ"]


def _three_digits_to_words(n: int, full: bool) -> str:
    """Words for 0..999.

    ``full`` (a non-leading group, e.g. the 025 of 4,025,000) pads leading
    zeros: "không trăm hai mươi lăm".  The 'lẻ' separator is inserted
    whenever a hundreds digit is followed by a single unit, padded or not.
    """
    hundreds, rest = divmod(n, 100)
    parts: list[str] = []
    if hundreds:
        parts.append(_UNITS[hundreds] + " trăm")
    elif full:
        parts.append("không trăm")
    if rest == 0:
        return " ".join(parts)
    tens, units = divmod(rest, 10)
    if tens == 0:
        if hundreds or full:
            parts.append("lẻ")
        parts.append(_UNITS[units])
    elif tens == 1:
        if units == 5:
            parts.append("mười lăm")
        elif units:
            parts.append("mười " + _UNITS[units])
        else:
            parts.append("mười")
    else:
        word = _UNITS[tens] + " mươi"
        if units == 1:
            word += " mốt"
        elif units == 4:
            word += " tư"
        elif units == 5:
            word += " lăm"
        elif units:
            word += " " + _UNITS[units]
        parts.append(word)
    return " ".join(parts)


def amount_to_vietnamese(amount: int) -> str:
    """4025000 -> "bốn triệu không trăm hai mươi lăm nghìn"."""
    if amount < 0:
        return "âm " + amount_to_vietnamese(-amount)
    if amount == 0:
        return "không"
    if amount < 1000:
        return _three_digits_to_words(amount, full=False)
    groups: list[int] = []
    while amount:
        groups.append(amount % 1000)
        amount //= 1000
    top = len(groups) - 1
    words: list[str] = []
    for i in range(top, -1, -1):
        if groups[i] == 0:
            continue
        # the leading group reads plainly ("bốn"), lower groups are padded
        # so 4,025,000 reads "... không trăm hai mươi lăm nghìn"
        words.append(_three_digits_to_words(groups[i], full=(i != top)))
        words.append(_SCALES[i])
    return " ".join(w for w in words if w).strip()


def voice_text_for(transaction: Any) -> Optional[str]:
    """Build the sentence to speak for one transaction, or None to skip."""
    try:
        # the bank's own sentence (VOICE-type inbox rows)
        spoken = (getattr(transaction, "addDescription", "") or "").strip()
        credit = (getattr(transaction, "creditAmount", "") or "").strip()
        debit = (getattr(transaction, "debitAmount", "") or "").strip()
        currency = (getattr(transaction, "currency", "") or "VND").strip()
        if credit not in ("", "0"):
            amount = int(float(credit))
            prefix = "Đã nhận"
        elif debit not in ("", "0"):
            amount = int(float(debit))
            prefix = "Đã chuyển đi"
        else:
            return None
        if spoken:
            # the bank's sentence starts with "Đã nhận thành công"; drop
            # "thành công" the same way as the synthesised ones (user
            # preference), and shorten "Việt Nam Đồng"
            return (
                spoken.replace("thành công ", "")
                .replace("Việt Nam Đồng", "đồng")
            )
        words = amount_to_vietnamese(amount)
        if currency.upper() == "VND":
            return f"{prefix} {words} đồng"
        return f"{prefix} {words} {currency}"
    except Exception:
        return None


def synthesize_cash_sound(path: str, ticks: int = 7, rate: int = 44100) -> str:
    """Write a short "counting money" sound as a WAV file.

    A run of banknote flicks - band-shaped paper noise with a resonant edge
    ring per flick, settling double-clicks, irregular timing and a faint
    handling rustle underneath - the way a teller counts bills one by one.
    Synthesised into a 16-bit mono WAV so no audio asset has to ship with
    the bot.  Uses ``numpy`` (installed with streamlit on both local and
    cloud); without it the plainer stdlib tick train below is the fallback.
    """
    try:
        import numpy  # noqa: F401
    except ImportError:
        return _synthesize_cash_stdlib(path, ticks, rate)
    return _synthesize_cash_numpy(path, ticks, rate)


def _synthesize_cash_numpy(path: str, ticks: int, rate: int) -> str:
    import wave

    import numpy as np

    rng = np.random.default_rng(20261110)  # stable sound across runs

    def flick() -> np.ndarray:
        """One banknote flick: shaped noise burst + resonant edge ring."""
        m = int(rng.uniform(0.016, 0.028) * rate)
        spec = np.fft.rfft(rng.standard_normal(m))
        freqs = np.fft.rfftfreq(m, d=1.0 / rate)
        safe = np.maximum(freqs, 1.0)
        # papery body: roll off below ~900 Hz and above ~9.5 kHz
        shape = 1.0 / (1.0 + (900.0 / safe) ** 4)
        shape *= 1.0 / (1.0 + (freqs / 9500.0) ** 3)
        # each bill edge rings at a slightly different pitch
        ring = rng.uniform(2400.0, 5200.0)
        sigma = rng.uniform(400.0, 900.0)
        shape *= 1.0 + 1.1 * np.exp(-((freqs - ring) ** 2) / (2.0 * sigma**2))
        body = np.fft.irfft(spec * shape, n=m)
        body /= np.max(np.abs(body)) + 1e-9
        t = np.arange(m) / rate
        attack = np.minimum(t / 0.0006, 1.0)  # ~0.6 ms onset
        decay = np.exp(-t / rng.uniform(0.004, 0.007))
        return body * attack * decay * rng.uniform(0.55, 1.0)

    budget = ticks * int(0.13 * rate) + int(0.25 * rate)
    audio = np.zeros(budget)
    cursor = int(0.015 * rate)
    last_end = 0
    for _ in range(ticks):
        body = flick()
        start = min(cursor, budget - 1)
        end = min(start + len(body), budget)
        audio[start:end] += body[: end - start]
        last_end = max(last_end, end)
        if rng.random() < 0.6:  # the bill settles on the stack: soft echo
            echo = flick() * rng.uniform(0.35, 0.6)
            s2 = cursor + len(body) + int(rng.uniform(0.008, 0.015) * rate)
            e2 = min(s2 + len(echo), budget)
            if s2 < budget:
                audio[s2:e2] += echo[: e2 - s2]
                last_end = max(last_end, e2)
        cursor += int(rng.uniform(0.080, 0.110) * rate)

    audio = audio[: last_end + int(0.06 * rate)]

    # faint handling rustle under the flicks glues them into one gesture
    n = len(audio)
    spec = np.fft.rfft(rng.standard_normal(n))
    freqs = np.fft.rfftfreq(n, d=1.0 / rate)
    safe = np.maximum(freqs, 1.0)
    shape = 1.0 / (1.0 + (1200.0 / safe) ** 4) / (1.0 + (freqs / 8000.0) ** 2)
    amb = np.fft.irfft(spec * shape, n=n)
    amb /= np.max(np.abs(amb)) + 1e-9
    audio += amb * 0.045

    # fade both edges so neither the rustle's start nor its cut clicks
    head = min(int(0.004 * rate), n // 4)
    fade = max(1, min(int(0.035 * rate), n // 4))
    audio[:head] *= np.linspace(0.0, 1.0, head)
    audio[-fade:] *= np.linspace(1.0, 0.0, fade)

    peak = np.max(np.abs(audio)) + 1e-9
    frames = (audio / peak * 0.65 * 32767).astype("<i2").tobytes()
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(frames)
    return path


def _synthesize_cash_stdlib(path: str, ticks: int = 7, rate: int = 44100) -> str:
    """Fallback without numpy: the original single-tick train."""
    import math
    import random
    import struct
    import wave

    random.seed(20261110)  # stable sound across runs
    tick_len = int(0.028 * rate)  # ~28 ms per tick
    gap = int(0.075 * rate)  # ~75 ms between ticks -> ~0.7 s total
    total = ticks * (tick_len + gap) + int(0.05 * rate)
    samples = bytearray(total * 2)

    for t in range(ticks):
        start = t * (tick_len + gap)
        # each tick slightly different pitch -> natural "riffle" feel
        ring = 2600 + random.randint(-300, 300)
        for i in range(tick_len):
            env = math.exp(-i / (tick_len / 4.5))  # fast attack/decay
            noise = random.uniform(-1.0, 1.0)
            tone = math.sin(2 * math.pi * ring * i / rate)
            # mostly noise (paper) + a little metallic ring
            value = 0.72 * noise * env + 0.28 * tone * env
            frame = int(value * 32767 * 0.55)
            offset = (start + i) * 2
            samples[offset] = frame & 0xFF
            samples[offset + 1] = (frame >> 8) & 0xFF

    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(bytes(samples))
    return path


class VoiceAnnouncer:
    """Speak transactions into a named voice channel of one guild."""

    def __init__(self, guild: Any, channel_name: str, enabled: bool = True):
        self.guild = guild
        self.channel_name = channel_name
        self.enabled = enabled
        self._queue: "asyncio.Queue[str]" = asyncio.Queue()
        self._worker: Optional[asyncio.Task] = None
        # Startup backlog (restarted bot re-announcing days-old
        # transactions) must not blast through the speaker before anyone
        # has joined; only transactions arriving after this moment speak.
        self._live_only = True
        self._startup = True
        self._suppressed = 0
        self._opener: Optional[asyncio.Task] = None
        self._go_live_scheduled = False
        self._stage = "configured"
        self._last_error = ""
        self.connect_timeout = 25.0
        self.playback_timeout = 60.0
        # Reuse fixed sounds instead of re-synthesising them per announce:
        # the cash pre-roll is fully deterministic (fixed seed) and spoken
        # sentences repeat constantly ("Đã nhận ... đồng"), so both are
        # cached on disk by content hash and reused on every later announce.
        self._cache_dir = os.path.join(tempfile.gettempdir(), "mb_voice_cache")
        self._mem_cache: dict[str, str] = {}

    # ---- fixed-sound reuse -------------------------------------------------

    def _cached_path(self, kind: str, key: str, build) -> Optional[str]:
        """Return a playable file for (kind, key), building it once.

        ``key`` fully determines the audio (text for TTS, seed for the cash
        sound), so a cached hit is bit-identical to a fresh synthesis.  Two
        levels: an in-memory {key: path} map and an on-disk
        mb_voice_cache/{kind}-{md5}.{ext} file.  Disk hits survive process
        restarts (Streamlit Cloud keeps /tmp per container run).
        """
        try:
            hit = self._mem_cache.get(key)
            if hit and os.path.isfile(hit):
                return hit
            os.makedirs(self._cache_dir, exist_ok=True)
            digest = hashlib.md5((kind + "|" + key).encode("utf-8")).hexdigest()
            path = os.path.join(self._cache_dir, f"{kind}-{digest}{SOUND_EXT[kind]}")
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                self._mem_cache[key] = path
                return path
            build(path)
            self._mem_cache[key] = path
            return path
        except Exception as error:
            log.warning("voice cache %s failed: %s", kind, error)
            return None

    def _build_cash(self, path: str) -> None:
        synthesize_cash_sound(path)

    def _build_tts(self, text: str):
        def build(path: str) -> None:
            import gtts

            gtts.gTTS(text, lang="vi").save(path)

        return build

    # ---- queue ------------------------------------------------------------

    def start(self) -> None:
        if self._worker is not None and not self._worker.done():
            return
        self._worker = asyncio.create_task(self._run())
        self._stage = "worker_started"
        self._worker.add_done_callback(self._worker_done)
        self._startup = False
        self.schedule_go_live()
        _log("info", "voice worker started: channel=%s", self.channel_name)

    def _worker_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            detail = "".join(traceback.format_exception(type(error), error, error.__traceback__))
            _log("error", "voice worker died: %s", detail[-3500:])

    def status(self) -> str:
        worker = self._worker
        worker_state = "running" if worker is not None and not worker.done() else "stopped"
        vc = self.guild.voice_client
        connected = bool(vc and vc.is_connected())
        latency = getattr(vc, "average_latency", None) if vc else None
        return (
            f"worker={worker_state} | queue={self._queue.qsize()} | live={not self._live_only}"
            f" | connected={connected} | latency={latency}"
            f" | opus={discord.opus.is_loaded()} | suppressed={self._suppressed}"
            f" | stage={self._stage} | last_error={self._last_error or 'none'}"
        )

    async def stop(self) -> None:
        if self._opener is not None:
            self._opener.cancel()
            self._opener = None
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None
        vc = self.guild.voice_client
        if vc:
            await vc.disconnect(force=True)

    def announce(self, text: str) -> None:
        """Queue one sentence (never blocks, never raises)."""
        if not self.enabled or not text:
            _log("warning", "voice skipped: enabled=%s empty_text=%s", self.enabled, not text)
            return
        if self._startup:
            # on_ready can rebuild history on every Discord reconnect. Only
            # that synchronous backlog is mute; later arrivals stay queued.
            _log("info", "voice dropped startup backlog: text=%r", text[:80])
            return
        if self._live_only:
            self._suppressed += 1
            _log("info", "voice queued during warm-up: text=%r", text[:80])
        try:
            self._queue.put_nowait(text)
            self._stage = "queued"
            _log("info", "voice queued: qsize=%s text=%r", self._queue.qsize(), text[:80])
        except Exception as error:
            _log("error", "voice queue failed: %s", traceback.format_exc()[-2000:])

    def schedule_go_live(self, delay: float = 20.0) -> None:
        """Open the live gate on the Discord loop, including after reconnects."""
        if not self.enabled or self._go_live_scheduled:
            return
        self._go_live_scheduled = True

        async def open_gate() -> None:
            try:
                await asyncio.sleep(delay)
                self.go_live()
            finally:
                self._go_live_scheduled = False

        self._opener = asyncio.create_task(open_gate())

    def go_live(self) -> None:
        """Enable speaking after the startup backlog has been drained."""
        self._live_only = False
        _log("info", "voice live gate opened; queued_during_warmup=%s", self._suppressed)

    async def _run(self) -> None:
        while True:
            while self._live_only:
                await asyncio.sleep(0.1)
            text = await self._queue.get()
            try:
                await self._speak(text)
                self._stage = "finished"
                self._last_error = ""
                _log("info", "voice finished: qsize=%s text=%r", self._queue.qsize(), text[:80])
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._stage = "failed"
                self._last_error = f"{type(error).__name__}: {str(error) or 'không có message'}"
                detail = "".join(traceback.format_exception(type(error), error, error.__traceback__))
                _log("error", "voice announce failed: %s", detail[-3500:])

    async def _find_channel(self) -> Optional[Any]:
        # Discord channel names can carry odd whitespace (the guild's voice
        # channel is literally "voice\ntransactions"); normalise every run of
        # whitespace to a single space on both sides before comparing.
        def _norm(value: str) -> str:
            return " ".join(value.split()).lower()

        name = _norm(self.channel_name)
        for channel in self.guild.voice_channels:
            if _norm(channel.name) == name:
                return channel
        return None

    async def _ensure_connected(self) -> Optional[Any]:
        vc = self.guild.voice_client
        if vc and vc.is_connected():
            return vc
        # Stale voice_client object (socket dead but Discord state not cleaned up):
        # force-disconnect it so channel.connect() doesn't raise "Already connected".
        if vc is not None:
            _log("warning", "voice stale client detected (is_connected=%s) -> force disconnect", getattr(vc, "is_connected", lambda: "?")())
            try:
                await vc.disconnect(force=True)
            except Exception as e:
                _log("warning", "voice force disconnect failed: %s", e)
            # disconnect() can die halfway through its own teardown and still
            # leave the dead client registered - the very thing that made
            # connect() raise.  Drop the state entry ourselves for a clean slate.
            state = getattr(self.guild, "_state", None)
            remove = getattr(state, "remove_voice_client", None)
            if remove is not None:
                try:
                    remove(self.guild.id)
                except Exception:
                    pass
        channel = await self._find_channel()
        if channel is None:
            available = ", ".join(repr(item.name) for item in self.guild.voice_channels[:10])
            _log("warning", "voice channel %r not found; available=%s", self.channel_name, available or "[]")
            return None
        self._stage = "connecting"
        try:
            vc = await asyncio.wait_for(channel.connect(self_deaf=True), timeout=self.connect_timeout)
        except discord.ClientException as e:
            if "Already connected" in str(e):
                # Race: another task connected between our check and connect().
                # Grab the newly connected client instead of failing.
                _log("info", "voice race: another task connected first, reusing")
                vc = self.guild.voice_client
                if vc and vc.is_connected():
                    return vc
            raise
        # The UDP socket needs a couple of heartbeats before latency is
        # known; inf latency means audio packets cannot reach Discord
        # (blocked UDP - e.g. Streamlit Cloud) and playback stays silent.
        latency = float("inf")
        # Discord's voice heartbeat runs every ~5 s, so the first real
        # latency reading can take that long to arrive; 10 s keeps the
        # "UDP blocked" verdict from firing on a healthy link.
        for _ in range(20):
            value = getattr(vc, "average_latency", float("inf"))
            if isinstance(value, float) and 0 < value < float("inf"):
                latency = value
                break
            await asyncio.sleep(0.5)
        _log("info",
            "voice connected: channel=%s latency=%s (%s)",
            channel.name,
            latency,
            "UDP OK" if latency < float("inf") else "UDP bị chặn - không phát được âm thanh",
        )
        return vc

    async def _speak(self, text: str) -> None:
        # Synthesis BEFORE connecting: a cache miss pays the gTTS network
        # round-trip behind the voice-connection handshake instead of in
        # front of it; a cache hit returns instantly from disk.  The cash
        # pre-roll is looked up first - on a hit it can start playing while
        # the sentence is still being synthesised.
        pre = self._cached_path("cash", "preroll", self._build_cash)
        path = await asyncio.wait_for(
            asyncio.to_thread(lambda: self._cached_path("tts", text, self._build_tts(text))),
            timeout=45.0,
        )
        try:
            vc = await self._ensure_connected()
            if vc is None:
                _log("warning", "voice playback skipped: no connected voice channel")
                return

            done = asyncio.Event()
            play_error: list = []

            def _after(error: Optional[Exception]) -> None:
                if error is not None:
                    play_error.append(error)
                done.set()

            def _play(source: "discord.AudioSource") -> None:
                play_error.clear()
                # `done` is reused between the pre-roll and the speech: the
                # pre-roll's after() callback leaves it SET, so the speech's
                # done.wait() below would return instantly and the finally
                # would delete the mp3 before the just-spawned ffmpeg even
                # opens it (rc=254 "No such file or directory" - the speech
                # was never heard, only the pre-roll ticks played).
                done.clear()
                source = discord.PCMVolumeTransformer(source)
                vc.play(source, after=_after)

            # Cash-counting pre-roll (a short synthetic tick train) before
            # the spoken sentence: signals "money incoming" while gTTS is
            # still synthesising, cutting perceived latency.  Cached: built
            # once (fixed seed -> identical audio), then reused from disk.
            try:
                if pre:
                    _play(discord.FFmpegPCMAudio(pre))
                    await asyncio.wait_for(done.wait(), timeout=self.playback_timeout)
                    if play_error:
                        _log("warning", "voice pre-roll error: %s", play_error[0])
                    await asyncio.sleep(0.15)  # small gap before speech
            except Exception as error:
                _log("warning", "voice pre-roll failed: %s", error)

            # PCM path: ffmpeg only decodes to s16le, discord.py encodes Opus
            # itself through its own libopus binding. The previous
            # FFmpegOpusAudio route let the cloud ffmpeg encode and parse Ogg
            # packets, and the produced stream was never heard in the channel
            # even though ffmpeg exited 0 and the UDP link was healthy.
            # Diagnostics: a silent channel with a clean pipeline has always
            # been receiver-side, so log exactly who the bot sees.
            members = [member.display_name for member in vc.channel.members
                       if not member.bot]
            _log("info",
                "voice channel %r humans=%s opus_loaded=%s",
                vc.channel.name, members or "[]", discord.opus.is_loaded(),
            )
            if not members:
                _log("warning",
                    "voice channel %r has NO human listeners - nobody will hear the announcement",
                    vc.channel.name,
                )
            if not path:
                _log("warning", "voice tts cache failed - nothing to play")
                return
            _play(discord.FFmpegPCMAudio(path))
            self._stage = "speaking"
            await asyncio.wait_for(done.wait(), timeout=self.playback_timeout)
            if play_error:
                _log("warning", "voice playback error: %s", play_error[0])
            else:
                _log("info", "voice played x%s: latency=%s", text[:40], getattr(vc, "average_latency", "?"))
        finally:
            # Cached files are shared across announces and process restarts;
            # deleting them would defeat the cache.  Nothing to clean up.
            pass


import discord  # noqa: E402  (used only inside _speak)


async def create_from_env(guild: Any) -> Optional[VoiceAnnouncer]:
    """Build an announcer when VOICE_CHANNEL is configured, else None."""
    channel_name = (os.environ.get("VOICE_CHANNEL") or "").strip()
    if not channel_name:
        _log("warning", "voice disabled: VOICE_CHANNEL is empty")
        return None
    _log("info", "voice configured: channel=%r", channel_name)
    return VoiceAnnouncer(guild, channel_name, enabled=True)
