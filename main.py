import asyncio

# Streamlit 1.42 bootstrap calls asyncio.get_event_loop() in MainThread;
# Python 3.14 removed the implicit loop creation, so create it explicitly.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import threading
import json
from decimal import Decimal, InvalidOperation
import locale
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta
from typing import Any

import aiohttp
import discord
import requests
import streamlit as st
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import get
from dotenv import load_dotenv

import bm_lib
import fcm_mcs
import server
from bm_lib.modals.transaction_history import Transaction
from bm_tracker import MBTracker, thread_ref_no
import voice_announcer as va
from guild import *

# Import runtime primitives (supervisor + Discord log handler + emit_log bridge)
from bot_runtime import (
    DiscordLogHandler,
    TrackerSupervisor,
    emit_log,
    make_log_bridge,
    set_discord_log_handler,
)

# `override=True` is required on Windows: os.environ is case-insensitive and
# USERNAME is already set to the Windows account, so load_dotenv() would skip
# our .env "username" entry and the bot would log into MB as the Windows user.
load_dotenv(override=True)
if "log_queue" not in st.session_state:
    st.session_state["log_queue"] = queue.Queue()

if "logs" not in st.session_state:
    st.session_state["logs"] = []

if "task_running" not in st.session_state:
    st.session_state["task_running"] = False
processed_thread = set()
pause_watching = False

# Discord log channel ID for system logs (separate from transaction channel)
DISCORD_LOG_CHANNEL_ID = os.environ.get("DISCORD_LOG_CHANNEL_ID")
DISCORD_ADMIN_IDS = {
    value.strip() for value in os.environ.get("DISCORD_ADMIN_IDS", "").split(",")
    if value.strip()
}


def slash_command_allowed(interaction: discord.Interaction) -> bool:
    """Restrict operational commands to configured Discord user/role IDs.

    An unset allow-list preserves existing deployments; production instances
    should set DISCORD_ADMIN_IDS explicitly. Status remains read-only.
    """
    if not DISCORD_ADMIN_IDS:
        return True
    user_id = str(interaction.user.id)
    role_ids = {str(role.id) for role in getattr(interaction.user, "roles", [])}
    return user_id in DISCORD_ADMIN_IDS or bool(role_ids & DISCORD_ADMIN_IDS)

# ---------------------------------------------------------------------------
# Client and lifecycle
# ---------------------------------------------------------------------------
MY_GUILD = discord.Object(id=1236962671824211998)  # replace with your guild id


class MyClient(discord.Client):
    user: discord.ClientUser

    def __init__(self, *, intents: discord.Intents):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        # Tracker lifecycle guard
        self._init_lock = asyncio.Lock()
        self._tracker_initialized = False
        self._discord_log_handler: DiscordLogHandler | None = None
        self._supervisor: TrackerSupervisor | None = None
        self._tracker: MBTracker | None = None

    async def setup_hook(self):
        self.tree.copy_global_to(guild=MY_GUILD)
        await self.tree.sync(guild=MY_GUILD)


intents = discord.Intents.default()
intents.voice_states = True
client = MyClient(intents=intents)

log_queue = st.session_state["log_queue"]
log_queue.put(("info", "Starting process data..."))

HEADERS = []
THREADS = []
USERNAMES = []
USERNAME = os.environ.get("username")
PASSWORD = os.environ.get("password")
ACCOUNTS = [a.strip() for a in os.environ.get("account_no", "").split(",") if a.strip()]
MAIN_CHANNEL = os.environ.get("main_channel")
RESULT = None

voice_announcers = []


def correctSingleQuoteJSON(s):
    rstr = ""
    escaped = False

    for c in s:
        if c == "'" and not escaped:
            c = '"'

        elif c == "'" and escaped:
            rstr = rstr[:-1]

        elif c == '"':
            c = "\\" + c

        escaped = c == "\\"
        rstr += c

    return rstr


INFO = False


def format_amount(value) -> str:
    try:
        number = Decimal(str(value).replace(',', ''))
        return format(number.normalize(), ",f")
    except (InvalidOperation, ValueError):
        return str(value)

