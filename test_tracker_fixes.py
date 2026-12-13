"""Offline tests for the 2026-11-15 tracker hardening.

No network, no login: MBClient is faked so each test drives one mechanism
added from the 2026-11-14 tracker.log evidence:

1. _call stretches GW200 retry waits after a long consecutive streak
2. _ensure_fresh_login respects the anti-login-storm gate
3. a failed balance call no longer discards the inbox rows of that cycle
4. login() spaces its three HTTP calls (timing assertions)
5. a clean poll resets the GW200 streak
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from bm_lib.errors import MBBankAPIError
from mb_client import MBRateLimited
from bm_tracker import (
    MBTracker,
    SESSION_TTL_SECONDS,
    STORM_STREAK_THRESHOLD,
)


def gw200() -> MBBankAPIError:
    return MBBankAPIError({"responseCode": "GW200", "message": "Session invalid"})


async def poll_noop():
    return {"transactions": []}


def make_tracker(**overrides: Any) -> MBTracker:
    kwargs: dict[str, Any] = {
        "username": "user",
        "password": "pass",
        "account_no": ["0038123456"],
        "seen_store_path": None,
        "log": lambda level, message: None,
        "log_file": None,
    }
    kwargs.update(overrides)
    return MBTracker(**kwargs)


class FakeMB:
    """Stands in for MBClient.  Every knob a test needs, nothing more."""

    def __init__(self) -> None:
        self.sessionId = "fake-session"
        self._logged_in_at: float | None = time.time()
        self.login_calls = 0
        self.balance_calls = 0
        self.inbox_calls = 0
        self.balance_error: Exception | None = None
        self.wasm = object()
        self._wasm_cache = object()

    async def login(self) -> None:
        self.login_calls += 1
        self._logged_in_at = time.time()

    def invalidate(self) -> None:
        self.sessionId = None

    async def getNotifications(self, from_date, to_date):
        self.inbox_calls += 1
        return []

    async def getBalance(self):
        self.balance_calls += 1
        if self.balance_error is not None:
            raise self.balance_error
        return SimpleNamespace(
            acctNo="0038123456",
            currentBalance="1452480",
        )

    async def getTransactionAccountHistory(self, accountNo, from_date, to_date):
        self.history_calls = getattr(self, "history_calls", 0) + 1
        return SimpleNamespace(transactionHistoryList=[])


def attach(tracker: MBTracker, mb: FakeMB) -> None:
    tracker.mb = mb  # type: ignore[assignment]
    tracker._ensure_session = lambda: None  # type: ignore[method-assign]


# ---------------------------------------------------------------------- test 1

def test_call_storm_stretch() -> None:
    """Past the streak threshold the wait stretches to minutes (one sleep)."""

    async def run() -> list[float]:
        tracker = make_tracker()
        mb = FakeMB()
        attach(tracker, mb)
        sleeps: list[float] = []

        async def always_gw200(**kwargs):
            raise gw200()

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        real_sleep = asyncio.sleep
        asyncio.sleep = fake_sleep  # type: ignore[assignment]
        try:
            # _is_transient_gw200 increments the streak BEFORE _storm_wait is
            # asked, so entering at 5 stays below the threshold for the whole
            # 2/5/10 cycle (5->6->7->8).  1.8 s throttle sleeps are filtered.
            tracker._gw200_streak = 5
            try:
                await tracker._call(always_gw200)
            except MBBankAPIError:
                pass
            assert [s for s in sleeps if s >= 2.0] == [2.0, 5.0, 10.0], sleeps
            # one over the threshold: the 2/5/10 cycle collapses to a single
            # stretched wait (streak 11->12, round 0 -> 120 s)
            sleeps.clear()
            tracker._gw200_streak = STORM_STREAK_THRESHOLD + 1
            try:
                await tracker._call(always_gw200)
            except MBBankAPIError:
                pass
            assert [s for s in sleeps if s >= 2.0] == [120.0], sleeps
            # deeper into the storm the wait grows again (15->16, round 1)
            sleeps.clear()
            tracker._gw200_streak = STORM_STREAK_THRESHOLD + 4
            try:
                await tracker._call(always_gw200)
            except MBBankAPIError:
                pass
            assert [s for s in sleeps if s >= 2.0] == [240.0], sleeps
        finally:
            asyncio.sleep = real_sleep  # type: ignore[assignment]
        return sleeps

    asyncio.run(run())


def test_call_storm_streak_increments() -> None:
    """_is_transient_gw200 counts consecutive GW200s and resets otherwise."""

    tracker = make_tracker()
    tracker._gw200_streak = 0
    assert tracker._is_transient_gw200(gw200()) is True
    assert tracker._gw200_streak == 1
    assert tracker._is_transient_gw200(gw200()) is True
    assert tracker._gw200_streak == 2
    assert tracker._is_transient_gw200(MBRateLimited("429")) is False
    assert tracker._gw200_streak == 0


# ---------------------------------------------------------------------- test 2

def test_fresh_login_respects_storm_gate() -> None:
    """At the 25-min TTL mark the refresh is skipped inside a storm gap."""

    async def run() -> None:
        tracker = make_tracker()
        mb = FakeMB()
        attach(tracker, mb)
        mb._logged_in_at = time.time() - SESSION_TTL_SECONDS - 60
        tracker._last_relogin_at = time.monotonic() - 60.0  # 1 min ago
        tracker._relogin_gap = 600.0
        await tracker._ensure_fresh_login()
        assert mb.login_calls == 0, "storm gate must suppress the TTL refresh"
        # and when the gap has passed, the refresh goes through
        tracker._last_relogin_at = time.monotonic() - 700.0
        await tracker._ensure_fresh_login()
        assert mb.login_calls == 1
        assert tracker._last_relogin_at <= time.monotonic()

    asyncio.run(run())


# ---------------------------------------------------------------------- test 3

def test_balance_failure_keeps_inbox_rows() -> None:
    """A GW200 balance must not stop the cycle's transactions from landing."""

    async def run() -> None:
        tracker = make_tracker()
        mb = FakeMB()
        attach(tracker, mb)
        mb.balance_error = gw200()

        rows = [
            {
                "notiId": "FT26314957040107-0038123456",
                "notiType": "MSG_NOTI_BDSD_T24",
                "pushTime": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                "body": "TK 00xxx456|GD: +20,000VND "
                + datetime.now().strftime("%d/%m/%y %H:%M")
                + " |SD: 1,452,480VND|TU: NGUYEN VAN A|ND: CK nhanh 24/7",
            }
        ]
        posted: list[Any] = []

        async def on_new(txs, result):
            posted.extend(txs)

        mb.getNotifications = _rows(rows)  # type: ignore[method-assign]
        # poll() only returns the transactions (dispatch belongs to
        # run_forever) - assert on the return value
        result = await tracker.poll()
        posted = result["transactions"]
        # the tx from the inbox row must be announced even though the balance
        # call raised GW200
        assert len(posted) == 1, f"inbox tx lost on balance failure: {posted}"
        assert tracker._last_balance == "1452480" or tracker._last_balance is None

    asyncio.run(run())


