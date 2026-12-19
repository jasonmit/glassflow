import asyncio
import io
import os
import select
import tempfile
import unittest
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bridge import ssh
from bridge.__main__ import relay
from bridge.input import InputRouter
from bridge.remote import TVRemote
from tests.packets import entry, keydown


class SSHTests(unittest.IsolatedAsyncioTestCase):
    async def test_ssh_network_error_is_available_to_the_retry_loop(self):
        launcher = self.closed.parent / "ssh"
        # Exercise an oversized proxy line followed by an unterminated SSH error.
        warning = "proxy: ".ljust(65536 + 4059, "!") + "\n"
        launcher.write_text(
            f"#!/bin/sh\nprintf '%s' '{warning}ssh: connect to host tv port 22: No route to host' >&2\nexit 255\n"
        )
        session = ssh.SSHSession("fixture")
        with (
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
            self.assertRaisesRegex(ConnectionError, "No route to host"),
        ):
            await session.start()
        self.assertEqual(stderr.getvalue(), warning)

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        # Run the remote command locally, with no SSH or TV access.
        launcher = root / "ssh"
        launcher.write_text("""#!/bin/sh
for arg do
    case "$arg" in
        BatchMode=yes) batch=yes ;;
        StrictHostKeyChecking=yes) strict=yes ;;
    esac
done
test "$batch:$strict" = yes:yes || exit 1
LC_ALL=C
if test "${#arg}" -gt 2048; then
    echo "TV SSH exec limit exceeded" >&2
    exit 255
fi
exec sh -c "$arg"
""")
        launcher.chmod(0o700)
        luna = root / "luna-send"
        luna.write_text("""#!/bin/sh
case "$3" in
    luna://example/read) printf '%s' "$4" ;;
    luna://example/stall) exec sleep 30 ;;
    *) exit 1 ;;
esac
""")
        luna.chmod(0o700)
        self.enterContext(patch.dict(os.environ, PATH=f"{root}:{os.environ['PATH']}"))
        (root / "main.js").write_bytes((ssh.TV_DIR / "main.js").read_bytes())
        # Exercise byte framing with a multibyte bundle larger than a pipe read.
        (root / "input.js").write_text(
            "//"
            + "界" * 30000
            + """
function createInput(luna, fatal) {
  let opened = false;
  let held;
  let clickId;
  let clicks = 0;
  return {
    button(name, done) {
      if (held) {
        return done(new Error('busy'));
      }
      held = done;
    },
    cancelButton() {
      if (held) {
        held(new Error('cancelled'));
      }
      held = null;
    },
    open(done) {
      opened = true;
      done(null);
    },
    cancelClick(id) {
      if (id === clickId) {
        clickId = null;
      }
    },
    pointer(value, done, id) {
      if (value === 'clicks') {
        return done(null, clicks);
      }
      if (value.click) {
        clicks++;
      }
      if (value === 'waiting') {
        return done(null, !!clickId);
      }
      if (value.click && value.defer) {
        clickId = id || -1;
        return;
      }
      if (value === 'status') {
        return done(null, !!held);
      }
      if (!opened) {
        return done(new Error('closed'));
      }
      if (value === 'lost') {
        return fatal();
      }
      done(null, value);
    },
    close() {
      require('node:fs').writeFileSync(process.env.CLOSED, 'yes');
    },
  };
}
""",
            encoding="utf-8",
        )
        (root / "controls.js").write_text(
            (ssh.TV_DIR / "controls.js").read_text()
            + """
const realControls = createControls;
createControls = (luna) => {
  let held;
  let count = 0;
  let focus;
  const writes = [];
  const media = [];
  let audioDelay = 0;
  const control = realControls((uri, payload, done) => {
    if (uri.endsWith('/registerRemoteKeyboard')) {
      focus = done;
      return;
    }
    if (uri.endsWith('/insertText') && payload.text === 'A') {
      return done(null, { returnValue: false });
    }
    if (uri.endsWith('/insertText') && payload.text === 'B') {
      return done(new Error('lost reply'));
    }
    if (uri.endsWith('/setVolume')) {
      media.push(['volume', payload.volume]);
    }
    if (uri.endsWith('/setMuted')) {
      media.push(['mute', payload.muted]);
    }
    writes.push(payload);
    done(null, { returnValue: true });
  });
  return (op, value, done, deadline) => {
    if (op === 'mediaLog') {
      return done(null, media);
    }
    if (op === 'block') {
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, value);
      return done(null);
    }
    if (op === 'text' && value === 'slow') {
      return setTimeout(() => {
        done(null, 'accepted');
      }, 200);
    }
    if (op === 'audioDelay') {
      audioDelay = value;
      return done(null);
    }
    if (op === 'audio') {
      done(null, { muted: false, volume: 40 });
      return Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, audioDelay);
    }
    if (op === 'playpause') {
      media.push([op]);
    }
    if (op === 'volume' || op === 'mute') {
      return control(op, value, done, deadline);
    }
    if ((op === 'text' && typeof value === 'object') || op === 'cancelText') {
      return control(op, value, done, deadline);
    }
    if (op === 'release') {
      focus(null, { currentWidget: { focus: true } });
      return done(null, writes);
    }
    if (op === 'read') {
      return luna('example/read', value, done);
    }
    if (op === 'stall') {
      return luna('example/stall', {}, done);
    }
    if (op === 'inherit') {
      const fd = require('node:fs').openSync(`${process.env.CLOSED}.pipe`, 'w');
      const { spawn } = require('node:child_process');
      if (value === 'stderr') {
        // Let the launcher exit before stdout closes.
        spawn('sleep', ['0.1'], { stdio: ['ignore', 'inherit', 'ignore'] });
        spawn('sleep', ['6'], { stdio: ['ignore', fd, 'inherit'] });
      } else {
        spawn('sleep', ['6'], { stdio: ['ignore', 'inherit', fd] });
      }
      require('node:fs').closeSync(fd);
      if (value === 'malformed') {
        process.stdout.write('invalid\\n');
        return Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 6000);
      }
      return done(null);
    }
    if (op === 'hold') {
      count++;
      held = done;
      return;
    }
    if (op === 'exit') {
      process.exit(1);
    }
    // Deliver the expired reply while the next request is still pending.
    if (op === 'flush' && held) {
      held(null, count);
      held = null;
    }
    done(null, value);
    if (held) {
      held(null, count);
    }
  };
};
"""
        )
        self.closed = root / "closed"
        self.enterContext(patch.dict(os.environ, CLOSED=str(self.closed)))
        self.enterContext(patch.object(ssh, "TV_DIR", root))
        self.session = ssh.SSHSession("test-host")
        self.addAsyncCleanup(self.session.close)
        await self.session.start()

    async def test_dispatched_edit_waits_for_ack_even_after_dispatch_deadline(self):
        result = await self.session.request("text", "slow", deadline=monotonic() + 0.1)
        self.assertEqual(result, "accepted")

    async def test_expired_scroll_does_not_end_the_connection(self):
        await self.session.request("open")
        with patch("bridge.ssh.monotonic", return_value=10) as clock:
            async with self.session._write_lock:
                task = asyncio.create_task(TVRemote(self.session).scroll(0, 1, deadline=10.5))
                await asyncio.sleep(0)
                clock.return_value = 10.6
            await task
        self.assertTrue(await self.session.request("ping"))

    async def test_click_expires_in_transit_before_helper_reads_it(self):
        await self.session.request("open")
        await self.session.stream("block", 200)
        with self.assertRaises(ssh.CommandError) as expired:
            await self.session.request("pointer", {"click": True}, deadline=monotonic() + 0.1)
        self.assertEqual(expired.exception.outcome, "expired")
        self.assertEqual(await self.session.request("pointer", "clicks"), 0)

    async def test_disconnect_prevents_writes_waiting_for_ssh_and_allows_reconnect(self):
        await self.session.request("open")
        waiting = asyncio.Event()

        class BusyLock(asyncio.Lock):
            async def acquire(self):
                if self.locked():
                    waiting.set()
                return await super().acquire()

        self.session._write_lock = BusyLock()

        async def run(receive):
            async with self.session._write_lock:
                await receive(b"CINN", entry())
                await receive(b"DMDN", b"\x01")
                await waiting.wait()

        async def standby(receive):
            await receive(b"CINN", entry())
            await receive(b"DMDN", b"\x01")
            await asyncio.Future()

        async with asyncio.timeout(1):
            await relay(SimpleNamespace(run=run), InputRouter(TVRemote(self.session)), self.session)
            self.assertEqual(await self.session.request("pointer", "clicks"), 0)
            waiting.clear()
            async with self.session._write_lock:
                session = asyncio.create_task(
                    relay(
                        SimpleNamespace(run=standby),
                        InputRouter(TVRemote(self.session)),
                        self.session,
                    )
                )
                await waiting.wait()
            # Standby cancels the relay after the waiting writer was woken.
            session.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await session
            self.assertEqual(await self.session.request("pointer", "clicks"), 0)
            fresh = InputRouter(TVRemote(self.session))
            self.addAsyncCleanup(fresh.close)
            await fresh.handle(b"CINN", entry())
            await fresh.handle(b"DMDN", b"\x01")
            await fresh.controls.wait()
            self.assertEqual(await self.session.request("pointer", "clicks"), 1)

    async def test_transport_reports_expired_edit_instead_of_success(self):
        with self.assertRaises(ssh.CommandError) as expired:
            await self.session.request("text", {"text": "a", "replace": 0}, deadline=monotonic())
        self.assertEqual(expired.exception.outcome, "expired")

    async def test_refused_edit_preserves_queued_click_but_lost_ack_does_not(self):
        await self.session.request("open")
        for text, clicks in (("A", 1), ("B", 0)):
            with self.subTest(text=text):
                router = InputRouter(TVRemote(self.session))
                self.addAsyncCleanup(router.close)
                await router.handle(b"CINN", entry())
                before = await self.session.request("pointer", "clicks")
                await router.handle(b"DKDN", keydown(ord(text)))
                await router.handle(b"DMDN", b"\x01")
                with self.assertLogs(level="WARNING"):
                    await self.session.request("release")
                    await router.controls.wait()
                self.assertEqual(await self.session.request("pointer", "clicks"), before + clicks)

    async def test_skipped_edit_preserves_fresh_click_at_each_dispatch_boundary(self):
        await self.session.request("open")
        for stage in ("lock", "transit", "discovery"):
            with self.subTest(stage=stage), self.assertNoLogs(level="WARNING"):
                router = InputRouter(TVRemote(self.session))
                self.addAsyncCleanup(router.close)
                await router.handle(b"CINN", entry())
                before = await self.session.request("pointer", "clicks")
                if stage == "transit":
                    await self.session.stream("block", 150)
                async with self.session._write_lock:
                    await router.handle(b"DKDN", keydown(ord("a")), monotonic() + 0.08)
                    await router.handle(b"DMDN", b"\x01")
                    if stage == "lock":
                        await asyncio.sleep(0.1)
                if stage == "discovery":
                    await asyncio.sleep(0.1)
                    self.assertEqual(await self.session.request("release"), [])
                await router.controls.wait()
                self.assertEqual(await self.session.request("pointer", "clicks"), before + 1)

    async def test_navigation_after_expiry_survives_ssh_write_contention(self):
        remote = TVRemote(self.session)
        remote.button = AsyncMock()
        router = InputRouter(remote)
        self.addAsyncCleanup(router.close)
        await router.handle(b"CINN", entry())
        with (
            patch("bridge.input.monotonic", return_value=10) as clock,
            patch("bridge.ssh.monotonic", clock),
            self.assertLogs(level="WARNING"),
        ):
            async with self.session._write_lock:
                await router.handle(b"DMDN", b"\x01")
                clock.return_value = 10.49
                await router.handle(b"DKDN", keydown(0xEF52))
                clock.return_value = 10.51
                await router.handle(b"DKDN", keydown(0xEF51, button=2))
                clock.return_value = 10.55
            await router.controls.wait()
        remote.button.assert_awaited_once_with("left", deadline=11.01)

    async def test_expired_click_never_reaches_helper_or_enables_later_edits(self):
        await self.session.request("open")
        remote = TVRemote(self.session)
        router = InputRouter(remote)
        self.addAsyncCleanup(router.close)
        await router.handle(b"CINN", entry())
        with (
            patch("bridge.input.monotonic", return_value=10) as clock,
            patch("bridge.ssh.monotonic", clock),
            self.assertLogs(level="WARNING"),
        ):
            async with self.session._write_lock:
                await router.handle(b"DMDN", b"\x01")
                clock.return_value = 10.8
            await router.controls.wait()
            self.assertEqual(await self.session.request("pointer", "clicks"), 0)
            await router.handle(b"DKDN", keydown(ord("a")))
            async with asyncio.timeout(1):
                await router.controls.wait()
        self.assertFalse(router.focus_known)

    async def test_media_expire_in_transit(self):
        remote = TVRemote(self.session)
        await self.session.stream("audioDelay", 200)
        deadline = monotonic() + 0.1
        await asyncio.gather(
            remote.adjust_volume((1, (deadline,))), remote.playback("playpause", deadline)
        )
        await remote.toggle_mute(monotonic() + 0.1)
        self.assertEqual(await self.session.request("mediaLog"), [])

    async def test_only_fresh_volume_steps_apply_after_transit(self):
        remote = TVRemote(self.session)
        await self.session.stream("audioDelay", 200)
        now = monotonic()
        await remote.adjust_volume((1, (now + 0.1, now + 0.5)))
        self.assertEqual(await self.session.request("mediaLog"), [["volume", 41]])

    async def test_media_deadlines_include_time_waiting_to_write(self):
        remote = TVRemote(self.session)
        now = monotonic()
        with (
            patch("bridge.remote.monotonic", return_value=now - 0.5) as clock,
            patch("bridge.ssh.monotonic", clock),
        ):
            async with self.session._write_lock:
                volume = asyncio.create_task(remote.adjust_volume((1, (now, now + 0.25))))
                playback = asyncio.create_task(remote.playback("playpause", now))
                await asyncio.sleep(0)
                clock.return_value = now
            await asyncio.gather(volume, playback)
            self.assertEqual(await self.session.request("mediaLog"), [["volume", 41]])
            async with self.session._write_lock:
                playback = asyncio.create_task(remote.playback("playpause", now + 0.5))
                await asyncio.sleep(0)
                clock.return_value = now + 0.25
            await playback
            self.assertEqual((await self.session.request("mediaLog"))[-1], ["playpause"])

    async def test_eof_fails_all_pending(self):
        results = await asyncio.gather(
            self.session.request("hold"),
            self.session.request("exit"),
            return_exceptions=True,
        )
        for result in results:
            self.assertIsInstance(result, ConnectionError)
        await asyncio.wait_for(self.session.wait_closed(), 1)

    async def test_reverse_order_replies(self):
        text = "'$(false)\n日本語"
        results = await asyncio.gather(
            self.session.request("hold"), self.session.request("text", text)
        )
        self.assertEqual(results, [1, text])

    async def test_timeout_never_replays_or_misroutes_late_reply(self):
        with patch.object(ssh, "REQUEST_TIMEOUT", 0.1):
            with self.assertRaises(TimeoutError):
                await self.session.request("hold")
        self.assertEqual(await self.session.request("flush", "next"), "next")
        self.assertEqual(
            await asyncio.gather(self.session.request("hold"), self.session.request("text", "end")),
            [2, "end"],
        )

    async def test_refusal_then_open_and_pointer_loss(self):
        with self.assertRaisesRegex(ssh.CommandError, "closed") as refused:
            await self.session.request("pointer", "click")
        self.assertEqual(refused.exception.outcome, "refused")
        await self.session.request("open")
        await self.session.stream("pointer", "move")
        self.assertEqual(await self.session.request("pointer", "click"), "click")
        await self.session.stream("pointer", "lost")
        await asyncio.wait_for(self.session.wait_closed(), 1)

    async def test_cancelled_click_is_removed_from_helper_queue(self):
        task = asyncio.create_task(self.session.request("pointer", {"click": True, "defer": True}))
        await asyncio.sleep(0)
        self.assertTrue(await self.session.request("pointer", "waiting"))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(await self.session.request("pointer", "waiting"))

    async def test_cancelled_button_releases_before_next_request(self):
        ident = self.session._next_id
        first = asyncio.create_task(self.session.request("button", "shifttab"))
        await asyncio.sleep(0)
        await self.session.request("ping")
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertFalse(await self.session.request("pointer", "status"))
        second = asyncio.create_task(self.session.request("button", "left"))
        await asyncio.sleep(0)
        await self.session.stream("cancelButton", ident)
        self.assertTrue(await self.session.request("pointer", "status"))
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second

    async def test_abandoned_edit_cannot_write_after_focus_reply(self):
        await self.session.request("open")
        for boundary in ("timeout", "cancel", "click"):
            with self.subTest(boundary=boundary):
                with patch.object(ssh, "REQUEST_TIMEOUT", 0.1):
                    task = asyncio.create_task(
                        self.session.request("text", {"text": "", "replace": 1})
                    )
                    await asyncio.sleep(0)
                    if boundary == "timeout":
                        with self.assertRaises(TimeoutError):
                            await task
                    elif boundary == "cancel":
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        await self.session.request("pointer", {"click": True})
                    writes = await self.session.request("release")
                    if boundary == "click":
                        await asyncio.gather(task, return_exceptions=True)
                    self.assertEqual(writes, [])

    async def test_close_runs_input_cleanup(self):
        await self.session.close()
        self.assertTrue(self.closed.exists())

    async def check_inherited_pipe(self, reply, *, cancel_close=False):
        # Independent EOF proves the descendant exited, even if close detached stdout.
        pipe = self.closed.with_suffix(".pipe")
        os.mkfifo(pipe)
        fd = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        if reply == "malformed":
            with self.assertRaises(ConnectionError):
                await self.session.request("inherit", reply)
        else:
            await self.session.request("inherit", reply)
        with self.assertRaises(BlockingIOError):
            os.read(fd, 1)
        closing = asyncio.create_task(self.session.close())
        if cancel_close:
            await asyncio.sleep(0)  # Let close start waiting for EOF.
            closing.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(closing, 3)
        else:
            await asyncio.wait_for(closing, 3)
        self.assertTrue(self.session._reader.done())
        self.assertIsNotNone(self.session._process.returncode)
        readable, _, _ = await asyncio.to_thread(select.select, [fd], [], [], 1)
        self.assertTrue(readable)
        self.assertEqual(os.read(fd, 1), b"")

    async def test_close_when_descendant_keeps_stdout_open(self):
        await self.check_inherited_pipe("valid")

    async def test_close_when_descendant_keeps_stderr_open(self):
        await self.check_inherited_pipe("stderr")

    async def test_cancelled_close_reaps_child_and_reader_before_propagating(self):
        await self.check_inherited_pipe("valid", cancel_close=True)

    async def test_bad_reply_with_inherited_stdout_reaps_stuck_launcher(self):
        await self.check_inherited_pipe("malformed")

    async def test_luna_timeout_does_not_block_other_commands(self):
        stalled = asyncio.create_task(self.session.request("stall"))
        await asyncio.sleep(0)
        payload = {"text": "'$(false)\n日本語"}
        self.assertEqual(await self.session.request("read", payload), payload)
        self.assertFalse(stalled.done())
        with self.assertRaises(ssh.CommandError) as stalled_command:
            await stalled
        self.assertEqual(stalled_command.exception.outcome, "uncertain")