@client.event
async def on_ready():
    global INFO, RESULT, voice_announcers
    voice_announcers = []
    va.set_log_sink(make_log_bridge(log_queue))

    # Initialize Discord log handler on this event loop
    discord_log_handler = DiscordLogHandler(
        client_ref=lambda: client,
        channel_id=DISCORD_LOG_CHANNEL_ID,
        log_queue=log_queue,
    )
    client._discord_log_handler = discord_log_handler
    set_discord_log_handler(discord_log_handler)
    discord_log_handler.start(client.loop)
    emit_log(log_queue, "info", f"Discord log handler started (channel: {DISCORD_LOG_CHANNEL_ID})")

    # Instance check with timeout, non-blocking.
    # IMPORTANT: on reconnect this runs again. We must NOT mistake our own
    # Flask server (started on the FIRST on_ready) for another bot instance.
    # Use a simple pid file to record ownership; if the pid file matches our
    # current pid, we are the owner and the / endpoint is expected to respond.
    # If the pid differs or the file is missing/stale, treat it as another instance.
    pid_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bot_pid")
    our_pid = os.getpid()
    try:
        if os.path.exists(pid_file):
            with open(pid_file, "r") as f:
                existing_pid = int(f.read().strip())
            if existing_pid == our_pid:
                # Our own server from the first on_ready; skip the check.
                emit_log(log_queue, "info", "Instance check skipped: we own the pid file")
            else:
                # Another pid owns it - check if it's still alive
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get("http://localhost:8888", timeout=aiohttp.ClientTimeout(total=2)) as resp:
                            emit_log(log_queue, "info", f"Another instance detected (pid {existing_pid}, status {resp.status}), stopping this instance")
                            await client.close()
                            return
                except aiohttp.ClientError:
                    # The other pid is dead; we can take over
                    pass
        # Write our pid file (we are the owner now)
        with open(pid_file, "w") as f:
            f.write(str(our_pid))
    except Exception as error:
        emit_log(log_queue, "error", f"Instance check error: {error}")

    # Prevent duplicate initialization on reconnect
    async with client._init_lock:
        if client._tracker_initialized:
            emit_log(log_queue, "info", "on_ready re-entrant: tracker already initialized, skipping")
            return
        client._tracker_initialized = True

        # Start Flask HTTP server (nudge + push_tx endpoints)
        server.b()

        for guild in client.guilds:
            if guild.name.lower() == "phượng đỏ mega":
                RESULT = await getBasic(guild)

                # Create log bridge for tracker (routes to both Streamlit queue and Discord)
                tracker_log = make_log_bridge(log_queue, discord_log_handler)

                tracker = MBTracker(
                    username=USERNAME,
                    password=PASSWORD,
                    account_no=ACCOUNTS or None,
                    seen_store_path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".seen_tx.json"),
                    log=tracker_log,
                    log_file=os.path.join(
                        os.path.dirname(os.path.abspath(__file__)),
                        "tracker.log",
                    ),
                )
                try:
                    await tracker.start()
                except Exception as start_error:
                    emit_log(log_queue, "error", f"Không đăng nhập được MB: {start_error}")
                    client._tracker_initialized = False
                    # Clean up pid file on login failure so a retry can proceed
                    try:
                        os.remove(pid_file)
                    except Exception:
                        pass
                    return

                client._tracker = tracker
                server.register_tracker(tracker)

                async def on_push_tx(transactions):
                    for t in transactions:
                        tx = Transaction(**{k: v for k, v in t.items() if not k.startswith("_")})
                        if not tx.accountNo.isdigit() or tx.accountNo not in ACCOUNTS:
                            tx.accountNo = next((a for a in ACCOUNTS if mask_account(a) == tx.accountNo), tx.accountNo)
                        await post_transaction(basic_for_tx(tx), tx)
                        text = va.voice_text_for(tx)
                        if not text:
                            emit_log(log_queue, "warning", f"Push: không tạo được câu voice cho ref={tx.refNo}")
                        elif not voice_announcers:
                            emit_log(log_queue, "warning", f"Push: ref={tx.refNo} không có voice worker; kiểm tra VOICE_CHANNEL và log khởi động")
                        else:
                            for ann in voice_announcers:
                                ann.announce(text)

                def basic_for_tx(tx):
                    for g in client.guilds:
                        if g.name.lower() == "phượng đỏ mega":
                            for channel in g.channels:
                                if channel.name == MAIN_CHANNEL:
                                    return channel
                    return None

                server.register_push_tx_handler(on_push_tx)

                # Start MCS listener with centralized logging
                mcs_listener = fcm_mcs.McsListener(
                    on_push=lambda _info: tracker.kick(),
                    log=lambda lvl, msg: (
                        emit_log(log_queue, lvl, msg),
                        tracker._flog(lvl, msg),
                    ),
                )
                mcs_listener.start()

                await seed_seen_from_threads(guild)

                # Create and start the supervisor that owns the real tracker.run_forever
                async def on_new(transactions, result):
                    await handle_new_transactions(transactions, result)

                # Start voice before the supervisor so a startup failure can
                # never leave push transactions with an empty worker list.
                voice = await va.create_from_env(guild)
                if voice is None:
                    emit_log(log_queue, "warning", "Voice TTS TẮT: thiếu cấu hình VOICE_CHANNEL")
                else:
                    voice.start()
                    voice_announcers.append(voice)
                    voice.schedule_go_live()
                    emit_log(log_queue, "info", f"Voice TTS bật, kênh: {voice.channel_name} | {voice.status()}")

                supervisor = TrackerSupervisor(
                    tracker=tracker,
                    on_new=on_new,
                    log=make_log_bridge(log_queue, discord_log_handler),
                    stuck_timeout=180.0,   # 3 minutes without progress = stuck
                    check_interval=10.0,   # check every 10s
                    restart_delay=5.0,     # wait 5s before restart
                )
                client._supervisor = supervisor
                supervisor.start()
                emit_log(log_queue, "info", "Tracker supervisor đã được lên lịch")

                # Heartbeat loop: reduced to ~60s, reports health
                if not getTransMb.is_running():
                    getTransMb.start(guild)
                emit_log(log_queue, "info", "Đã bắt đầu theo dõi giao dịch realtime")


