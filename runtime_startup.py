"""Discord startup helpers with observable, side-effect-free lifecycle logic.

The module is imported by ``main`` only after its UI/process bootstrap. Tests
can exercise startup and transaction voice delivery without a bank connection.
"""

from __future__ import annotations

import inspect
import os
from typing import Any, Callable

from bot_runtime import TrackerSupervisor, make_log_bridge
from bm_tracker import format_exception


def runtime_version() -> str:
    """Return a non-secret source marker; absence is explicit on older deploys."""
    return os.environ.get("BOT_BUILD_COMMIT") or os.environ.get("GIT_COMMIT") or "unknown"


def queue_transaction_voice(
    tx: Any,
    announcers: list[Any],
    log: Callable[[str, str], None],
    *,
    voice_text_for: Callable[[Any], str],
    source: str = "poll",
) -> None:
    """Queue every transaction voice without depending on thread creation."""
    ref = getattr(tx, "ref_no", None) or getattr(tx, "refNo", None) or "?"
    if not announcers:
        log("warning", f"Giao dịch {source} ref={ref} không có voice worker")
        return
    text = voice_text_for(tx)
    if not text:
        log("warning", f"Giao dịch {source} ref={ref} không có voice text")
        return
    for announcer in announcers:
        announcer.announce(text)


def replace_voice_announcers(
    current: list[Any],
    replacements: list[Any] | None,
    *,
    log: Callable[[str, str], None],
) -> tuple[list[Any], list[Any]]:
    """Keep working workers on reconnect; stop only successfully replaced ones."""
    if replacements:
        return list(replacements), list(current)
    if current:
        log("info", f"Giữ {len(current)} voice worker hiện có khi Discord reconnect")
        return current, []
    return [], []


async def start_discord_services(
    client: Any,
    tracker: Any,
    guild: Any,
    *,
    handle_new_transactions: Callable[..., Any],
    voice_module: Any,
    log_queue: Any,
    seed_threads: Callable[..., Any],
    supervisor_factory: Callable[..., Any] = TrackerSupervisor,
    schedule_go_live_delay: float = 20.0,
) -> Any:
    """Start voice and the tracker, logging the exact failed startup step."""
    log = make_log_bridge(log_queue)
    voice_module.set_log_sink(log)
    client._supervisor = None
    log("info", f"Discord runtime bắt đầu khởi tạo | build={runtime_version()}")
    try:
        log("info", "Startup checkpoint: seed giao dịch từ thread")
        seeded = seed_threads(guild)
        if inspect.isawaitable(seeded):
            await seeded
        log("info", "Startup checkpoint: seed hoàn tất; chuẩn bị voice")

        created = voice_module.create_from_env(guild)
        if inspect.isawaitable(created):
            created = await created
        replacements = [] if created is None else created if isinstance(created, list) else [created]
        next_announcers, old_announcers = replace_voice_announcers(
            getattr(client, "voice_announcers", []), replacements, log=log,
        )
        previous_announcers = getattr(client, "voice_announcers", None)
        if isinstance(previous_announcers, list):
            previous_announcers[:] = next_announcers
            client.voice_announcers = previous_announcers
        else:
            client.voice_announcers = next_announcers
        for announcer in old_announcers:
            await announcer.stop()
        log("info", f"Startup checkpoint: voice instances={len(client.voice_announcers)}")

        for announcer in client.voice_announcers:
            announcer.start()
            announcer.schedule_go_live(schedule_go_live_delay)
            if hasattr(announcer, "status"):
                log("info", f"Voice worker đã lên lịch | {announcer.status()}")
        if client.voice_announcers:
            names = ", ".join(announcer.channel_name for announcer in client.voice_announcers)
            log("info", f"Voice TTS bật, kênh: {names} (giao dịch live sau {schedule_go_live_delay:g}s)")
        else:
            log("warning", "Voice TTS TẮT (thiếu VOICE_CHANNEL hoặc tạo worker thất bại)")

        log("info", "Startup checkpoint: tạo tracker supervisor")
        client._supervisor = supervisor_factory(
            tracker, handle_new_transactions, log,
            stuck_timeout=180.0, check_interval=10.0, restart_delay=5.0,
        )
        log("info", "Startup checkpoint: lên lịch tracker supervisor")
        # start() is synchronous: awaiting it would wait for the entire
        # run_forever task and prevent on_ready from completing.
        client._supervisor.start()
        log("info", "Tracker supervisor đã được lên lịch")
        log("info", "Đã bắt đầu theo dõi giao dịch realtime")
        return client._supervisor
    except Exception as exc:
        client._tracker_initialized = False
        log("error", f"Lỗi khởi tạo dịch vụ Discord:\n{format_exception(exc)}")
        return None
