import asyncio
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bridge import availability
from bridge.__main__ import relay, serve
from bridge.availability import supervise
from bridge.deskflow import DeskflowProtocolError
from bridge.input import InputRouter
from bridge.ssh import CommandError
from tests.packets import entry


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    def test_retry_reporting_keeps_changes_recovery_and_periodic_reminders(self):
        logger = availability.connection
        limiter = availability.RetryFilter()
        logger.addFilter(limiter)
        self.addCleanup(logger.removeFilter, limiter)
        with (
            patch("bridge.availability.monotonic", return_value=0) as clock,
            self.assertLogs(logger, "INFO") as logs,
        ):
            for _ in range(100):
                logger.warning("Offline: %s", "timeout")
            logger.warning("Offline: %s", "no route")
            clock.return_value = 300
            logger.warning("Offline: %s", "no route")
            logger.info("Connected")
            logger.warning("Offline: %s", "no route")
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            [
                "Offline: timeout",
                "Offline: no route",
                "Offline: no route",
                "Connected",
                "Offline: no route",
            ],
        )

    async def test_skipped_reopen_keeps_helper_for_keyboard_recovery(self):
        client, ssh = AsyncMock(width=None, height=None), AsyncMock()
        connected = asyncio.Event()

        async def run(receive):
            connected.set()
            await asyncio.Future()

        attempts = 0

        async def request(op, value=None):
            nonlocal attempts
            if op == "ready":
                if connected.is_set():
                    raise ConnectionError("fixture stopped")
                return True
            attempts += 1
            if attempts == 1:
                raise CommandError("Keyboard release pending", "skipped")
            return [1280, 720]

        client.run.side_effect = run
        ssh.request.side_effect = request
        ssh.wait_closed.side_effect = asyncio.Event().wait
        async with asyncio.timeout(1):
            with self.assertRaisesRegex(ConnectionError, "fixture stopped"):
                await serve(client, ssh, False, interval=0.01)
        self.assertEqual(attempts, 2)
        client.run.assert_awaited_once()

    async def test_deskflow_failures_retry_on_same_ssh_until_transport_loss(self):
        client, ssh = AsyncMock(width=None, height=None), AsyncMock()
        attempts = []

        async def run(receive):
            attempts.append((client.width, client.height))
            if len(attempts) == 1:
                raise ConnectionRefusedError()
            if len(attempts) == 2:
                raise DeskflowProtocolError("Deskflow rejected screen (EBSY)")
            if len(attempts) == 3:
                await receive(b"CINN", b"")
                await asyncio.Future()
            await receive(b"CINN", entry())
            await receive(b"DMMV", struct.pack("!hh", 11, 10))
            await asyncio.Future()

        client.run.side_effect = run
        ssh.request.side_effect = lambda op, value=None: [1280, 720] if op == "open" else True
        ssh.wait_closed.side_effect = asyncio.Event().wait
        retired = []

        async def stream(op, value):
            if op == "retire":
                retired.append(len(attempts))
                return
            raise ConnectionError("SSH write failed")

        ssh.stream.side_effect = stream
        async with asyncio.timeout(1):
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaisesRegex(ConnectionError, "SSH write failed"):
                    await serve(client, ssh, False, interval=0.01)
        self.assertIn("EBSY", " ".join(logs.output))
        self.assertEqual(attempts, [(1280, 720)] * 4)
        self.assertEqual(retired, [1, 2, 3])
        ssh.close.assert_not_awaited()

    async def test_deskflow_registration_requires_active_tv_and_open_pointer(self):
        client, ssh = AsyncMock(width=None, height=None), AsyncMock()
        events = []
        running = asyncio.Event()
        stopped = asyncio.Event()

        async def run(receive):
            expected = (1920, 1080) if stopped.is_set() else (1280, 720)
            self.assertEqual((client.width, client.height), expected)
            events.append("register")
            running.set()
            try:
                await asyncio.Future()
            finally:
                events.append("unregister")
                stopped.set()

        async def request(op, value=None):
            events.append(op)
            if op == "open":
                self.assertEqual(value, {"size": None, "compensate": False})
                return [1920, 1080] if "reset" in events else [1280, 720]
            if op == "ready":
                if events.count("register") == 2:
                    raise ConnectionError("TV offline")
                return stopped.is_set() or not running.is_set()

        client.run.side_effect = run
        ssh.request.side_effect = request
        ssh.stream.side_effect = request
        ssh.wait_closed.side_effect = asyncio.Event().wait
        async with asyncio.timeout(1):
            with self.assertRaisesRegex(ConnectionError, "TV offline"):
                await serve(client, ssh, False, interval=0.01, compensate_motion=False)
        self.assertEqual(
            events,
            [
                "ready",
                "open",
                "register",
                "ready",
                "unregister",
                "reset",
                "ready",
                "open",
                "register",
                "ready",
                "unregister",
            ],
        )

    async def test_pointer_loss_closes_deskflow_and_requires_fresh_entry(self):
        active = asyncio.Event()
        closed = asyncio.Event()
        remote = AsyncMock()
        remote.move.side_effect = lambda dx, dy: active.set()
        router = InputRouter(remote)

        async def run(on_input):
            await on_input(b"CINN", entry())
            await on_input(b"DMMV", struct.pack("!hh", 11, 10))
            try:
                await asyncio.Future()
            finally:
                closed.set()

        async def pointer_loss():
            await active.wait()
            raise ConnectionError("pointer closed")

        async with asyncio.timeout(1):
            with self.assertRaisesRegex(ConnectionError, "pointer closed"):
                await relay(
                    SimpleNamespace(run=run), router, SimpleNamespace(wait_closed=pointer_loss)
                )
        self.assertTrue(closed.is_set())
        await router.handle(b"DMDN", b"\x01")
        remote.click.assert_not_awaited()

    async def test_shutdown_during_standby_cleanup_stops_probing(self):
        connected = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()
        probe = AsyncMock(side_effect=[True, False])

        async def connect():
            connected.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()

        async with asyncio.timeout(1):
            supervisor = asyncio.create_task(supervise(probe, connect, interval=0))
            await connected.wait()
            await cleaning.wait()
            supervisor.cancel()
            release.set()
            await asyncio.gather(supervisor, return_exceptions=True)
        self.assertEqual(probe.await_count, 2)
        self.assertTrue(supervisor.cancelled())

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