async def seed_seen_from_threads(guild):
    tracker = client._tracker
    if tracker is None:
        return
    try:
        for channel in guild.channels:
            if channel.name != MAIN_CHANNEL:
                continue
            keys = []
            threads = list(channel.threads)
            archived = [t async for t in channel.archived_threads()]
            for thread in threads + archived:
                ref_no = thread_ref_no(thread.name)
                if ref_no:
                    keys.append(f"refNo:{ref_no}")
            if keys:
                tracker.seed_seen(keys)
                emit_log(log_queue, "info", f"Đã đánh dấu {len(keys)} giao dịch cũ từ thread")
    except Exception as error:
        emit_log(log_queue, "error", f"Không seed được thread cũ: {error}")


async def handle_new_transactions(transactions, result):
    guild = None
    for g in client.guilds:
        if g.name.lower() == "phượng đỏ mega":
            guild = g
            break
    if guild is None:
        return
    basic = None
    for channel in guild.channels:
        if channel.name == MAIN_CHANNEL:
            basic = channel
            break
    if basic is None:
        return

    for transaction in transactions:
        try:
            await post_transaction(basic, transaction)
        except Exception as error:
            emit_log(log_queue, "error", f"Lỗi tạo thread: {error}")
            continue
        text = va.voice_text_for(transaction)
        if not text:
            emit_log(log_queue, "warning", f"Không tạo được câu voice cho ref={transaction.refNo}")
        elif not voice_announcers:
            emit_log(log_queue, "warning", f"Giao dịch ref={transaction.refNo} không có voice worker")
        else:
            for ann in voice_announcers:
                ann.announce(text)


