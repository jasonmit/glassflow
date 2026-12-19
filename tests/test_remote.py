import asyncio
import struct
import unittest
from unittest.mock import ANY, AsyncMock, call, patch

from bridge.input import InputRouter
from bridge.remote import TVRemote
from tests.packets import entry, keydown, repeat


class RemoteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ssh = AsyncMock()

        self.remote = TVRemote(self.ssh)
        self.router = InputRouter(self.remote)
        self.addAsyncCleanup(self.router.close)

    async def volume_key(self, step):
        await self.router.handle(b"DKDN", keydown(0xE0AF if step == 1 else 0xE0AE))

    async def test_media_keys_send_one_command_per_press_in_order(self):
        await self.router.handle(b"CINN", entry())
        for key in (0xE0B0, 0xE0B1, 0xE0B2):
            await self.router.handle(b"DKDN", keydown(key))
            await self.router.handle(b"DKRP", repeat(key, 3))
        await self.router.media.wait()
        self.assertEqual(
            self.ssh.request.await_args_list,
            [call(op, None, deadline=ANY) for op in ("next", "previous", "stop")],
        )

    async def test_volume_down_uses_current_tv_level_after_external_change(self):
        level = 45

        async def request(op, value=None, *, deadline=None):
            nonlocal level
            if op == "audio":
                return {"volume": level}
            level = value["level"] + value["step"]
            return level

        self.ssh.request.side_effect = request
        await self.router.handle(b"CINN", entry())
        await self.router.handle(b"DKDN", keydown(0xE0AF))
        await self.router.volume.wait()
        self.assertEqual(level, 46)
        level = 10
        await self.router.handle(b"DKDN", keydown(0xE0AE))
        await self.router.volume.wait()
        self.assertEqual(level, 9)

    async def test_slow_volume_does_not_block_pointer_and_batches_in_order(self):
        started, release = asyncio.Event(), asyncio.Event()
        levels = iter([98, 99, 100])

        async def request(op, value=None, *, deadline=None):
            if op == "audio":
                return {"volume": next(levels)}
            if op == "volume":
                started.set()
                await release.wait()

        self.ssh.request.side_effect = request
        async with asyncio.timeout(1):
            await self.router.handle(b"CINN", entry())
            await self.router.handle(b"DKDN", keydown(0xE0AF))
            await started.wait()
            await self.router.handle(b"DKRP", repeat(0xE0AF, 4))
            await self.router.handle(b"DKDN", keydown(0xE0AE))
            await self.router.handle(b"DMMV", struct.pack("!hh", 12, 10))
            await self.router.handle(b"DMDN", b"\x01")
            await self.router.handle(b"DMWM", struct.pack("!hh", 0, 120))
            self.assertEqual(
                self.ssh.method_calls,
                [
                    call.request("audio"),
                    call.request("volume", {"level": 98, "step": 1, "ages": [0]}, deadline=ANY),
                    call.stream("pointer", {"move": {"dx": 2, "dy": 0}}),
                    call.request("pointer", {"click": True}, deadline=ANY),
                    call.stream("pointer", {"scroll": {"dx": 0, "dy": 1}}, deadline=ANY),
                ],
            )
            release.set()
            await self.router.volume.wait()
            self.assertEqual(
                self.ssh.request.await_args_list[3:],
                [
                    call("audio"),
                    call("volume", {"level": 99, "step": 1, "ages": [0] * 4}, deadline=ANY),
                    call("audio"),
                    call("volume", {"level": 100, "step": -1, "ages": [0]}, deadline=ANY),
                ],
            )

    async def test_slow_volume_lookup_expires_steps_and_queued_reversals(self):
        def request(op, value=None):
            clock.return_value = 10.5
            return {"volume": 50}

        self.ssh.request.side_effect = request
        await self.router.handle(b"CINN", entry())
        with (
            patch("bridge.remote.monotonic", return_value=10) as clock,
            patch("bridge.input.monotonic", clock),
        ):
            for step in (1, -1, 1):
                await self.volume_key(step)
            await self.router.volume.wait()
        self.ssh.request.assert_awaited_once_with("audio")

    async def test_merged_volume_counts_only_steps_still_fresh_after_lookup(self):
        levels = iter([50, 52])

        def request(op, value=None, *, deadline=None):
            clock.return_value = 10.5
            if op == "audio":
                return {"volume": next(levels)}

        self.ssh.request.side_effect = request
        await self.router.handle(b"CINN", entry())
        with (
            patch("bridge.remote.monotonic", return_value=10) as clock,
            patch("bridge.input.monotonic", clock),
        ):
            await self.volume_key(1)
            clock.return_value = 10.25
            for step in (1, 1, -1):
                await self.volume_key(step)
            await self.router.volume.wait()
        self.assertEqual(
            self.ssh.request.await_args_list,
            [
                call("audio"),
                call("volume", {"level": 50, "step": 1, "ages": [0, 0]}, deadline=10.75),
                call("audio"),
                call("volume", {"level": 52, "step": -1, "ages": [0]}, deadline=10.75),
            ],
        )

    async def test_disconnect_cancels_audio_lookup_and_discards_queued_steps(self):
        started = asyncio.Event()
        lookup = asyncio.Future()

        async def read(op):
            started.set()
            await lookup

        self.ssh.request.side_effect = read
        async with asyncio.timeout(1):
            await self.router.handle(b"CINN", entry())
            await self.volume_key(1)
            await started.wait()
            await self.volume_key(-1)
            await self.router.close()
        self.assertTrue(lookup.cancelled())
        self.ssh.request.assert_awaited_once_with("audio")

    async def test_failed_read_drops_backlog_and_uncertain_write_requires_fresh_level(self):
        self.ssh.request.side_effect = [{}, {"volume": 10}, TimeoutError(), {"volume": 12}, None]
        await self.router.handle(b"CINN", entry())
        with self.assertLogs(level="WARNING"):
            await self.volume_key(1)
            await self.volume_key(-1)
            await self.router.volume.wait()
            self.ssh.request.assert_awaited_once_with("audio")
            for step in (-1, 1):
                await self.volume_key(step)
                await self.router.volume.wait()
        self.assertEqual(
            self.ssh.request.await_args_list,
            [
                call("audio"),
                call("audio"),
                call("volume", {"level": 10, "step": -1, "ages": [0]}, deadline=ANY),
                call("audio"),
                call("volume", {"level": 12, "step": 1, "ages": [0]}, deadline=ANY),
            ],
        )

    async def test_volume_overload_keeps_latest_direction(self):
        self.ssh.request.side_effect = lambda op, *args, **kw: (
            {"volume": 50} if op == "audio" else 50
        )
        await self.router.handle(b"CINN", entry())
        for _ in range(20):
            await self.volume_key(1)
            await self.volume_key(-1)
        await self.volume_key(1)
        await self.router.volume.wait()
        steps = [
            c.args[1]["step"] for c in self.ssh.request.await_args_list if c.args[0] == "volume"
        ]
        self.assertEqual(steps[-2:], [-1, 1])

    async def test_slow_audio_lookup_expires_mute_and_queued_media_but_not_fresh_input(self):
        def audio(op, value=None, *, deadline=None):
            clock.return_value = 11
            return {"muted": False}

        self.ssh.request.side_effect = audio
        with (
            patch("bridge.input.monotonic", return_value=10) as clock,
            patch("bridge.remote.monotonic", clock),
        ):
            await self.router.handle(b"CINN", entry())
            for key in (0xE0AD, 0xE0B3, 0xE0AD):
                await self.router.handle(b"DKDN", keydown(key))
            await self.router.handle(b"COUT", b"")
            await self.router.media.wait()
            self.ssh.request.assert_awaited_once_with("audio")
            await self.router.handle(b"CINN", entry())
            await self.router.handle(b"DKDN", keydown(0xE0B3))
            clock.return_value = 11.25
            await self.router.media.wait()
            self.ssh.request.assert_awaited_with("playpause", None, deadline=11.5)

    async def test_media_keys_toggle_once_per_press_even_on_immediate_exit(self):
        self.ssh.request.side_effect = [{"muted": False}, None, {"muted": True}, None, None]
        await self.router.handle(b"DKDN", keydown(0xE0AD))
        await self.router.handle(b"CINN", entry())
        for key in (0xE0AD, 0xE0AD, 0xE0B3):
            await self.router.handle(b"DKDN", keydown(key))
            await self.router.handle(b"DKRP", repeat(key))
        await self.router.handle(b"COUT", b"")
        await self.router.media.wait()
        self.assertEqual(
            self.ssh.request.await_args_list,
            [
                call("audio"),
                call("mute", True, deadline=ANY),
                call("audio"),
                call("mute", False, deadline=ANY),
                call("playpause", None, deadline=ANY),
            ],
        )

    async def test_volume_keys_only_control_tv_while_screen_active(self):
        self.ssh.request.side_effect = [{"volume": 10}, 7, {"volume": 7}, 10]
        for key in (0xE0AE, 0xE0AF):
            await self.router.handle(b"DKDN", keydown(key))
            await self.router.handle(b"CINN", entry())
            await self.router.handle(b"DKDN", keydown(key))
            await self.router.handle(b"DKDL", keydown(key))
            await self.router.handle(b"DKRP", repeat(key))
            for modifier in (2, 4, 8, 16):
                await self.router.handle(b"DKDN", keydown(key, modifier))
            await self.router.handle(b"COUT", b"")
            await self.router.volume.wait()
        self.assertEqual(
            self.ssh.request.await_args_list,
            [
                call("audio"),
                call("volume", {"level": 10, "step": -1, "ages": [ANY, ANY, 0]}, deadline=ANY),
                call("audio"),
                call("volume", {"level": 7, "step": 1, "ages": [ANY, ANY, 0]}, deadline=ANY),
            ],
        )

    async def test_large_motion_preserves_both_axes_after_alignment(self):
        await self.remote.align(0, 800)
        await self.remote.move(12001, -202)
        self.assertEqual(
            self.ssh.stream.await_args_list,
            [
                call("pointer", {"align": {"x": 0, "y": 800}}),
                call("pointer", {"move": {"dx": 12001, "dy": -202}}),
            ],
        )

    async def test_fractional_scroll_accumulates_per_axis_and_resets_on_entry(self):
        await self.router.handle(b"CINN", entry())
        for x, y in [(0, -15)] * 8 + [(60, 120), (60, 0), (-300, 60)]:
            await self.router.handle(b"DMWM", struct.pack("!hh", x, y))
        await self.router.handle(b"COUT", b"")
        await self.router.handle(b"CINN", entry())
        await self.router.handle(b"DMWM", struct.pack("!hh", -60, 60))
        self.assertEqual(
            self.ssh.stream.await_args_list,
            [
                call("pointer", {"scroll": {"dx": 0, "dy": -1}}, deadline=ANY),
                call("pointer", {"scroll": {"dx": 0, "dy": 1}}, deadline=ANY),
                call("pointer", {"scroll": {"dx": -1, "dy": 0}}, deadline=ANY),
                call("pointer", {"scroll": {"dx": 2, "dy": 0}}, deadline=ANY),
                call("leave", None),
            ],
        )

    async def test_typing_and_backspace_share_text_route(self):
        await self.remote.text("é", deadline=10)
        await self.remote.backspace(deadline=11)
        self.assertEqual(
            self.ssh.request.await_args_list,
            [
                call("text", {"text": "é", "replace": 0}, deadline=10),
                call("text", {"text": "", "replace": 1}, deadline=11),
            ],
        )
