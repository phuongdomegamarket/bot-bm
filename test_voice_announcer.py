"""Offline checks for transaction voice routing and the live queue."""

from __future__ import annotations

import asyncio
import os
import unittest
from types import SimpleNamespace

from voice_announcer import VoiceAnnouncer, voice_text_for


class VoiceQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_gate_opens_and_consumes_new_transaction(self) -> None:
        voice = VoiceAnnouncer(SimpleNamespace(voice_client=None), "voice")
        spoken: list[str] = []

        async def speak(text: str) -> None:
            self.assertFalse(voice._live_only)
            spoken.append(text)

        voice._speak = speak  # type: ignore[method-assign]
        voice.schedule_go_live(delay=0.001)
        voice.start()
        voice.announce("giao dịch mới")
        for _ in range(100):
            if spoken:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(spoken, ["giao dịch mới"])
        await voice.stop()

    async def test_startup_backlog_does_not_speak(self) -> None:
        voice = VoiceAnnouncer(SimpleNamespace(voice_client=None), "voice")
        voice.announce("giao dịch lịch sử")
        self.assertEqual(voice._queue.qsize(), 0)
        self.assertTrue(voice._startup)

    async def test_missing_channel_env_is_reported(self) -> None:
        from unittest.mock import patch
        from voice_announcer import create_from_env, set_log_sink

        messages: list[tuple[str, str]] = []
        set_log_sink(lambda level, message: messages.append((level, message)))
        try:
            with patch.dict(os.environ, {"VOICE_CHANNEL": "  "}, clear=False):
                self.assertIsNone(await create_from_env(SimpleNamespace()))
            self.assertEqual(messages, [("warning", "voice disabled: VOICE_CHANNEL is empty")])
        finally:
            set_log_sink(None)

    async def test_voice_checkpoints_reach_cloud_log_sink(self) -> None:
        from voice_announcer import set_log_sink

        messages: list[tuple[str, str]] = []
        set_log_sink(lambda level, message: messages.append((level, message)))
        try:
            voice = VoiceAnnouncer(SimpleNamespace(voice_client=None), "voice")
            spoken: list[str] = []

            async def speak(text: str) -> None:
                spoken.append(text)

            voice._speak = speak  # type: ignore[method-assign]
            voice.start()
            voice.go_live()
            voice.announce("giao dịch mới")
            for _ in range(100):
                if any("voice finished" in message for _, message in messages):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(spoken, ["giao dịch mới"])
            text = "\n".join(message for _, message in messages)
            self.assertIn("voice worker started", text)
            self.assertIn("voice queued", text)
            self.assertIn("voice finished", text)
            await voice.stop()
        finally:
            set_log_sink(None)


    async def test_stale_voice_client_is_torn_down_before_reconnect(self) -> None:
        """A dead voice session must not block reconnect with 'Already connected'."""
        torn_down: list[bool] = []
        connects: list[int] = []

        fresh = SimpleNamespace(average_latency=0.05)
        channel = SimpleNamespace(name="voice transactions")

        async def connect(*, self_deaf=False):
            connects.append(1)
            return fresh

        channel.connect = connect

        guild = SimpleNamespace(voice_client=None, voice_channels=[channel])
        stale = SimpleNamespace(is_connected=lambda: False)

        async def stale_disconnect(force=False):
            torn_down.append(force)
            guild.voice_client = None

        stale.disconnect = stale_disconnect
        guild.voice_client = stale

        voice = VoiceAnnouncer(guild, "voice transactions")
        vc = await voice._ensure_connected()

        self.assertIs(vc, fresh)
        self.assertEqual(torn_down, [True])
        self.assertEqual(connects, [1])


if __name__ == "__main__":
    unittest.main()