async def post_transaction(basic, transaction):
    currency = transaction.currency
    amount = (
        transaction.creditAmount
        if transaction.creditAmount != "0"
        else transaction.debitAmount
    )
    amount = format_amount(amount)
    sign = "+" if transaction.creditAmount != "0" else "-"
    description = transaction.description
    transactionAt = transaction.transactionDate
    try:
        timestamp = str(
            datetime.strptime(transactionAt, "%d/%m/%Y %H:%M:%S").timestamp()
            * 1000
        ).split(".")[0]
    except ValueError:
        timestamp = "0"
    threadName = f"{sign} {amount} {currency}/ {timestamp}/ {transaction.refNo}/ {transaction.accountNo}"

    applied_tags = []
    string = ""
    if sign == "+":
        for tag in basic.available_tags:
            if "in" in tag.name.lower() or "chuyển đến" in tag.name.lower():
                applied_tags.append(tag)
    else:
        for tag in basic.available_tags:
            if "out" in tag.name.lower() or "chuyển đi" in tag.name.lower():
                applied_tags.append(tag)
        string += (
            "\nTới ngân hàng: **"
            + (transaction.bankName or "")
            + "**\nSố tài khoản: **"
            + (transaction.benAccountNo or "")
            + "**\nChủ tài khoản: **"
            + (transaction.benAccountName or "")
            + "**"
        )
    try:
        balance = format_amount(transaction.availableBalance)
    except (TypeError, ValueError):
        balance = str(transaction.availableBalance)
    thread = await basic.create_thread(
        name=threadName,
        content="\nSố tiền: **"
        + amount
        + " "
        + currency
        + "**\nNội dung: **"
        + description
        + "**\nThời điểm: **"
        + transaction.transactionDate.split(" ")[1]
        + "** ngày **"
        + transaction.transactionDate.split(" ")[0]
        + "**"
        + string
        + "\nSố dư hiện tại: **"
        + balance
        + " "
        + currency
        + "**\n@everyone",
        applied_tags=applied_tags,
    )
    # IMPORTANT: Only mark as seen AFTER Discord thread creation succeeds.
    # If posting fails, the transaction stays unseen and will be retried on next poll.
    if thread is not None and client._tracker is not None:
        client._tracker.mark_seen(transaction)
        emit_log(log_queue, "success", f"Đã đăng giao dịch {sign} {amount} {currency}")


@tasks.loop(seconds=60)  # Reduced from 2s to 60s
async def getTransMb(guild):
    """Health heartbeat for Streamlit panel (60s interval)."""
    tracker = client._tracker
    if tracker is None:
        return
    stats = tracker.stats
    extra = f" err={stats['last_error']}" if stats.get("last_error") else ""
    emit_log(
        log_queue,
        "info",
        f"polls={stats['polls']} tx={stats['transactions']} "
        f"inbox={stats['inbox_rows']} errors={stats['errors']} "
        f"latency={stats['last_latency_ms']}ms interval={stats['interval']}s "
        f"balance={stats.get('balance')}{extra}",
    )


@client.tree.command()
async def stop_instance(interaction: discord.Interaction):
    if not slash_command_allowed(interaction):
        await interaction.response.send_message("Bạn không có quyền thao tác bot", ephemeral=True)
        return
    global pause_watching
    pause_watching = True
    tracker = client._tracker
    if tracker is not None:
        tracker.paused = True
    await interaction.response.send_message(f"{client.user.name} is paused")


@client.tree.command()
@app_commands.describe(
    bot_id="Confirm bot ID to pause watching transactions",
)
async def pause_watching_transactions(
    interaction: discord.Interaction, bot_id: str
):
    if not slash_command_allowed(interaction):
        await interaction.response.send_message("Bạn không có quyền thao tác bot", ephemeral=True)
        return
    global pause_watching
    tracker = client._tracker
    if int(bot_id) == client.user.id:
        pause_watching = True
        if tracker is not None:
            tracker.paused = True
        await interaction.response.send_message(f"{client.user.name} is paused")
    else:
        await interaction.response.send_message(f"Invalid bot ID")


@client.tree.command()
async def resume_watching_transactions(interaction: discord.Interaction):
    if not slash_command_allowed(interaction):
        await interaction.response.send_message("Bạn không có quyền thao tác bot", ephemeral=True)
        return
    global pause_watching
    tracker = client._tracker
    supervisor = client._supervisor
    if pause_watching:
        pause_watching = False
        if tracker is not None:
            tracker.paused = False
            tracker.kick()  # Immediate poll on resume
        if supervisor is not None:
            supervisor.wake()  # Ensure supervisor loop also wakes
        await interaction.response.send_message(f"{client.user.name} is resumed (kick sent)")
    else:
        # Not paused, but still kick for good measure
        if tracker is not None:
            tracker.kick()
        if supervisor is not None:
            supervisor.wake()
        await interaction.response.send_message(f"{client.user.name} was not paused; kick sent anyway")


