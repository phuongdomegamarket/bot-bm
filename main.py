import asyncio

# Streamlit 1.42 bootstrap calls asyncio.get_event_loop() in MainThread;
# Python 3.14 removed the implicit loop creation, so create it explicitly.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import threading
import json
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


@client.event
async def on_ready():
    global INFO, RESULT, voice_announcers
    voice_announcers = []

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
                        try:
                            await post_transaction(basic_for_tx(tx), tx)
                        except Exception as error:
                            emit_log(log_queue, "error", f"push_tx: {error}")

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

                supervisor = TrackerSupervisor(
                    tracker=tracker,
                    on_new=on_new,
                    log=make_log_bridge(log_queue, discord_log_handler),
                    stuck_timeout=180.0,   # 3 minutes without progress = stuck
                    check_interval=10.0,   # check every 10s
                    restart_delay=5.0,     # wait 5s before restart
                )
                client._supervisor = supervisor
                await supervisor.start()

                voice = await va.create_from_env(guild)
                if voice is not None:
                    voice.start()
                    voice_announcers.append(voice)

                    async def _open_voice_after_backlog():
                        await asyncio.sleep(20)
                        voice.go_live()
                        emit_log(log_queue, "info", "Voice TTS đã mở loa (live)")

                    asyncio.create_task(_open_voice_after_backlog())
                    emit_log(log_queue, "info", f"Voice TTS bật, kênh: {voice.channel_name}")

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
        text = va.voice_text_for(transaction)
        if text:
            for ann in voice_announcers:
                ann.announce(text)


async def post_transaction(basic, transaction):
    currency = transaction.currency
    amount = (
        transaction.creditAmount
        if transaction.creditAmount != "0"
        else transaction.debitAmount
    )
    amount = f"{int(amount):,}"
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
        balance = f"{int(transaction.availableBalance):,}"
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
async def stop_voice(interaction: discord.Interaction):
    for ann in voice_announcers:
        await ann.stop()
    voice_announcers.clear()
    await interaction.response.send_message("Voice TTS stopped")


@client.tree.command()
async def nudge(interaction: discord.Interaction):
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
    if not DISCORD_LOG_CHANNEL_ID:
        await interaction.response.send_message("DISCORD_LOG_CHANNEL_ID not configured")
        return
    emit_log(log_queue, "info", "Test log message from slash command")
    await interaction.response.send_message("Test log sent to Discord log channel")


try:
    client.run(os.environ.get("botToken"))
finally:
    # Cleanup Discord log handler and supervisor
    if client._discord_log_handler:
        asyncio.run(client._discord_log_handler.stop())
    if client._supervisor:
        asyncio.run(client._supervisor.stop())
    # Clean up pid file
    pid_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bot_pid")
    try:
        os.remove(pid_file)
    except Exception:
        pass


def run_bot_forever(log_queue):
    retry_count = 0
    while True:
        try:
            emit_log(log_queue, "info", f"Khởi động bot (lần thử #{retry_count + 1})")
            # The actual bot run happens via client.run() above which is blocking
            # This function is kept for the thread entry point
            pass
        except SystemExit as e:
            emit_log(log_queue, "error", f"Bot bị SystemExit: {e}")
        except Exception as e:
            emit_log(log_queue, "error", f"Bot crash: {e}")

        retry_count += 1
        wait = min(60, 2 ** min(retry_count, 6))
        emit_log(log_queue, "info", f"Tự động restart sau {wait}s...")
        time.sleep(wait)


thread = None


@st.cache_resource
def initialize_heavy_stuff():
    global thread
    with st.spinner("running your scripts..."):
        thread = threading.Thread(
            target=run_bot_forever,
            args=(st.session_state.log_queue,),
            daemon=True,
        )
        thread.start()
        print("Heavy initialization running...")

        return {
            "model": "loaded_successfully",
            "timestamp": time.time(),
            "db_status": "connected",
        }


# Main app
st.title("my style")
result = initialize_heavy_stuff()

st.success("The system is ready!")
st.write("Result:")
st.json(result)

# Streamlit log display with capped history
with st.status("Processing...", expanded=True) as status:
    placeholder = st.empty()
    logs = []
    MAX_LOGS = 500  # Cap memory
    while (thread and thread.is_alive()) or not st.session_state.log_queue.empty():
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