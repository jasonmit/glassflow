import asyncio
import hashlib
import ssl
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bridge.__main__ import relay
from bridge.deskflow import DeskflowClient, DeskflowProtocolError, exchange, read_frame
from bridge.input import InputRouter
from tests.packets import entry, keydown, repeat
from tests.test_setup import make_client_pem


def frame(payload):
    return struct.pack("!I", len(payload)) + payload


class DeskflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeats_require_a_button_held_since_entry(self):
        reader = asyncio.StreamReader()
        remote = AsyncMock()
        router = InputRouter(remote)
        self.addAsyncCleanup(router.close)
        down = keydown(0xEF08, button=7)
        held = b"DKRP" + repeat(0xEF08, button=7)
        packets = [
            b"Synergy" + struct.pack("!HH", 1, 8),
            b"CINN" + entry(),
            b"DKDN" + down,
            b"COUT",
            b"CINN" + entry(),
            held,
            b"DKDL" + down,
            b"DKRP" + repeat(0xEF08, button=8),
            held,
            b"DKUP" + down,
            held,
            b"CBYE",
        ]
        reader.feed_data(b"".join(map(frame, packets)))
        await exchange(
            reader, AsyncMock(spec=asyncio.StreamWriter), b"TV", 1920, 1080, router.handle
        )
        await router.controls.wait()
        self.assertEqual(remote.backspace.await_count, 2)

    async def test_buffered_direction_reversals_do_not_starve_forwarding(self):
        reader = asyncio.StreamReader()
        writer = AsyncMock(spec=asyncio.StreamWriter)
        remote = AsyncMock()
        moves = [1, -1] * 100
        delivered = []

        async def run(receive):
            await exchange(reader, writer, b"TV", 1920, 1080, receive)

        def move(dx, dy):
            delivered.append(dx)
            if len(delivered) == len(moves):
                reader.feed_data(frame(b"CBYE"))

        remote.move.side_effect = move
        reader.feed_data(
            frame(b"Synergy" + struct.pack("!HH", 1, 8))
            + frame(b"CINN" + entry())
            + b"".join(frame(b"DMRM" + struct.pack("!hh", dx, 0)) for dx in moves)
        )
        async with asyncio.timeout(1):
            await relay(
                SimpleNamespace(run=run),
                InputRouter(remote),
                SimpleNamespace(wait_closed=asyncio.Event().wait),
            )
        self.assertEqual(delivered, moves)

    async def test_forward_failure_ends_exchange_even_when_heartbeat_arrives(self):
        reader = asyncio.StreamReader()
        writer = AsyncMock(spec=asyncio.StreamWriter)
        started, fail = asyncio.Event(), asyncio.Event()
        remote = AsyncMock()

        async def align(x, y):
            started.set()
            await fail.wait()
            raise ConnectionError("alignment failed")

        async def run(receive):
            await exchange(reader, writer, b"TV", 1920, 1080, receive)

        remote.align.side_effect = align
        reader.feed_data(frame(b"Synergy" + struct.pack("!HH", 1, 8)) + frame(b"CINN" + entry()))
        task = asyncio.create_task(
            relay(
                SimpleNamespace(run=run),
                InputRouter(remote, True),
                SimpleNamespace(wait_closed=asyncio.Event().wait),
            )
        )
        try:
            async with asyncio.timeout(1):
                await started.wait()
                reader.feed_data(frame(b"CALV"))
                fail.set()
                with self.assertRaisesRegex(ConnectionError, "alignment failed"):
                    await asyncio.shield(task)
        finally:
            reader.feed_eof()
            await asyncio.gather(task, return_exceptions=True)

    async def test_tls_pin_checked_before_registration(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pem = root / "server.pem"
        make_client_pem(pem)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pem)
        cert = (
            "-----BEGIN CERTIFICATE-----" + pem.read_text().split("-----BEGIN CERTIFICATE-----")[1]
        )
        pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert)).digest()
        received = asyncio.Queue()
        hello = b"Synergy" + struct.pack("!HH", 1, 8)

        async def server(reader, writer):
            writer.write(frame(hello) + frame(b"CBYE"))
            try:
                received.put_nowait(await reader.read())
            finally:
                writer.close()

        listener = await asyncio.start_server(server, "127.0.0.1", 0, ssl=context)
        async with listener, asyncio.timeout(3):
            host, port = listener.sockets[0].getsockname()
            client = DeskflowClient(host, port, b"TV", 1920, 1080, pin)
            await client.run(AsyncMock())
            self.assertEqual(await received.get(), frame(hello + struct.pack("!I", 2) + b"TV"))
            client.fingerprint = bytes(32)
            with self.assertRaisesRegex(DeskflowProtocolError, "fingerprint mismatch"):
                await client.run(AsyncMock())
            self.assertEqual(await received.get(), b"")

    async def test_registration_and_keepalive(self):
        reader = asyncio.StreamReader()
        hello = frame(b"Synergy" + struct.pack("!HH", 1, 8))
        reader.feed_data(hello[:3])
        asyncio.get_running_loop().call_soon(
            reader.feed_data,
            hello[3:] + frame(b"QINF") + frame(b"CIAK") + frame(b"CALV") + frame(b"CBYE"),
        )
        writer = AsyncMock()
        output = []
        writer.write = output.append
        with self.assertLogs(level="INFO") as logs:
            await exchange(reader, writer, b"TV", 1920, 1080, AsyncMock())
        self.assertIn("1920 x 1080", logs.output[0])
        self.assertEqual(
            output,
            [
                frame(b"Synergy" + struct.pack("!HHI", 1, 8, 2) + b"TV"),
                frame(b"DINF" + struct.pack("!7h", 0, 0, 1920, 1080, 0, 960, 540)),
                frame(b"CALV"),
            ],
        )

    async def test_server_heartbeat_changes_read_deadline_until_reset(self):
        hello = frame(b"Synergy" + struct.pack("!HH", 1, 8))
        heartbeat = frame(b"DSOP" + struct.pack("!I4si", 2, b"HART", 30000))
        loop = asyncio.get_running_loop()

        async def session(reset, delay):
            reader = asyncio.StreamReader()
            reader.feed_data(hello + heartbeat + frame(b"CALV") + reset + frame(b"COUT"))
            writer = AsyncMock(spec=asyncio.StreamWriter)

            async def on_input(command, body):
                # Jump to the next packet without waiting tens of seconds.
                loop.call_later(delay, reader.feed_data, frame(b"CBYE"))
                loop.call_soon(setattr, clock, "return_value", clock.return_value + delay)

            with (
                patch.object(loop, "time", return_value=loop.time()) as clock,
                patch.object(loop, "slow_callback_duration", 100),
            ):
                await exchange(reader, writer, b"TV", 1920, 1080, on_input)

        for reset, deadline in ((b"", 90), (frame(b"CROP"), 20)):
            with self.subTest(deadline=deadline):
                await session(reset, deadline - 1)
                with self.assertRaises(TimeoutError):
                    await session(reset, deadline + 1)

    async def test_oversized_frame_rejected_before_reading_body(self):
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack("!I", 0xFFFFFFFF))
        with self.assertRaises(ValueError):
            await asyncio.wait_for(read_frame(reader), 0.1)
