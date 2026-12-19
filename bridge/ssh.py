import asyncio
import json
import os
import shlex
import signal
import sys
from contextvars import ContextVar
from pathlib import Path
from time import monotonic

TV_DIR = Path(__file__).with_name("tv")
REQUEST_TIMEOUT = 5
# Workers inherit their forwarding task; probes on the same SSH session do not.
INPUT_OWNER = ContextVar("input_owner", default=None)

# Keep the SSH exec request small. Read only the trusted bundle, leaving
# even a coalesced first JSON command untouched for the helper's readline.
BOOTSTRAP = """
const fs = require("node:fs");
function readExact(size) {
  const buf = Buffer.alloc(size);
  let offset = 0;
  while (offset < size) {
    const n = fs.readSync(0, buf, offset, size - offset, null);
    if (!n) {
      throw new Error("Truncated helper");
    }
    offset += n;
  }
  return buf;
}
const size = readExact(4).readUInt32BE(0);
Function("require", readExact(size).toString("utf8"))(require);
"""


class SSHConnectError(ConnectionError):
    """OpenSSH could not reach the configured TV."""


class CommandError(OSError):
    """A command failed on an otherwise usable connection."""

    def __init__(self, message, outcome):
        super().__init__(message)
        self.outcome = outcome


class SSHSession:
    """One SSH child per session. Never resend commands after uncertain delivery."""

    def __init__(self, host):
        self.host = host
        self._process = None
        self._reader = None
        self._next_id = 1
        self._pending = {}
        self._closing = False
        self._closed = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._helper_offset = None
        self._connect_error = None

    async def start(self):
        if self._process or self._closing:
            raise RuntimeError("SSH session already used")
        source = b"\n;\n".join(
            (TV_DIR / name).read_bytes() for name in ("input.js", "controls.js", "main.js")
        )
        try:
            async with asyncio.timeout(10):
                self._process = await asyncio.create_subprocess_exec(
                    "ssh",
                    "-T",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "ConnectTimeout=5",
                    "-o",
                    "ServerAliveInterval=5",
                    "-o",
                    "ServerAliveCountMax=2",
                    "--",
                    self.host,
                    "exec node -e " + shlex.quote(BOOTSTRAP),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
                self._reader = asyncio.create_task(self._read_replies())
                self._diagnostics = asyncio.create_task(self._read_diagnostics())
                self._process.stdin.write(len(source).to_bytes(4, "big") + source)
                await self._process.stdin.drain()
                await self.request("ping")
        except BaseException as error:
            await self.close()
            if isinstance(error, OSError) and self._connect_error:
                raise SSHConnectError(self._connect_error) from error
            raise

    async def _read_diagnostics(self):
        # Fold connection failures into the retry log. Keep host-key warnings
        # and all other SSH diagnostics visible, including during setup.
        stderr = self._process.stderr
        while not stderr.at_eof():
            try:
                raw = await stderr.readuntil()
            except asyncio.IncompleteReadError as eof:
                raw = eof.partial
            except asyncio.LimitOverrunError as long_line:
                # Keep draining verbose proxies without buffering unbounded lines.
                raw = await stderr.readexactly(long_line.consumed)
            line = raw.decode(errors="replace")
            if line.startswith("ssh: connect to host ") and self._helper_offset is None:
                self._connect_error = line.strip()
            else:
                sys.stderr.write(line)

    async def _read_replies(self):
        try:
            async for line in self._process.stdout:
                reply = json.loads(line)
                outcome = reply["outcome"]
                if outcome not in ("applied", "expired", "skipped", "refused", "uncertain"):
                    break
                future = self._pending.get(reply["id"])
                if future is None or future.done():  # Late or cancelled.
                    continue
                if outcome == "applied":
                    if "uptime" in reply:
                        # Sampled just before the reply. Return transit makes
                        # deadlines slightly early, never later by a round trip.
                        self._helper_offset = reply["uptime"] - monotonic()
                    future.set_result(reply.get("value"))
                else:
                    future.set_exception(CommandError(str(reply.get("value")), outcome))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        finally:
            self._closing = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("SSH helper disconnected"))
            self._closed.set()
            self._process.stdin.close()
            try:
                # A proxy may keep either pipe open after ssh itself exits.
                async with asyncio.timeout(1):
                    await self._process.wait()
                    await asyncio.shield(self._diagnostics)
            except TimeoutError:
                self._kill()
                await asyncio.wait_for(self._process.wait(), 1)
            else:
                if not self._process.stdout.at_eof():
                    # A malformed reply stopped us reading before EOF.
                    self._kill()

    async def _send(self, ident, op, value, deadline=None):
        async with self._write_lock:
            if self._closing or not self._process:
                raise ConnectionError("SSH session unavailable")
            # Standby can cancel the owner after the lock wakes a worker but
            # before teardown runs. Cleanup streams must still reach the TV.
            owner = INPUT_OWNER.get()
            if ident and owner is not None and (owner.cancelling() or owner.done()):
                raise asyncio.CancelledError
            message = {"id": ident, "op": op, "value": value}
            if deadline is not None:
                if deadline <= monotonic():
                    if ident == 0:
                        return  # Expired streams have no reply or pending future.
                    raise CommandError("Input expired before dispatch", "expired")
                message["deadline"] = deadline + self._helper_offset
            data = json.dumps(message, allow_nan=False)
            self._process.stdin.write(data.encode() + b"\n")
            await self._process.stdin.drain()

    async def request(self, op, value=None, *, deadline=None):
        """Expire queued writes without cutting short acknowledgements."""
        ident = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[ident] = future
        try:
            # A deadline limits dispatch, not acknowledgement: a Luna write
            # already in progress must settle before the next edit starts.
            async with asyncio.timeout(REQUEST_TIMEOUT):
                await self._send(ident, op, value, deadline)
                return await future
        except (asyncio.CancelledError, TimeoutError):
            cancel = {"text": "cancelText", "button": "cancelButton", "pointer": "cancelClick"}.get(
                op
            )
            if cancel:
                # Cancel pending TV work before forwarding input for a new target.
                try:
                    await self.stream(cancel, ident)
                except OSError:
                    self._kill()
            raise
        finally:
            del self._pending[ident]
            if future.done() and not future.cancelled():
                future.exception()  # EOF can race a failed drain.

    async def stream(self, op, value, *, deadline=None):
        async with asyncio.timeout(1):
            await self._send(0, op, value, deadline)

    async def wait_closed(self):
        await self._closed.wait()

    def _kill(self):
        try:
            # A proxy can outlive ssh and keep its stdout pipe open.
            if os.name == "posix":
                os.killpg(self._process.pid, signal.SIGKILL)
            else:
                self._process.kill()
        except ProcessLookupError:
            pass
        # StreamReader has no public close. Release even a paused pipe or one
        # inherited outside the process group, so both readline and wait end.
        self._process.stdout._transport.close()
        self._process.stderr._transport.close()

    async def close(self):
        self._closing = True
        if not self._process:
            self._closed.set()
            return
        self._process.stdin.close()
        cleanup = asyncio.create_task(self._finish_close())
        cancelled = None
        # Repeated cancellation must not interrupt the timeout or reader join.
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                cancelled = exc
        cleanup.result()
        if cancelled is not None:
            raise cancelled

    async def _finish_close(self):
        try:
            await asyncio.wait_for(self.wait_closed(), 1)
        except TimeoutError:
            self._kill()
        await self._reader
        await self._diagnostics
