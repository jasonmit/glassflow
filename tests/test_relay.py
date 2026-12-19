import asyncio
import random
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, call, patch

from bridge.__main__ import relay
from bridge.deskflow import exchange
from bridge.input import InputRouter
from tests.packets import entry, keydown
from tests.test_deskflow import frame


async def run_relay(run, router, pointer_loss=None):
    client = SimpleNamespace(run=run)
    monitor = SimpleNamespace(wait_closed=pointer_loss or asyncio.Event().wait)
    await asyncio.wait_for(relay(client, router, monitor), 1)


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_wheel_packet_rejected_before_buffering(self):
        async def run(receive):
            await receive(b"DMWM", bytes(1024))
            self.fail("Malformed wheel packet was queued")

        with self.assertLogs(level="WARNING"):
            await run_relay(run, InputRouter(AsyncMock()))

    async def test_packet_boundaries_do_not_change_click_or_typing(self):
        # Keep Tab outstanding until all input has reached the router.
        rng = random.Random(736)
        paths = [[10, 10, 10], [11, 10, 10], [10, 9, 10], [11, 12, 13]]
        paths.extend(
            rng.choices([0, 9, 10, 10, 11, 1919], k=rng.randrange(3, 10)) + [10] for _ in range(24)
        )
        for path in paths:
            masks = 1 << (len(path) - 1)
            for split in sorted({0, masks - 1, *rng.sample(range(masks), 4)}):
                with (
                    self.subTest(path=path, split=split),
                    patch("bridge.input.monotonic", return_value=10),
                ):
                    await self.replay_motion(path, split)

    async def replay_motion(self, path, split):
        reader = asyncio.StreamReader()
        remote = AsyncMock()
        router = InputRouter(remote)
        started, release, drained, heartbeat = (asyncio.Event() for _ in range(4))

        async def tab(*args, **kwargs):
            started.set()
            await release.wait()

        async def run(receive):
            writer = AsyncMock(spec=asyncio.StreamWriter)
            writer.write.side_effect = lambda packet: (
                heartbeat.set() if packet == frame(b"CALV") else None
            )
            await exchange(reader, writer, b"TV", 1920, 1080, receive)

        def feed(*packets):
            reader.feed_data(b"".join(map(frame, packets)))

        remote.button.side_effect = tab
        handle = router.handle

        key = keydown(ord("x"), button=2)

        async def observe(command, body, *args):
            await handle(command, body, *args)
            if command == b"DKDN" and body == key:
                drained.set()

        router.handle = observe
        task = asyncio.create_task(run_relay(run, router))
        async with asyncio.timeout(1):
            feed(
                b"Synergy" + struct.pack("!HH", 1, 8), b"CINN" + entry(), b"DKDN" + keydown(0xEF09)
            )
            await started.wait()
            feed(b"DMDN\x01")
            for index, x in enumerate(path):
                feed(b"DMMV" + struct.pack("!hh", x, 10))
                if split & (1 << index):
                    feed(b"CALV")
                    await heartbeat.wait()
                    heartbeat.clear()
            feed(b"DKDN" + key)
            await drained.wait()
            release.set()
            await router.controls.wait()
            feed(b"CBYE")
            await task
        expected = int(all(x == 10 for x in path))
        self.assertEqual((remote.click.await_count, remote.text.await_count), (expected, expected))

    async def test_wheel_ticks_keep_completion_time_across_a_stall(self):
        remote = AsyncMock()
        done = asyncio.Event()
        remote.move.side_effect = lambda *_: done.set()

        async def run(receive):
            await receive(b"CINN", entry())
            for when, dy in [(10, 120), (10.1, 60), (10.3, 60), (10.4, -120)]:
                clock.return_value = when
                await receive(b"DMWM", struct.pack("!hh", 0, dy))
            clock.return_value = 10.6
            await receive(b"DMRM", struct.pack("!hh", 1, 0))
            await done.wait()

        with patch("bridge.input.monotonic", return_value=10) as clock:
            await run_relay(run, InputRouter(remote))
        self.assertEqual(
            remote.scroll.await_args_list,
            [
                call(0, 1, deadline=10.8),
                call(0, -1, deadline=10.9),
            ],
        )

    async def test_buffered_wheel_follows_tab_without_waiting_for_key_up(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        scrolled = asyncio.Event()

        async def tab(*args, **kwargs):
            await scrolled.wait()

        remote.button.side_effect = tab
        remote.scroll.side_effect = lambda *args, **kwargs: scrolled.set()

        async def run(receive):
            await receive(b"CINN", entry())
            await receive(b"DKDN", keydown(0xEF09))
            await receive(b"DMWM", struct.pack("!hh", 0, 120))
            await scrolled.wait()
            await router.controls.wait()

        await run_relay(run, router)
        self.assertEqual(
            remote.method_calls,
            [
                call.button("tab", deadline=ANY),
                call.scroll(0, 1, deadline=ANY),
            ],
        )

    async def test_buffered_scroll_cancels_click_before_next_arrow_is_received(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        started, release, scrolled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def button(name, **kwargs):
            started.set()
            await release.wait()

        async def run(receive):
            await receive(b"CINN", entry())
            await receive(b"DKDN", keydown(0xEF09))
            await started.wait()
            await receive(b"DMDN", b"\x01")
            await receive(b"DMWM", struct.pack("!hh", 0, 60))
            await receive(b"DMWM", struct.pack("!hh", 0, 60))
            clock.return_value = 10.1
            await receive(b"DKDN", keydown(0xEF51))
            clock.return_value = 10.2
            await scrolled.wait()
            release.set()
            await router.controls.wait()

        remote.button.side_effect = button
        remote.scroll.side_effect = lambda *args, **kw: scrolled.set()
        with patch("bridge.input.monotonic", return_value=10) as clock:
            await run_relay(run, router)
        self.assertEqual(
            remote.method_calls,
            [
                call.button("tab", deadline=ANY),
                call.scroll(0, 1, deadline=ANY),
                call.button("left", deadline=ANY),
            ],
        )

    async def test_seeded_motion_bursts_match_stepwise_edge_clipping(self):
        rng = random.Random(0xD00D)
        remote = AsyncMock()
        router = InputRouter(remote, screen_size=(800, 600))
        expected = []
        actual = []
        position = [0, 0]
        drained = asyncio.Event()

        def move(dx, dy):
            position[0] = max(0, min(position[0] + dx, 799))
            position[1] = max(0, min(position[1] + dy, 599))

        def scroll(dx, dy, *, deadline):
            actual.append(tuple(position))
            drained.set()

        async def run(receive):
            await receive(b"CINN", entry(0, 0))
            x = y = 0
            for _ in range(24):
                for _ in range(250):
                    dx, dy = rng.randint(-80, 80), rng.randint(-80, 80)
                    x = min(799, max(0, x + dx))
                    y = min(599, max(0, y + dy))
                    await receive(b"DMRM", struct.pack("!hh", dx, dy))
                expected.append((x, y))
                await receive(b"DMWM", struct.pack("!hh", 0, 120))
                await drained.wait()
                drained.clear()

        remote.move.side_effect = move
        remote.scroll.side_effect = scroll
        await run_relay(run, router)
        self.assertEqual(actual, expected)
        self.assertLessEqual(remote.move.await_count, 128 * len(expected))

    async def test_motion_pressure_does_not_refresh_stale_click_or_delay_disconnect(self):
        for disconnect in (False, True):
            with (
                self.subTest(disconnect=disconnect),
                patch("bridge.input.monotonic", return_value=10) as clock,
            ):
                remote = AsyncMock()
                started, finished = asyncio.Event(), asyncio.Event()

                async def align(x, y):
                    started.set()
                    await asyncio.sleep(0)
                    clock.return_value = 10.6

                async def run(receive):
                    await receive(b"CINN", entry())
                    await started.wait()
                    for i in range(350):
                        if i == 150:
                            await receive(b"DMDN", b"\x01")
                        await receive(b"DMRM", struct.pack("!hh", 1, (-1) ** i))
                    if not disconnect:
                        await receive(b"DMWM", struct.pack("!hh", 0, 120))
                        await receive(b"DMMV", struct.pack("!hh", 2, 3))
                        await finished.wait()

                remote.align.side_effect = align
                remote.move.side_effect = lambda *args: finished.set()
                await run_relay(run, InputRouter(remote, align_entry=True))
                remote.click.assert_not_awaited()
                if disconnect:
                    remote.move.assert_not_awaited()
                else:
                    remote.scroll.assert_not_awaited()

    async def test_enter_received_before_failed_tab_is_not_fresh_after_slow_motion(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        started, fail, resume, scrolled = (asyncio.Event() for _ in range(4))

        async def button(name, **kwargs):
            if name == "tab":
                started.set()
                await fail.wait()
                raise TimeoutError()

        async def run(receive):
            await receive(b"CINN", entry())
            await receive(b"DKDN", keydown(0xEF09))
            await started.wait()
            await receive(b"DMRM", struct.pack("!hh", 1, 1))
            await receive(b"DKDN", keydown(0xEF0D, button=3))
            fail.set()
            await router.controls.wait()
            resume.set()
            await receive(b"DMWM", struct.pack("!hh", 0, 120))
            await scrolled.wait()
            await router.controls.wait()

        async def move(dx, dy):
            await resume.wait()

        remote.button.side_effect = button
        remote.move.side_effect = move
        remote.scroll.side_effect = lambda *args, **kw: scrolled.set()
        with self.assertLogs(level="WARNING"):
            await run_relay(run, router)
        remote.button.assert_awaited_once_with("tab", deadline=ANY)

    async def test_stalled_alignment_preserves_relative_jitter_and_action_order(self):
        remote = AsyncMock()
        started, release, clicked = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def align(x, y):
            started.set()
            await release.wait()

        async def run(receive):
            await receive(b"CINN", entry())
            await started.wait()
            asyncio.get_running_loop().call_soon(release.set)
            for i in range(500):
                await receive(b"DMRM", struct.pack("!hh", 1, (-1) ** i))
            await receive(b"DMWM", struct.pack("!hh", 0, 120))
            await receive(b"DMDN", b"\x01")
            await clicked.wait()

        remote.align.side_effect = align
        remote.click.side_effect = lambda **kw: clicked.set()
        await run_relay(run, InputRouter(remote, align_entry=True))
        self.assertEqual(sum(c.args[0] for c in remote.move.await_args_list), 500)
        self.assertEqual(sum(c.args[1] for c in remote.move.await_args_list), 0)
        self.assertEqual(
            remote.method_calls[-2:], [call.scroll(0, 1, deadline=ANY), call.click(deadline=ANY)]
        )

    async def test_disconnect_ends_input_before_blocked_motion_resumes(self):
        started, release = asyncio.Event(), asyncio.Event()
        remote = AsyncMock()

        async def move(dx, dy):
            started.set()
            await release.wait()

        async def run(receive):
            await receive(b"CINN", entry())
            await receive(b"DMMV", struct.pack("!hh", 11, 10))
            await started.wait()
            await receive(b"DMDN", b"\x01")
            release.set()  # Motion and disconnect become runnable in the same turn.

        remote.move.side_effect = move
        await run_relay(run, InputRouter(remote))
        remote.click.assert_not_awaited()

    async def test_disconnect_stops_workers_before_an_ack_can_dispatch_more_input(self):
        started, release = asyncio.Event(), asyncio.Event()
        remote = AsyncMock()

        async def button(name, *, deadline):
            started.set()
            await release.wait()

        async def run(receive):
            await receive(b"CINN", entry())
            await receive(b"DKDN", keydown(0xEF09))
            await started.wait()
            await receive(b"DMDN", b"\x01")
            await receive(b"DKDN", keydown(0xE0B3))
            await queued.wait()
            release.set()
            raise EOFError()

        queued = asyncio.Event()
        remote.playback.side_effect = lambda op, deadline: queued.set()
        remote.button.side_effect = button
        with self.assertLogs(level="WARNING"):
            await run_relay(run, InputRouter(remote))
        remote.click.assert_not_awaited()

    async def test_stalled_alignment_does_not_refresh_queued_input(self):
        remote = AsyncMock()
        router = InputRouter(remote, align_entry=True)
        finished = asyncio.Event()

        async def run(receive):
            await receive(b"CINN", entry())
            await receive(b"DMDN", b"\x01")
            await receive(b"DKDN", keydown(0xE0B3))
            await receive(b"DKDN", keydown(0xE0AF))
            await receive(b"DMWM", struct.pack("!hh", 0, 120))
            await receive(b"DMRM", struct.pack("!hh", 1, 0))
            await finished.wait()
            await router.controls.wait()
            await router.media.wait()

        with patch("bridge.input.monotonic", return_value=10) as clock:

            async def align(x, y):
                clock.return_value = 10.65

            remote.align.side_effect = align
            remote.move.side_effect = lambda x, y: finished.set()
            await run_relay(run, router)
        remote.scroll.assert_not_awaited()
        remote.click.assert_not_awaited()
        remote.playback.assert_not_awaited()
        remote.adjust_volume.assert_not_awaited()

    async def test_relative_reversals_clip_at_edge_before_return(self):
        remote = AsyncMock()
        router = InputRouter(remote, screen_size=(800, 600))
        clicked = asyncio.Event()
        remote.click.side_effect = lambda **kwargs: clicked.set()

        async def run(receive):
            await receive(b"CINN", entry(798, 1))
            for x, y in [(10, -10), (-10, 10)]:
                await receive(b"DMRM", struct.pack("!hh", x, y))
            await receive(b"DMMV", struct.pack("!hh", 789, 10))
            await receive(b"DMDN", b"\x01")
            await clicked.wait()

        await run_relay(run, router)
        self.assertEqual(remote.move.await_args_list, [call(10, -10), call(-10, 10)])

    async def test_motion_bursts_during_slow_control_preserve_action_order(self):
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        typed = asyncio.Event()
        remote = AsyncMock()

        async def slow_control(name, *, deadline):
            started.set()
            await release.wait()

        async def run(receive):
            await receive(b"CINN", entry(10, 20))
            await receive(b"DKDN", keydown(0xEF51))
            await started.wait()
            for x in range(11, 511):
                await receive(b"DMMV", struct.pack("!hh", x, 20))
            await receive(b"DMDN", b"\x01")
            await receive(b"DMMV", struct.pack("!hh", 520, 20))
            await receive(b"DKDN", keydown(ord("a"), button=2))
            for _ in range(500):
                await receive(b"DMRM", struct.pack("!hh", -1, 2))
            await receive(b"DMWM", struct.pack("!hh", 0, 120))
            await finished.wait()
            release.set()
            # Movement cancelled the first click. Only a fresh target can accept text.
            await receive(b"DMDN", b"\x01")
            await receive(b"DKDN", keydown(ord("b"), button=3))
            await typed.wait()

        remote.button.side_effect = slow_control
        remote.text.side_effect = lambda text, *, deadline: typed.set()
        remote.scroll.side_effect = lambda dx, dy, **kw: finished.set()
        await run_relay(run, InputRouter(remote))
        self.assertEqual(
            remote.method_calls,
            [
                call.button("left", deadline=ANY),
                call.move(500, 0),
                call.move(10, 0),
                call.move(-500, 1000),
                call.scroll(0, 1, deadline=ANY),
                call.click(deadline=ANY),
                call.text("b", deadline=ANY),
            ],
        )

    async def test_scroll_bursts_preserve_ticks_and_click_boundaries(self):
        finished = asyncio.Event()
        remote = AsyncMock()

        async def run(receive):
            await receive(b"CINN", entry(10, 20))
            for _ in range(256):
                await receive(b"DMWM", struct.pack("!hh", -15, 30))
            await receive(b"DMDN", b"\x01")
            for _ in range(160):
                await receive(b"DMWM", struct.pack("!hh", 0, -15))
            await receive(b"DMWM", struct.pack("!hh", 0, 120))
            await receive(b"DMDN", b"\x01")
            await finished.wait()

        def click(*, deadline):
            if remote.click.await_count == 2:
                finished.set()

        remote.click.side_effect = click
        await run_relay(run, InputRouter(remote))
        totals = []
        for name, args, _ in remote.method_calls:
            if name == "click":
                totals.append("click")
            elif totals and totals[-1] != "click" and totals[-1][1] * args[1] > 0:
                totals[-1] = tuple(a + b for a, b in zip(totals[-1], args))
            else:
                totals.append(args)
        self.assertEqual(totals, [(-32, 64), "click", (0, -20), (0, 1), "click"])

    async def test_control_timeout_skips_failed_key_without_ending_session(self):
        finished = asyncio.Event()
        remote = AsyncMock()
        remote.toggle_mute.side_effect = TimeoutError()
        remote.text.side_effect = lambda text, *, deadline: finished.set()

        async def run(receive):
            await receive(b"CINN", entry(10, 20))
            for key in (0xE0AD, ord("a")):
                await receive(b"DKDN", keydown(key))
            await finished.wait()
            await receive(b"COUT", b"")
            await receive(b"DKDN", keydown(ord("b")))

        with self.assertLogs(level="WARNING"):
            await run_relay(run, InputRouter(remote))
        remote.toggle_mute.assert_awaited_once()
        remote.text.assert_awaited_once_with("a", deadline=ANY)

    async def test_leaving_tv_keeps_pending_click_and_drops_trailing_motion(self):
        left = asyncio.Event()
        router = AsyncMock()

        async def handle(command, body, deadline, moved):
            if command == b"COUT":
                left.set()

        async def run(receive):
            await receive(b"CINN", entry())
            await receive(b"DMMV", struct.pack("!hh", 11, 10))
            await receive(b"DMDN", b"\x01")
            await receive(b"DMMV", struct.pack("!hh", 12, 10))
            await receive(b"COUT", b"")
            await left.wait()

        router.handle.side_effect = handle
        await run_relay(run, router)
        self.assertEqual(
            [args[0] for args, _ in router.handle.await_args_list],
            [b"CINN", b"DMMV", b"DMDN", b"COUT"],
        )
