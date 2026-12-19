import asyncio
import struct
import unittest
from unittest.mock import ANY, AsyncMock, call, patch

from bridge.input import InputRouter
from bridge.remote import TVRemote
from tests.packets import entry, keydown, repeat


class InputTests(unittest.IsolatedAsyncioTestCase):
    async def test_binding_overrides_are_local_and_preserve_shortcut_guards(self):
        remote = AsyncMock(spec=TVRemote)
        router = InputRouter(remote, bindings={"mouse3": "home", "f1": "none", "f6": "next"})
        self.addAsyncCleanup(router.close)
        await router.handle(b"DMDN", b"\x03")
        await router.handle(b"CINN", entry())
        await router.handle(b"DMDN", b"\x03")
        await router.handle(b"DKDN", keydown(0xEFBE))
        await router.handle(b"DKDN", keydown(0xEFC2))
        await router.handle(b"DKDN", keydown(0xEFC3, modifiers=2))
        await router.handle(b"DKDN", keydown(0xEFC3))
        await router.handle(b"DKRP", repeat(0xEFC3, 3))
        await router.controls.wait()
        await router.media.wait()
        self.assertEqual(
            remote.button.await_args_list, [call("home", deadline=ANY), call("input", deadline=ANY)]
        )
        remote.playback.assert_awaited_once_with("next", ANY)

    async def test_remapped_repeat_uses_destination_action(self):
        remote = AsyncMock(spec=TVRemote)
        router = InputRouter(remote, bindings={"left": "home", "f1": "volumeup", "mouse4": "none"})
        self.addAsyncCleanup(router.close)
        await router.handle(b"CINN", entry())
        await router.handle(b"DMDN", b"\x04")
        for key in (0xEF51, 0xEFBE):
            await router.handle(b"DKDN", keydown(key))
            await router.handle(b"DKRP", repeat(key, 3))
        await router.controls.wait()
        await router.volume.wait()
        remote.button.assert_awaited_once_with("home", deadline=ANY)
        self.assertEqual(sum(len(c.args[0][1]) for c in remote.adjust_volume.await_args_list), 4)

    async def test_scaled_scroll_accumulates_partial_ticks_and_inverts_both_axes(self):
        remote = AsyncMock(spec=TVRemote)
        router = InputRouter(remote, scroll_speed=0.5, invert_scroll=True)
        await router.handle(b"CINN", entry())
        for _ in range(2):
            await router.handle(b"DMWM", struct.pack("!hh", 120, -120))
        remote.scroll.assert_awaited_once_with(-1, 1, deadline=ANY)

    async def test_decimal_scroll_speed_reaches_exact_tick_on_both_axes(self):
        remote = AsyncMock(spec=TVRemote)
        router = InputRouter(remote, scroll_speed=0.32)
        self.addAsyncCleanup(router.close)
        await router.handle(b"CINN", entry())
        for _ in range(25):
            await router.handle(b"DMWM", struct.pack("!hh", 120, -120))
        self.assertEqual(remote.scroll.await_args_list, [call(1, -1, deadline=ANY)] * 8)

    async def test_media_survives_screen_exit_but_disconnect_cancels_it(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def slow_mute(deadline):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        remote = AsyncMock()
        remote.toggle_mute.side_effect = slow_mute
        router = InputRouter(remote)
        async with asyncio.timeout(1):
            await router.handle(b"CINN", entry(10, 20))
            await router.handle(b"DKDN", keydown(0xE0AD))
            await started.wait()
            await router.handle(b"DKDN", keydown(0xE0B3, button=2))
            await router.handle(b"COUT", b"")
            self.assertFalse(cancelled.is_set())
            await router.close()
        self.assertTrue(cancelled.is_set())
        remote.playback.assert_not_awaited()

    async def test_cancelling_screen_exit_during_control_cleanup_propagates(self):
        started = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()

        async def slow_text(value, *, deadline):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()

        remote = AsyncMock()
        remote.text.side_effect = slow_text
        router = InputRouter(remote)
        async with asyncio.timeout(1):
            await router.handle(b"CINN", entry(10, 20))
            await router.handle(b"DKDN", keydown(ord("a")))
            await started.wait()
            leaving = asyncio.create_task(router.handle(b"COUT", b""))
            try:
                await cleaning.wait()
                leaving.cancel()
            finally:
                release.set()
            await asyncio.gather(leaving, return_exceptions=True)
            await router.close()
        self.assertTrue(leaving.cancelled())

    async def test_expired_text_does_not_replay_when_worker_catches_up(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        await router.handle(b"CINN", entry(10, 20))
        with patch("bridge.input.monotonic", return_value=10) as clock:
            await router.handle(b"DKDN", keydown(ord("a")))
            clock.return_value = 11
            await router.handle(b"DKDN", keydown(ord("b"), button=2))
            await router.controls.wait()
        remote.text.assert_awaited_once_with("b", deadline=ANY)

    async def test_keypad_routes_digits_operators_and_navigation(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        await router.handle(b"CINN", entry())
        for key in (0xEFB1, 0xEFAE, 0xEFB2, 0xEF8D, 0xEF96):
            await router.handle(b"DKDN", keydown(key))
        await router.handle(b"DKDN", keydown(0xEF89, 1))
        await router.controls.wait()
        self.assertEqual(
            remote.method_calls,
            [
                call.text("1", deadline=ANY),
                call.text(".", deadline=ANY),
                call.text("2", deadline=ANY),
                call.button("ok", deadline=ANY),
                call.button("left", deadline=ANY),
                call.button("shifttab", deadline=ANY),
            ],
        )

    async def test_mouse_back_uses_only_first_side_button(self):
        remote = AsyncMock(spec=TVRemote)
        router = InputRouter(remote)
        await router.handle(b"CINN", entry())
        for button in (2, 3, 4, 5):
            await router.handle(b"DMDN", bytes([button]))
            await router.handle(b"DMUP", bytes([button]))
            await router.controls.wait()
            expected = [call.button("back", deadline=ANY)] if button == 4 else []
            self.assertEqual(remote.method_calls, expected, button)
            remote.reset_mock()

    async def test_remote_shortcuts_fire_once_per_press(self):
        remote = AsyncMock(spec=TVRemote)
        router = InputRouter(remote)
        await router.handle(b"CINN", entry())
        for key in (0xEF50, 0xE0A6, 0xEFBE, 0xEFBF, 0xEFC0, 0xEFC1, 0xEFC2):
            await router.handle(b"DKDN", keydown(key, modifiers=0x02))
            await router.handle(b"DKDN", keydown(key))
            await router.handle(b"DKRP", repeat(key, 2))
        await router.controls.wait()
        self.assertEqual(
            remote.method_calls,
            [
                call.button(name, deadline=ANY)
                for name in ("home", "back", "red", "green", "yellow", "blue", "input")
            ],
        )

    async def test_batched_key_repeats_are_counted_and_bounded(self):
        for key, count, expected in (
            (0xEF08, 4, [call.backspace(deadline=ANY)] * 4),
            (0xEFFF, 2, [call.button("delete", deadline=ANY)] * 2),
            (0xEF51, 3, [call.button("left", deadline=ANY)] * 3),
            (0xE0AF, 2, [call.adjust_volume((1, (ANY, ANY)))]),
            (ord("a"), 3, [call.text("a", deadline=ANY)] * 3),
            (ord("a"), 0, []),
            (ord("a"), 65535, [call.text("a", deadline=ANY)] * 32),
            (0xE0AD, 4, []),
            (0xE0B3, 4, []),
        ):
            with self.subTest(key=key, count=count):
                remote = AsyncMock(spec=TVRemote)
                router = InputRouter(remote)
                await router.handle(b"CINN", entry())
                await router.handle(b"DKDN", keydown(key, button=7))
                await router.controls.wait()
                await router.media.wait()
                await router.volume.wait()
                remote.reset_mock()
                body = repeat(key, count, button=7) + struct.pack("!I", 2) + b"en"
                await router.handle(b"DKRP", body)
                await router.controls.wait()
                await router.media.wait()
                await router.volume.wait()
                self.assertEqual(remote.method_calls, expected)

    async def test_navigation_respects_shift_and_key_repeat(self):
        for command in (b"DKDN", b"DKDL", b"DKRP"):
            for key, modifiers, expected in (
                (0xEF09, 0, call.button("tab", deadline=ANY)),
                (0xEF09, 1, call.button("shifttab", deadline=ANY)),
                (0xEE20, 0, call.button("shifttab", deadline=ANY)),
                (0xEF08, 0, call.backspace(deadline=ANY)),
                (0xEFFF, 0, call.button("delete", deadline=ANY)),
                (0xEF9F, 0, call.button("delete", deadline=ANY)),
                (0xEF08, 0x01, call.backspace(deadline=ANY)),
                (0xEF1B, 0, call.button("back", deadline=ANY)),
                (0xEF55, 0, call.button("pageup", deadline=ANY)),
                (0xEF56, 0, call.button("pagedown", deadline=ANY)),
            ):
                with self.subTest(command=command, key=key, modifiers=modifiers):
                    remote = AsyncMock()
                    router = InputRouter(remote)
                    await router.handle(b"CINN", entry())
                    packet = repeat if command == b"DKRP" else keydown
                    if command == b"DKRP":
                        await router.handle(b"DKDN", keydown(key, modifiers))
                        await router.controls.wait()
                        remote.reset_mock()
                    body = packet(key, modifiers=modifiers)
                    await router.handle(command, body)
                    await router.controls.wait()
                    self.assertEqual(remote.mock_calls, [expected])

    async def test_backspace_ignores_shortcuts_and_input_outside_tv(self):
        for modifier in (0x02, 0x04, 0x08, 0x10):
            for shift in (0, 0x01):
                with self.subTest(modifier=modifier, shift=shift):
                    remote = AsyncMock()
                    router = InputRouter(remote)
                    await router.handle(b"CINN", entry())
                    await router.handle(b"DKDN", keydown(0xEF08, modifier | shift))
                    await router.controls.wait()
                    self.assertEqual(remote.mock_calls, [])

        remote = AsyncMock()
        router = InputRouter(remote)
        for modifiers in (0, 0x01):
            await router.handle(b"DKDN", keydown(0xEF08, modifiers))
        await router.handle(b"CINN", entry())
        await router.handle(b"COUT", b"")
        for modifiers in (0, 0x01):
            await router.handle(b"DKDN", keydown(0xEF08, modifiers))
        await router.controls.wait()
        self.assertEqual(remote.mock_calls, [call.leave()])

    async def test_entry_aligns_both_axes_before_forwarding_motion(self):
        for x, y in ((3839, 700), (0, 1800), (500, 0), (3000, 2159)):
            with self.subTest(x=x, y=y):
                remote = AsyncMock()
                router = InputRouter(remote, align_entry=True)
                await router.handle(b"CINN", entry(x, y))
                await router.handle(b"DMMV", struct.pack("!hh", x + 1, y - 1))
                self.assertEqual(remote.method_calls, [call.align(x, y), call.move(1, -1)])

    async def test_absolute_motion_uses_position_after_relative_motion(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        await router.handle(b"CINN", entry(10, 20))
        await router.handle(b"DMRM", struct.pack("!hh", 5, -3))
        await router.handle(b"DMMV", struct.pack("!hh", 16, 15))
        self.assertEqual(remote.method_calls, [call.move(5, -3), call.move(1, -2)])

    async def test_relative_motion_tracks_screen_edges_without_overshoot(self):
        remote = AsyncMock()
        router = InputRouter(remote, screen_size=(800, 600))
        await router.handle(b"CINN", entry(798, 2))
        await router.handle(b"DMRM", struct.pack("!hh", 10, -10))
        await router.handle(b"DMMV", struct.pack("!hh", 799, 0))
        remote.move.assert_awaited_once_with(10, -10)

    async def test_screen_transitions_reset_pointer_and_gate_input(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        await router.handle(b"DMMV", struct.pack("!hh", 400, 200))
        await router.handle(b"CINN", entry(400, 200))
        await router.handle(b"DMMV", struct.pack("!hh", 404, 198))
        await router.handle(b"COUT", b"")
        await router.handle(b"DMDN", b"\x01")
        await router.handle(b"CINN", entry())
        await router.handle(b"DMDN", b"\x01")
        await router.handle(b"DKDN", keydown(0xEF51))
        await router.handle(b"DKDN", keydown(ord("a")))
        await router.controls.wait()
        remote.move.assert_awaited_once_with(4, -2)
        remote.click.assert_awaited_once()
        remote.button.assert_awaited_once_with("left", deadline=ANY)
        remote.text.assert_awaited_once_with("a", deadline=ANY)