@client.tree.command()
async def test_voice(interaction: discord.Interaction):
    """Test the real TTS -> FFmpeg -> Discord voice chain without an MB call."""
    if not slash_command_allowed(interaction):
        await interaction.response.send_message("Bạn không có quyền thao tác bot", ephemeral=True)
        return
    if not voice_announcers:
        await interaction.response.send_message(
            "Voice worker chưa chạy: kiểm tra VOICE_CHANNEL và log khởi động.", ephemeral=True,
        )
        return
    ann = voice_announcers[0]
    ann.go_live()
    ann.announce("Kiểm tra âm thanh giao dịch")
    await interaction.response.send_message(
        f"Đã xếp hàng kiểm tra voice | {ann.status()}. Theo dõi voice queued/finished trong log.",
        ephemeral=True,
    )


@client.tree.command()
async def stop_voice(interaction: discord.Interaction):
    if not slash_command_allowed(interaction):
        await interaction.response.send_message("Bạn không có quyền thao tác bot", ephemeral=True)
        return
    for ann in voice_announcers:
        await ann.stop()
    voice_announcers.clear()
    await interaction.response.send_message("Voice TTS stopped")


@client.tree.command()
async def nudge(interaction: discord.Interaction):
    if not slash_command_allowed(interaction):
        await interaction.response.send_message("Bạn không có quyền thao tác bot", ephemeral=True)
        return
    tracker = client._tracker
    supervisor = client._supervisor
    if tracker is None:
        await interaction.response.send_message(
            "Tracker chưa sẵn sàng — chưa đăng nhập MB."
        )
        return
    tracker.kick()
    if supervisor is not None:
        supervisor.wake()
    await interaction.response.send_message(
        "Đã kích poll giao dịch ngay (fallback poll vẫn chạy 4-6s)."
    )


@client.tree.command()
async def status(interaction: discord.Interaction):
    """Show tracker health status."""
    tracker = client._tracker
    supervisor = client._supervisor
    if tracker is None:
        await interaction.response.send_message("Tracker chưa khởi tạo")
        return
    stats = tracker.stats
    last_poll = stats.get('last_poll_at', 'never')
    paused = "⏸️ PAUSED" if tracker.paused else "▶️ RUNNING"
    sup_restarts = supervisor.restarts if supervisor else 0
    sup_reason = supervisor.last_restart_reason if supervisor else "none"
    msg = (
        f"{paused}\n"
        f"Polls: {stats['polls']} | Tx: {stats['transactions']} | Errors: {stats['errors']}\n"
        f"Last poll: {last_poll} | Latency: {stats['last_latency_ms']}ms\n"
        f"Interval: {stats['interval']}s | Balance: {stats.get('balance')}\n"
        f"Last error: {stats.get('last_error', 'none')}\n"
        f"Supervisor restarts: {sup_restarts} (last: {sup_reason})"
    )
    await interaction.response.send_message(msg)


@client.tree.command()
async def test_log_discord(interaction: discord.Interaction):
    """Send a test log message to the Discord log channel."""
    if not slash_command_allowed(interaction):
        await interaction.response.send_message("Bạn không có quyền thao tác bot", ephemeral=True)
        return
    if not DISCORD_LOG_CHANNEL_ID:
        await interaction.response.send_message("DISCORD_LOG_CHANNEL_ID not configured")
        return
    emit_log(log_queue, "info", "Test log message from slash command")
    await interaction.response.send_message("Test log sent to Discord log channel")


# =====================================================================
# Composition root: Discord bot runner + Streamlit UI
# Separates blocking client.run() from Streamlit rendering.
# =====================================================================

_BOT_RUNNER: dict[str, Any] = {
    "thread": None,
    "loop": None,
    "started": False,
    "stop_event": None,
}


