"""Runtime primitives for transaction tracking and Discord system logs.

This module deliberately has no Streamlit or bot-startup side effects so the
lifecycle and logging code can be tested without connecting to Discord or MB.
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import re
import time
import traceback
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

import discord

LogFunction = Callable[[str, str], None]
_DISCORD_HANDLER: Optional["DiscordLogHandler"] = None


def set_discord_log_handler(handler: Optional["DiscordLogHandler"]) -> None:
    global _DISCORD_HANDLER
    _DISCORD_HANDLER = handler


def emit_log(log_queue: queue.Queue, level: str | tuple[str, str], message: str | None = None) -> None:
    """Write one system event to stdout, the bounded UI queue and Discord.

    Accepts ``emit_log(q, "info", "text")`` and ``emit_log(q, ("info", "text"))``.
    Logging is best-effort: a full UI queue, a closed Discord loop or a caller
    on another thread must never interrupt transaction polling.
    """
    if message is None:
        level, message = level  # type: ignore[misc]
    level = str(level)
    message = str(message)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        print(f"[{stamp}] [{level.upper()}] {message}", flush=True)
    except Exception:
        pass
    try:
        if log_queue.full():
            try:
                log_queue.get_nowait()
            except queue.Empty:
                pass
        log_queue.put_nowait((level, message))
    except Exception:
        pass
    handler = _DISCORD_HANDLER
    if handler is not None:
        try:
            handler.enqueue(level, message)
        except Exception:
            pass


def make_log_bridge(
    log_queue: queue.Queue,
    discord_handler: Optional["DiscordLogHandler"] = None,
) -> LogFunction:
    """Build the single logging bridge used by every component.

    The optional second argument keeps older call sites working; normal routing
    still goes through the one process-wide handler, never a second consumer.
    """
    if discord_handler is not None and _DISCORD_HANDLER is None:
        set_discord_log_handler(discord_handler)
    return lambda level, message: emit_log(log_queue, level, message)


class DiscordLogHandler:
    """A bounded, thread-safe, rate-limited Discord logging producer/consumer."""

    def __init__(self, client_ref: Callable[[], Any], channel_id: str | int | None,
                 log_queue: queue.Queue | None = None) -> None:
        self.client_ref = client_ref
        try:
            self.channel_id = int(channel_id) if channel_id else None
        except (TypeError, ValueError):
            self.channel_id = None
        self.log_queue = log_queue  # retained for compatibility; routing is global
        self._send_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=500)
        self._consumer_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._last_send = 0.0
        self._min_interval = 0.6
        self._dropped = 0
        self._next_channel_fetch = 0.0

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if not self.channel_id or loop.is_closed():
            return
        if self._consumer_task is not None and not self._consumer_task.done():
            return
        self._loop = loop
        self._running = True
        self._consumer_task = loop.create_task(self._consumer())

    async def stop(self) -> None:
        self._running = False
        task = self._consumer_task
        self._consumer_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def enqueue(self, level: str, message: str) -> None:
        """Schedule a queue insertion on the Discord loop from any thread."""
        loop = self._loop
        if not self.channel_id or not self._running or loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._enqueue_on_loop, str(level), str(message))
        except RuntimeError:
            # The loop can close between the check and this call during shutdown.
            pass

    def _enqueue_on_loop(self, level: str, message: str) -> None:
        if not self._running:
            return
        try:
            self._send_queue.put_nowait((level, message))
        except asyncio.QueueFull:
            # Prefer recent diagnostics over an old backlog. Record the loss so
            # the next delivered message explicitly says logs were dropped.
            try:
                self._send_queue.get_nowait()
                self._dropped += 1
            except asyncio.QueueEmpty:
                pass
            try:
                self._send_queue.put_nowait((level, message))
            except asyncio.QueueFull:
                self._dropped += 1

    _KEY_VALUE_PATTERNS = [
        re.compile(pattern, re.IGNORECASE) for pattern in (
            r"\b((?:pass(?:word)?|bot[_-]?token|nudge[_-]?token|api[_-]?key|access[_-]?token|refresh[_-]?token|auth(?:orization)?|token|secret|session(?:[_-]?id)?|device(?:[_-]?id)?|deviceidcommon|cookies?|set-cookie)[\"']?\s*[:=]\s*[\"']?)([^\"'\s,;&}\]]+)",
            r"([?&](?:k|key|token|session|sessionid|deviceid|deviceidcommon)=)([^&\s]+)",
        )
    ]
    _QUOTED_SECRET_RE = re.compile(
        r"\b((?:password|bot[_-]?token|nudge[_-]?token|api[_-]?key|access[_-]?token|refresh[_-]?token|auth(?:orization)?|token|secret|session(?:[_-]?id)?|device[_-]?id|deviceidcommon|cookies?|set-cookie)[\"']?\s*[:=]\s*)([\"'])(.*?)\2",
        re.IGNORECASE,
    )
    _COOKIE_HEADER_RE = re.compile(
        r"^([ \t]*(?:cookie|set-cookie)[ \t]*:[ \t]*)[^\r\n]+", re.IGNORECASE | re.MULTILINE
    )
    _BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+")
    _LONG_NUMBER_RE = re.compile(r"\b\d{10,}\b")

    def _scrub(self, message: str) -> str:
        result = str(message)
        result = self._BEARER_RE.sub(r"\1***", result)
        for pattern in self._KEY_VALUE_PATTERNS:
            result = pattern.sub(r"\1***", result)
        # Also redact exact configured values, including values appearing in a
        # URL or traceback without a key=value label.
        for key in ("password", "botToken", "NUDGE_TOKEN", "MB_DEVICE_ID", "mb_device_id"):
            value = os.environ.get(key)
            if value and len(value) >= 4:
                result = result.replace(value, "***")
        result = self._LONG_NUMBER_RE.sub(
            lambda match: match.group(0)[:4] + "***" + match.group(0)[-4:], result
        )
        return result

    async def _get_channel(self) -> Any:
        client = self.client_ref()
        if client is None or client.is_closed():
            return None
        channel = client.get_channel(self.channel_id)
        now = time.monotonic()
        if channel is None and now >= self._next_channel_fetch:
            self._next_channel_fetch = now + 30.0
            try:
                channel = await client.fetch_channel(self.channel_id)
            except Exception:
                return None
        return channel

    async def _pace(self) -> None:
        remaining = self._min_interval - (time.monotonic() - self._last_send)
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _send_chunk(self, channel: Any, chunk: str) -> None:
        # Bounded retries: Discord failures must not permanently block the
        # consumer or create a second, unbounded retry queue.
        for attempt in range(3):
            await self._pace()
            self._last_send = time.monotonic()
            try:
                await channel.send(chunk)
                return
            except discord.HTTPException as exc:
                if exc.status == 429 and attempt < 2:
                    retry_after = getattr(exc, "retry_after", None) or 1.0
                    await asyncio.sleep(max(0.0, min(float(retry_after), 60.0)))
                    continue
                return
            except Exception:
                return

    async def _consumer(self) -> None:
        while self._running:
            try:
                channel = await self._get_channel()
                if channel is None:
                    await asyncio.sleep(1.0)
                    continue
                try:
                    level, message = await asyncio.wait_for(self._send_queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                dropped = self._dropped
                self._dropped = 0
                if dropped:
                    message = f"[đã bỏ {dropped} log do hàng đợi đầy]\n{message}"
                scrubbed = self._scrub(message)
                prefix = {"info": "ℹ️", "success": "✅", "error": "❌", "warning": "⚠️"}.get(level, "📝")
                stamp = datetime.now().strftime("%H:%M:%S")
                full = f"{prefix} **[{stamp}] [{level.upper()}]** {scrubbed}"
                for index in range(0, len(full), 1900):
                    await self._send_chunk(channel, full[index:index + 1900])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A logging bug must not silently kill the only log consumer.
                try:
                    print(f"Discord log consumer error: {exc}", flush=True)
                except Exception:
                    pass
                await asyncio.sleep(1.0)


class TrackerSupervisor:
    """Own and revive the one real ``MBTracker.run_forever`` task.

    The supervisor never reimplements polling and never invalidates an MB
    session. Intentional GW200/rate-limit waits advertised by the tracker are
    excluded from stuck detection, preserving its anti-login-storm behavior.
    """

    def __init__(self, tracker: Any, on_new: Callable[[list[Any], dict[str, Any]], Awaitable[None]],
                 log: LogFunction, stuck_timeout: float = 180.0,
                 check_interval: float = 10.0, restart_delay: float = 5.0) -> None:
        self.tracker = tracker
        self.on_new = on_new
        self.log = log
        self.stuck_timeout = stuck_timeout
        self.check_interval = check_interval
        self.restart_delay = restart_delay
        self._outer_task: asyncio.Task | None = None
        self._child_task: asyncio.Task | None = None
        self._stopping = False
        self._wake = asyncio.Event()
        self.restarts = 0
        self.last_restart_reason: str | None = None
        self.last_event_at: float | None = None
        self.last_health_at: float | None = None

    @property
    def child_task(self) -> asyncio.Task | None:
        return self._child_task

    @property
    def outer_task(self) -> asyncio.Task | None:
        return self._outer_task

    def start(self) -> asyncio.Task:
        if self._outer_task is not None and not self._outer_task.done():
            return self._outer_task
        self._stopping = False
        self._wake = asyncio.Event()
        self._outer_task = asyncio.create_task(self._run())
        return self._outer_task

    def wake(self) -> None:
        self._wake.set()
        self.tracker.kick()

    def _is_stuck(self, now: float, started: float) -> bool:
        if self.tracker.paused:
            return False
        stats = getattr(self.tracker, "stats", {})
        last_activity = stats.get("last_activity_mono")
        if last_activity is None:
            last_activity = started
        wait_until = stats.get("wait_until_mono") or 0.0
        # An intentional tracker wait (GW200 storm backoff up to 8 min) IS
        # progress: cancelling it mid-sleep made the child raise
        # CancelledError through `await child`, and that path is what
        # triggered the dead supervisor on 3.10. The tracker's own
        # _recover/_call paths own every re-login and retry decision.
        if wait_until > now:
            return False
        # A new/resumed child cannot rely on activity recorded before it started.
        deadline = max(started, float(last_activity)) + self.stuck_timeout
        return now > deadline

    async def _restart_wait(self) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=self.restart_delay)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    def _health_line(self, now: float) -> str:
        child = self._child_task
        child_state = "running" if child is not None and not child.done() else "stopped"
        stats = getattr(self.tracker, "stats", {})
        activity = float(stats.get("last_activity_mono") or 0.0)
        wait_until = float(stats.get("wait_until_mono") or 0.0)
        waiting = f" | chờ chủ động đến {max(0.0, wait_until - now):.0f}s" if wait_until > now else ""
        error = str(stats.get("last_error") or "none").splitlines()[0]
        return (
            f"Heartbeat tracker: child={child_state} | paused={self.tracker.paused}"
            f" | polls={stats.get('polls', 0)} | tx={stats.get('transactions', 0)}"
            f" | errors={stats.get('errors', 0)} | restarts={self.restarts}"
            f" | hoạt động {max(0.0, now - activity):.0f}s trước{waiting}"
            f" | last_error={error}"
        )

    async def _run(self) -> None:
        self.log("info", "Tracker supervisor đã bắt đầu")
        while not self._stopping:
            if self.tracker.paused:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                self._wake.clear()
                continue

            started = time.monotonic()
            child = asyncio.create_task(self.tracker.run_forever(self.on_new))
            self._child_task = child
            reason: str | None = None
            was_paused = False
            try:
                while not child.done():
                    await asyncio.sleep(self.check_interval)
                    if self._stopping:
                        continue
                    if self.tracker.paused:
                        was_paused = True
                        continue
                    now = time.monotonic()
                    if self.last_health_at is None or now - self.last_health_at >= 60.0:
                        self.last_health_at = now
                        self.log("info", self._health_line(now))
                    if was_paused:
                        started = now
                        was_paused = False
                    if self._is_stuck(now, started):
                        reason = f"không có tiến triển poll quá {self.stuck_timeout:.0f}s"
                        self.log("error", f"Tracker nghi treo: {reason}; hủy task để khôi phục")
                        child.cancel()
                await child
                if reason is None:
                    reason = "task poll tự kết thúc ngoài dự kiến"
            except asyncio.CancelledError:
                current = asyncio.current_task()
                # Task.cancelling() only exists on Python 3.11+; the Streamlit
                # cloud runs 3.10, where the bare call raised AttributeError
                # out of this handler, killed the supervisor task, and froze
                # polling for hours (2026-12-25 03:12 log). getattr keeps the
                # same decision (stop only when the OUTER was really cancelled)
                # on every Python version.
                outer_cancelled = bool(
                    current is not None and getattr(current, "cancelling", lambda: 0)()
                )
                if self._stopping or outer_cancelled:
                    if not child.done():
                        child.cancel()
                    try:
                        await child
                    except (asyncio.CancelledError, Exception):
                        pass
                    raise
                if reason is None:
                    reason = "task poll bị cancelled"
            except Exception as exc:
                # Belt and braces: any other error escaping the handler (the
                # 2026-12-25 AttributeError did, before the getattr fix) must
                # become a logged restart, never a dead supervisor.
                reason = f"supervisor handler lỗi: {type(exc).__name__}: {exc}"
                detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                self.log("error", f"Supervisor handler lỗi\n{detail[-3500:]}")
            finally:
                self._child_task = None

            if self._stopping:
                return
            self.restarts += 1
            self.last_restart_reason = reason
            self.last_event_at = time.monotonic()
            self.log("warning", f"Watchdog khôi phục tracker ({reason}); restart #{self.restarts}")
            await self._restart_wait()

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        task = self._outer_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._outer_task = None
        self._child_task = None