def _rows(rows):
    async def getter(from_date, to_date):
        return rows

    return getter


# ---------------------------------------------------------------------- test 4

def test_login_spaces_http_calls() -> None:
    """login() must sleep between handshake/captcha/doLogin (1.8 s floor)."""

    async def run() -> list[float]:
        from mb_client import MBClient

        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            # do not actually wait; the client under test does not know

        client = MBClient(username="user", password="pass")
        client._handshake = lambda: None  # type: ignore[method-assign]
        client._captcha_bytes = lambda: b"fake"  # type: ignore[method-assign]
        client.ocr = SimpleNamespace(process_image=lambda image: "1234")  # type: ignore[assignment]
        client._do_login = lambda text: None  # type: ignore[method-assign]

        async def handshake():
            return None

        async def captcha():
            return b"fake"

        async def do_login(text):
            return None

        client._handshake = handshake  # type: ignore[method-assign]
        client._captcha_bytes = captcha  # type: ignore[method-assign]
        client._do_login = do_login  # type: ignore[method-assign]
        asyncio.sleep = fake_sleep  # type: ignore[assignment]
        try:
            await client.login()
        finally:
            asyncio.sleep = real_sleep  # type: ignore[assignment]
        assert 1.8 in sleeps, f"handshake->captcha spacing missing: {sleeps}"
        assert 1.8 in sleeps[1:], f"captcha->doLogin spacing missing: {sleeps}"
        return sleeps

    asyncio.run(run())


# ---------------------------------------------------------------------- test 5

def test_kick_ends_wait_early() -> None:
    """A kick from another thread must end the poll-interval wait early."""
    async def run() -> None:
        tracker = make_tracker()
        attach(tracker, FakeMB())
        # default interval is far longer than the test patience
        tracker.poll_interval = 30.0
        times: list[float] = []

        orig_poll = tracker.poll

        async def poll_spy():
            times.append(time.monotonic())
            return await orig_poll()

        tracker.poll = poll_spy  # type: ignore[method-assign]

        task = asyncio.create_task(tracker.run_forever(poll_noop))
        loop = asyncio.get_running_loop()
        # poll #1 takes ~3.6 s (throttled calls); wait until it has finished
        # so the loop is inside its interval wait
        for _ in range(100):
            await asyncio.sleep(0.1)
            if times and time.monotonic() - times[0] > 4.0:
                break
        assert times, "poll #1 never ran"
        # simulate the Flask thread: schedule set() threadsafe
        kick_at = time.monotonic()
        loop.call_soon_threadsafe(tracker._kick.set)
        for _ in range(100):
            await asyncio.sleep(0.1)
            if len(times) >= 2:
                break
        assert len(times) >= 2, "kick did not trigger poll #2"
        assert times[1] - kick_at < 1.5, (
            f"kick did not end the wait early (poll #2 {times[1] - kick_at:.2f}s later)"
        )
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())


def test_clean_poll_resets_streak() -> None:
    async def run() -> None:
        tracker = make_tracker()
        mb = FakeMB()
        attach(tracker, mb)
        tracker._gw200_streak = 25

        async def poll():
            return {"transactions": []}

        tracker.poll = poll  # type: ignore[method-assign]

        async def on_new(txs, result):
            return None

        task = asyncio.create_task(tracker.run_forever(on_new))
        try:
            await asyncio.sleep(0.3)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        assert tracker._gw200_streak == 0, "clean poll must reset the streak"

    asyncio.run(run())


if __name__ == "__main__":
    test_call_storm_stretch()
    test_call_storm_streak_increments()
    test_fresh_login_respects_storm_gate()
    test_balance_failure_keeps_inbox_rows()
    test_login_spaces_http_calls()
    test_clean_poll_resets_streak()
    test_kick_ends_wait_early()
    print("ALL 7 TESTS PASSED")