async def _run_discord_bot(log_queue: queue.Queue, stop_event: asyncio.Event) -> None:
    """Run the Discord client inside the given event loop until stop_event is set."""
    bot_token = os.environ.get("botToken")
    if not bot_token:
        emit_log(log_queue, "error", "botToken không có trong .env")
        return

    bot_task = asyncio.create_task(client.start(bot_token))
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        done, _ = await asyncio.wait(
            {bot_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if stop_task in done:
            await client.close()
            if not bot_task.done():
                bot_task.cancel()
                try:
                    await bot_task
                except asyncio.CancelledError:
                    pass
        else:
            await bot_task
    except asyncio.CancelledError:
        emit_log(log_queue, "info", "Discord bot task cancelled")
        raise
    except Exception as exc:
        emit_log(log_queue, "error", f"Discord bot stopped: {exc}")
    finally:
        stop_task.cancel()
        if not bot_task.done():
            bot_task.cancel()
            try:
                await bot_task
            except (asyncio.CancelledError, Exception):
                pass
        # Cleanup runs on the bot's event loop
        if client._discord_log_handler:
            await client._discord_log_handler.stop()
        if client._supervisor:
            await client._supervisor.stop()
        pid_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bot_pid")
        try:
            os.remove(pid_file)
        except Exception:
            pass
def _bot_thread_entry(log_queue: queue.Queue) -> None:
    """Thread entry: create loop, run bot, handle reconnects."""
    # Each bot thread gets its own policy/loop; no other runner shares this state.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _BOT_RUNNER["loop"] = loop

    stop_event = asyncio.Event()
    _BOT_RUNNER["stop_event"] = stop_event

    async def runner():
        retry_count = 0
        while not stop_event.is_set():
            try:
                emit_log(log_queue, "info", f"Khởi động Discord bot (lần thử #{retry_count + 1})")
                await _run_discord_bot(log_queue, stop_event)
                if stop_event.is_set():
                    break
            except SystemExit as e:
                emit_log(log_queue, "error", f"Bot bị SystemExit: {e}")
                break
            except asyncio.CancelledError:
                break
            except Exception as e:
                emit_log(log_queue, "error", f"Bot crash: {e}")

            retry_count += 1
            wait = min(60, 2 ** min(retry_count, 6))
            emit_log(log_queue, "info", f"Tự động restart sau {wait}s...")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    try:
        loop.run_until_complete(runner())
    finally:
        # Drain pending tasks and close loop
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:
            pass
        loop.close()
        _BOT_RUNNER["loop"] = None
        _BOT_RUNNER["started"] = False
        emit_log(log_queue, "info", "Discord bot thread stopped")


def start_bot_runner(log_queue: queue.Queue) -> None:
    """Start the Discord bot runner thread exactly once."""
    if _BOT_RUNNER["started"] and _BOT_RUNNER["thread"] and _BOT_RUNNER["thread"].is_alive():
        return  # Already running

    _BOT_RUNNER["started"] = True
    thread = threading.Thread(target=_bot_thread_entry, args=(log_queue,), daemon=True)
    _BOT_RUNNER["thread"] = thread
    thread.start()
    emit_log(log_queue, "info", "Discord bot runner thread started")


def stop_bot_runner() -> None:
    """Signal the bot runner to stop and wait for it."""
    if _BOT_RUNNER["stop_event"] and _BOT_RUNNER["loop"]:
        try:
            _BOT_RUNNER["loop"].call_soon_threadsafe(_BOT_RUNNER["stop_event"].set)
        except Exception:
            pass
    thread = _BOT_RUNNER["thread"]
    if thread and thread.is_alive():
        thread.join(timeout=10.0)
    _BOT_RUNNER["started"] = False


# =====================================================================
# Streamlit UI
# =====================================================================

@st.cache_resource
def initialize_bot_runner():
    """Initialize and start the Discord bot runner."""
    start_bot_runner(st.session_state.log_queue)
    return {
        "model": "loaded_successfully",
        "timestamp": time.time(),
        "db_status": "connected",
    }


# Main app
st.title("MB Bank Transaction Tracker")
result = initialize_bot_runner()

st.success("The system is ready!")
st.write("Result:")
st.json(result)

# Streamlit log display with capped history
with st.status("Processing...", expanded=True) as status:
    placeholder = st.empty()
    logs = []
    MAX_LOGS = 500  # Cap memory
    while _BOT_RUNNER["started"] or not st.session_state.log_queue.empty():
        try:
            level, message = st.session_state.log_queue.get_nowait()
            logs.append((level, message))
            if len(logs) > MAX_LOGS:
                logs = logs[-MAX_LOGS:]

            with placeholder.container():
                for lvl, msg in logs:
                    if lvl == "info":
                        st.write(msg)
                    elif lvl == "success":
                        st.success(msg)
                    elif lvl == "error":
                        st.error(msg)

            time.sleep(0.2)
        except queue.Empty:
            time.sleep(0.3)

    status.update(label="Hoàn thành!", state="complete", expanded=False)