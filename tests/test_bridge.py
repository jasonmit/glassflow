import asyncio
import struct
import unittest
from unittest.mock import AsyncMock, call, patch

from bridge.__main__ import relay
from bridge.availability import supervise
from bridge.deskflow import exchange, read_frame
from bridge.input import InputRouter


def frame(payload):
    return struct.pack("!I", len(payload)) + payload


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_leaving_tv_keeps_pending_click_and_drops_trailing_motion(self):
        left = asyncio.Event()
        router = AsyncMock()
        remote = AsyncMock()

        async def handle(command, body):
            if command == b"COUT":
                left.set()

        async def run(receive):
            await receive(b"CINN", struct.pack("!hhIH", 10, 10, 0, 0))
            await receive(b"DMMV", struct.pack("!hh", 11, 10))
            await receive(b"DMDN", b"\x01")
            await receive(b"DMMV", struct.pack("!hh", 12, 10))
            await receive(b"COUT", b"")
            await left.wait()

        async def wait_for_pointer_loss():
            await asyncio.Future()

        router.handle.side_effect = handle
        remote.wait_for_pointer_loss.side_effect = wait_for_pointer_loss
        client = AsyncMock()
        client.run.side_effect = run
        await asyncio.wait_for(relay(client, router, remote), 1)
        self.assertEqual([args[0] for args, _ in router.handle.await_args_list],
                         [b"CINN", b"DMMV", b"DMDN", b"COUT", b"COUT"])

    async def test_backspace_mapping_respects_shift_and_key_repeat(self):
        for command in (b"DKDN", b"DKDL", b"DKRP"):
            for key, modifiers, expected in (
                (0xef08, 0, call.backspace()),
                (0xef08, 0x01, call.button("back")),
                (0xef1b, 0, call.button("back")),
            ):
                with self.subTest(command=command, key=key, modifiers=modifiers):
                    remote = AsyncMock()
                    router = InputRouter(remote)
                    await router.handle(b"CINN", struct.pack("!hhIH", 10, 10, 0, 0))
                    if command == b"DKRP":
                        body = struct.pack("!HHHH", key, modifiers, 1, 1)
                    else:
                        body = struct.pack("!HHH", key, modifiers, 1)
                    await router.handle(command, body)
                    self.assertEqual(remote.mock_calls, [expected])

    async def test_backspace_ignores_shortcuts_and_input_outside_tv(self):
        for modifier in (0x02, 0x04, 0x08, 0x10):
            for shift in (0, 0x01):
                with self.subTest(modifier=modifier, shift=shift):
                    remote = AsyncMock()
                    router = InputRouter(remote)
                    await router.handle(b"CINN", struct.pack("!hhIH", 10, 10, 0, 0))
                    await router.handle(b"DKDN", struct.pack("!HHH", 0xef08, modifier | shift, 1))
                    self.assertEqual(remote.mock_calls, [])

        remote = AsyncMock()
        router = InputRouter(remote)
        for modifiers in (0, 0x01):
            await router.handle(b"DKDN", struct.pack("!HHH", 0xef08, modifiers, 1))
        await router.handle(b"CINN", struct.pack("!hhIH", 10, 10, 0, 0))
        await router.handle(b"COUT", b"")
        for modifiers in (0, 0x01):
            await router.handle(b"DKDN", struct.pack("!HHH", 0xef08, modifiers, 1))
        self.assertEqual(remote.mock_calls, [])

    async def test_pointer_loss_closes_idle_deskflow_session(self):
        registered = asyncio.Event()
        closed = asyncio.Event()
        client = AsyncMock()
        router = AsyncMock()
        remote = AsyncMock()

        async def run(on_input):
            registered.set()
            try:
                await asyncio.Future()
            finally:
                closed.set()

        async def pointer_loss():
            await registered.wait()
            raise ConnectionError("pointer closed")

        client.run = run
        remote.wait_for_pointer_loss = pointer_loss
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(relay(client, router, remote), 1)
        self.assertTrue(closed.is_set())
        router.handle.assert_awaited_once_with(b"COUT", b"")

    async def test_entry_aligns_both_axes_before_forwarding_motion(self):
        for x, y, sweep, offset in (
            (3839, 700, (10000, -10000), (0, 700)),
            (0, 1800, (-10000, 10000), (0, -359)),
            (500, 0, (-10000, -10000), (500, 0)),
            (3000, 2159, (10000, 10000), (-839, 0)),
        ):
            with self.subTest(x=x, y=y):
                remote = AsyncMock()
                router = InputRouter(remote, entry_geometry=(3840, 2160))
                await router.handle(b"CINN", struct.pack("!hhIH", x, y, 0, 0))
                await router.handle(b"DMMV", struct.pack("!hh", x + 1, y - 1))
                self.assertEqual([call.args for call in remote.move.await_args_list],
                                 [sweep, offset, (1, -1)])

    async def test_registration_and_keepalive(self):
        reader = asyncio.StreamReader()
        hello = frame(b"Synergy" + struct.pack("!HH", 1, 8))
        reader.feed_data(hello[:3])
        asyncio.get_running_loop().call_soon(
            reader.feed_data, hello[3:] + frame(b"QINF") + frame(b"CALV") + frame(b"CBYE")
        )
        writer = AsyncMock()
        output = []
        writer.write = output.append
        await exchange(reader, writer, b"TV", 1920, 1080, AsyncMock())
        self.assertEqual(output, [
            frame(b"Synergy" + struct.pack("!HHI", 1, 8, 2) + b"TV"),
            frame(b"DINF" + struct.pack("!7h", 0, 0, 1920, 1080, 0, 960, 540)),
            frame(b"CALV"),
        ])

    async def test_server_heartbeat_changes_read_deadline_until_reset(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b"".join(map(frame, (
            b"Synergy" + struct.pack("!HH", 1, 8),
            b"DSOP" + struct.pack("!I4si", 2, b"HART", 30000),
            b"CALV",
            b"CROP",
            b"CBYE",
        ))))
        deadlines = []
        writer = AsyncMock(spec=asyncio.StreamWriter)

        async def record_deadline(operation, timeout):
            deadlines.append(timeout)
            return await operation

        with patch("bridge.deskflow.asyncio.wait_for", record_deadline):
            await exchange(reader, writer, b"TV", 1920, 1080, AsyncMock())

        self.assertEqual(deadlines, [5, 20, 90, 90, 20])

    async def test_oversized_frame_rejected_before_reading_body(self):
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack("!I", 0xffffffff))
        with self.assertRaises(ValueError):
            await asyncio.wait_for(read_frame(reader), 0.1)

    async def test_screen_transitions_reset_pointer_and_gate_input(self):
        remote = AsyncMock()
        router = InputRouter(remote)
        await router.handle(b"DMMV", struct.pack("!hh", 400, 200))
        await router.handle(b"CINN", struct.pack("!hhIH", 400, 200, 0, 0))
        await router.handle(b"DMMV", struct.pack("!hh", 404, 198))
        await router.handle(b"COUT", b"")
        await router.handle(b"DMDN", b"\x01")
        await router.handle(b"CINN", struct.pack("!hhIH", 10, 10, 0, 0))
        await router.handle(b"DMDN", b"\x01")
        await router.handle(b"DKDN", struct.pack("!HHH", 0xef51, 0, 1))
        await router.handle(b"DKDN", struct.pack("!HHH", ord("a"), 0, 1))
        remote.move.assert_awaited_once_with(4, -2)
        remote.click.assert_awaited_once()
        remote.button.assert_awaited_once_with("left")
        remote.text.assert_awaited_once_with("a")

    async def test_standby_and_failed_probes_remove_screen(self):
        probes = iter([False, True, None, None, True, False])
        events = []

        async def probe():
            try:
                return next(probes)
            except StopIteration:
                raise asyncio.CancelledError from None

        async def connect():
            events.append("connect")
            try:
                await asyncio.Future()
            finally:
                events.append("disconnect")

        with self.assertRaises(asyncio.CancelledError):
            await supervise(probe, connect, interval=0)
        self.assertEqual(events, ["connect", "disconnect", "connect", "disconnect"])
