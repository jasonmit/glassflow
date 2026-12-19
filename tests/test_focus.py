import asyncio
import struct
import unittest
from unittest.mock import ANY, AsyncMock, call, patch

from bridge.input import InputRouter
from bridge.ssh import CommandError
from tests.packets import entry, keydown, repeat


class FocusTests(unittest.IsolatedAsyncioTestCase):
    async def test_early_expiry_reply_allows_only_subsequent_navigation(self):
        remote = AsyncMock()
        remote.click.side_effect = CommandError("Expired in transit", "expired")
        router = InputRouter(remote)
        self.addAsyncCleanup(router.close)
        with (
            patch("bridge.input.monotonic", return_value=10.36) as clock,
            self.assertLogs(level="WARNING"),
        ):
            await router.handle(b"CINN", entry())
            await router.handle(b"DMDN", b"\x01", deadline=10.50)
            await router.controls.wait()
            # An older key was still buffered when the helper replied.
            await router.handle(b"DKDN", keydown(0xEF52), deadline=10.85)
            clock.return_value = 10.40
            # Delete edits the current target and cannot restore lost focus.
            await router.handle(b"DKDN", keydown(0xEFFF, button=3))
            await router.handle(b"DKDN", keydown(0xEF51, button=2))
            await router.controls.wait()
        remote.button.assert_awaited_once_with("left", deadline=ANY)

    async def test_delayed_repeat_expiry_only_allows_navigation_received_after_expiry(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        self.addAsyncCleanup(router.close)
        with patch("bridge.input.monotonic", return_value=10) as clock:
            await router.handle(b"CINN", entry())
            await router.handle(b"DKDN", keydown(0xEF53))
            await router.controls.wait()
            await router.handle(b"DKRP", repeat(0xEF53))
            await router.handle(b"DKUP", keydown(0xEF53))
            clock.return_value = 10.49
            await router.handle(b"DKDN", keydown(0xEF52, button=2))
            clock.return_value = 10.51
            await router.handle(b"DKDN", keydown(0xEF51, button=3))
            clock.return_value = 10.55
            await router.controls.wait()
        self.assertEqual(
            remote.method_calls,
            [
                call.button("right", deadline=ANY),
                call.button("left", deadline=ANY),
            ],
        )

    async def test_navigation_after_click_cancellation_survives_slow_tab(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        release = asyncio.Event()

        async def button(name, **kwargs):
            if name == "tab":
                await release.wait()

        remote.button.side_effect = button
        with patch("bridge.input.monotonic", return_value=10) as clock:
            await router.handle(b"CINN", entry())
            await router.handle(b"DKDN", keydown(0xEF09))
            await router.handle(b"DMDN", b"\x01")
            await router.handle(b"DKDN", keydown(0xEF0D))
            await router.handle(b"DMRM", struct.pack("!hh", 1, 0))
            clock.return_value = 10.1
            await router.handle(b"DKDN", keydown(0xEF51))
            await router.handle(b"DKDN", keydown(ord("x")))
            clock.return_value = 10.2
            release.set()
            await router.controls.wait()
        self.assertEqual(
            remote.method_calls,
            [
                call.button("tab", deadline=ANY),
                call.move(1, 0),
                call.button("left", deadline=ANY),
                call.text("x", deadline=ANY),
            ],
        )

    async def test_expired_repeats_do_not_disable_a_fresh_arrow(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        await router.handle(b"CINN", entry())
        with patch("bridge.input.monotonic", return_value=10) as clock:
            await router.handle(b"DKDN", keydown(0xEF53))
            await router.controls.wait()
            await router.handle(b"DKRP", repeat(0xEF53, 12))
            clock.return_value = 11
            await router.controls.wait()
            clock.return_value = 11.01
            await router.handle(b"DKRP", repeat(0xEF53))
            await router.handle(b"DKUP", keydown(0xEF53))
            await router.handle(b"DKDN", keydown(0xEF51, button=2))
            await router.handle(b"DKDN", keydown(ord("a"), button=3))
            await router.controls.wait()
        self.assertEqual(
            remote.method_calls,
            [
                call.button("right", deadline=ANY),
                call.button("left", deadline=ANY),
                call.text("a", deadline=ANY),
            ],
        )

    async def test_rejected_navigation_can_recover_at_an_already_queued_click(self):
        remote = AsyncMock()
        remote.button.side_effect = [TimeoutError(), None]
        router = InputRouter(remote)
        self.addAsyncCleanup(router.close)
        await router.handle(b"CINN", entry())
        with self.assertLogs(level="WARNING"):
            await router.handle(b"DKDN", keydown(0xEF09))
            await router.handle(b"DKDN", keydown(0xEF09))
            await router.handle(b"DKDN", keydown(ord("x")))
            await router.handle(b"DMDN", b"\x01")
            await router.handle(b"DKDN", keydown(ord("y")))
            await router.controls.wait()
        remote.button.assert_awaited_once()
        remote.click.assert_awaited_once()
        remote.text.assert_awaited_once_with("y", deadline=ANY)

    async def test_expired_navigation_blocks_dependent_text_but_preserves_new_click(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        self.addAsyncCleanup(router.close)
        await router.handle(b"CINN", entry())
        with patch("bridge.input.monotonic", return_value=10) as clock:
            await router.handle(b"DKDN", keydown(0xEF09))
            clock.return_value = 10.6
            await router.handle(b"DKDN", keydown(ord("x")))
            await router.handle(b"DMDN", b"\x01")
            await router.handle(b"DKDN", keydown(ord("y")))
            await router.controls.wait()
        self.assertEqual(
            remote.method_calls, [call.click(deadline=ANY), call.text("y", deadline=ANY)]
        )

    async def test_slow_accepted_text_finishes_before_click_without_blocking_pointer(self):
        for outcome in ("acknowledged", "moved", "left", "timeout", "click_timeout"):
            with self.subTest(outcome=outcome):
                accepted = asyncio.Event()
                release = asyncio.Event()
                events = []

                async def text(value, *, deadline):
                    if value == "a":
                        accepted.set()
                        await release.wait()
                        if outcome == "timeout":
                            raise TimeoutError()
                    events.append(value)

                def click(*, deadline):
                    events.append("click")
                    if outcome == "click_timeout":
                        raise TimeoutError()

                remote = AsyncMock()
                remote.text.side_effect = text
                remote.click.side_effect = click
                router = InputRouter(remote)
                async with asyncio.timeout(1):
                    await router.handle(b"CINN", entry(10, 20))
                    await router.handle(b"DKDN", keydown(ord("a")))
                    await accepted.wait()
                    await router.handle(b"DMDN", b"\x01")
                    remote.click.assert_not_awaited()
                    await router.handle(b"DKDN", keydown(ord("b"), button=2))
                    if outcome == "click_timeout":
                        await router.handle(b"DKDN", keydown(0xEF0D))
                    if outcome == "moved":
                        await router.handle(b"DMMV", struct.pack("!hh", 11, 20))
                        remote.move.assert_awaited_once_with(1, 0)
                    elif outcome == "left":
                        await router.handle(b"COUT", b"")
                    release.set()
                    if outcome in ("timeout", "click_timeout"):
                        with self.assertLogs(level="WARNING"):
                            await router.controls.wait()
                    else:
                        await router.controls.wait()
                expected = {
                    "acknowledged": ["a", "click", "b"],
                    "moved": ["a"],
                    "click_timeout": ["a", "click"],
                }
                self.assertEqual(events, expected.get(outcome, []))
                remote.button.assert_not_awaited()

    async def test_click_follows_earlier_text_and_precedes_later_text(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        await router.handle(b"CINN", entry(10, 20))
        await router.handle(b"DKDN", keydown(ord("a")))
        await router.handle(b"DMDN", b"\x01")
        await router.handle(b"DKDN", keydown(ord("b"), button=2))
        await router.controls.wait()
        self.assertEqual(
            remote.method_calls,
            [call.text("a", deadline=ANY), call.click(deadline=ANY), call.text("b", deadline=ANY)],
        )

    async def test_deferred_click_requires_actual_movement_or_scroll_to_cancel(self):
        for command, deltas, expected in (
            (b"DMMV", [(10, 20)], call.click(deadline=ANY)),
            (b"DMRM", [(0, 0)], call.click(deadline=ANY)),
            (b"DMRM", [(0, -1)], call.move(0, -1)),
            (b"DMWM", [(0, 60)], call.click(deadline=ANY)),
            (b"DMWM", [(0, 60), (0, 60)], call.scroll(0, 1, deadline=ANY)),
        ):
            with self.subTest(command=command, deltas=deltas):
                release = asyncio.Event()
                remote = AsyncMock()

                async def backspace(*, deadline):
                    await release.wait()

                remote.backspace.side_effect = backspace
                router = InputRouter(remote)
                await router.handle(b"CINN", entry(10, 20))
                await router.handle(b"DKDN", keydown(0xEF08))
                await router.handle(b"DMDN", b"\x01")
                remote.click.assert_not_awaited()
                for delta in deltas:
                    await router.handle(command, struct.pack("!hh", *delta))
                release.set()
                await router.controls.wait()
                self.assertEqual(remote.method_calls, [call.backspace(deadline=ANY), expected])

    async def test_click_does_not_block_exit_during_shift_lead(self):
        remote = AsyncMock()
        started = asyncio.Event()
        fired = []

        async def shift_tab(name, *, deadline):
            started.set()
            await asyncio.sleep(0.08)
            fired.append(name)

        remote.button.side_effect = shift_tab
        router = InputRouter(remote)
        await router.handle(b"CINN", entry())
        await router.handle(b"DKDN", keydown(0xEF09, 1))
        await started.wait()
        await router.handle(b"DMDN", b"\x01")
        await router.handle(b"COUT", b"")
        self.assertEqual(fired, [])
        remote.click.assert_not_awaited()

    async def test_exit_can_cancel_click_awaiting_helper(self):
        remote = AsyncMock()

        async def click(*, deadline):
            await asyncio.Event().wait()

        remote.click.side_effect = click
        router = InputRouter(remote)
        await router.handle(b"CINN", entry())
        async with asyncio.timeout(0.5):
            await router.handle(b"DMDN", b"\x01")
            await router.handle(b"COUT", b"")
        remote.click.assert_awaited_once()

    async def test_second_click_does_not_replace_first_behind_slow_text(self):
        release = asyncio.Event()
        remote = AsyncMock()

        async def slow_text(value, *, deadline):
            await release.wait()

        remote.text.side_effect = slow_text
        router = InputRouter(remote)
        async with asyncio.timeout(1):
            await router.handle(b"CINN", entry(10, 20))
            await router.handle(b"DKDN", keydown(ord("a")))
            await router.handle(b"DMDN", b"\x01")
            await router.handle(b"DMDN", b"\x01")
            release.set()
            await router.controls.wait()
        self.assertEqual(remote.click.await_count, 2)

    async def test_slow_control_preserves_text_before_click_but_not_across_reentry(self):
        for boundary in ("click", "moved", "reentry"):
            with self.subTest(boundary=boundary):
                started = asyncio.Event()
                release = asyncio.Event()

                async def slow_button(name, *, deadline):
                    started.set()
                    await release.wait()

                remote = AsyncMock()
                remote.button.side_effect = slow_button
                router = InputRouter(remote)
                async with asyncio.timeout(1):
                    await router.handle(b"CINN", entry(10, 20))
                    await router.handle(b"DKDN", keydown(0xEF51))
                    await started.wait()
                    await router.handle(b"DKDN", keydown(ord("a"), button=2))
                    await router.handle(b"DMMV", struct.pack("!hh", 11, 20))
                    remote.move.assert_awaited_once_with(1, 0)
                    if boundary == "reentry":
                        await router.handle(b"COUT", b"")
                        await router.handle(b"CINN", entry(10, 20))
                    else:
                        await router.handle(b"DMDN", b"\x01")
                        remote.click.assert_not_awaited()
                    await router.handle(b"DKDN", keydown(ord("b"), button=3))
                    if boundary == "moved":
                        await router.handle(b"DMMV", struct.pack("!hh", 12, 20))
                        await router.handle(b"DKDN", keydown(ord("c")))
                    release.set()
                    await router.controls.wait()
                expected = {
                    "click": [
                        call.text("a", deadline=ANY),
                        call.click(deadline=ANY),
                        call.text("b", deadline=ANY),
                    ],
                    "moved": [call.move(1, 0), call.text("a", deadline=ANY)],
                    "reentry": [call.leave(), call.text("b", deadline=ANY)],
                }
                self.assertEqual(
                    remote.method_calls,
                    [
                        call.button("left", deadline=ANY),
                        call.move(1, 0),
                        *expected[boundary],
                    ],
                )

    async def test_dropped_click_blocks_edits_until_new_target(self):
        for reason in ("failed edit", "full queue"):
            with self.subTest(reason=reason):
                remote = AsyncMock()
                router = InputRouter(remote)
                await router.handle(b"CINN", entry())
                if reason == "failed edit":
                    remote.text.side_effect = [OSError(), None, None]
                else:
                    release = asyncio.Event()

                    async def blocked(name, *, deadline):
                        await release.wait()

                    remote.button.side_effect = blocked
                    await router.handle(b"DKDN", keydown(0xEF09))
                    await asyncio.sleep(0)
                    await router.handle(b"DKDN", keydown(ord("a"), button=2))
                    for count in (32, 32, 32, 31):
                        await router.handle(b"DKRP", repeat(ord("a"), count, button=2))
                with self.assertLogs(level="WARNING"):
                    if reason == "failed edit":
                        await router.handle(b"DKDN", keydown(ord("a")))
                        await router.handle(b"DKDN", keydown(ord("x")))
                    await router.handle(b"DMDN", b"\x01")
                    if reason == "failed edit":
                        await router.handle(b"DKDN", keydown(ord("y")))
                    if reason == "full queue":
                        release.set()
                    await router.controls.wait()
                remote.click.assert_not_awaited()
                await router.handle(b"DKDN", keydown(ord("b")))
                await router.handle(b"DKDN", keydown(0xEF08))
                await router.controls.wait()
                await router.handle(b"DMDN", b"\x01")
                await router.handle(b"DKDN", keydown(ord("c")))
                await router.controls.wait()
                before = "ax" if reason == "failed edit" else "a" * 128
                self.assertEqual(
                    [c.args[0] for c in remote.text.await_args_list], list(before + "c")
                )
                remote.backspace.assert_not_awaited()

    async def test_failed_focus_change_discards_dependent_typing(self):
        for error in (OSError("refused"), TimeoutError()):
            with self.subTest(error=error):
                remote = AsyncMock()
                remote.button.side_effect = error
                router = InputRouter(remote)
                await router.handle(b"CINN", entry())
                with self.assertLogs(level="WARNING"):
                    await router.handle(b"DKDN", keydown(0xEF09))
                    await router.handle(b"DKDN", keydown(ord("x")))
                    await router.controls.wait()
                await router.handle(b"DKDN", keydown(ord("z")))
                await router.handle(b"DKDN", keydown(0xEF08))
                await router.controls.wait()
                remote.text.assert_not_awaited()
                remote.backspace.assert_not_awaited()
                await router.handle(b"DMDN", b"\x01")
                await router.handle(b"DKDN", keydown(ord("y")))
                await router.controls.wait()
                remote.text.assert_awaited_once_with("y", deadline=ANY)

    async def test_expired_text_preserves_fresh_input_before_a_deferred_click(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        await router.handle(b"CINN", entry())
        with patch("bridge.input.monotonic", return_value=10) as clock:
            await router.handle(b"DKDN", keydown(ord("a")))
            clock.return_value = 10.4
            await router.handle(b"DKDN", keydown(ord("b")))
            clock.return_value = 10.6
            await router.handle(b"DMDN", b"\x01")
            await router.controls.wait()
        self.assertEqual(
            remote.method_calls, [call.text("b", deadline=ANY), call.click(deadline=ANY)]
        )
