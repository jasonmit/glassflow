import asyncio
import logging
import struct
from collections import deque
from dataclasses import dataclass
from itertools import groupby

from .availability import RetryFilter, connection, supervise
from .deskflow import DeskflowClient, DeskflowProtocolError
from .input import InputRouter, control_deadline
from .remote import TVRemote
from .setup import parse_args
from .ssh import INPUT_OWNER, CommandError, SSHConnectError, SSHSession

RELAY_LIMIT = 128
WHEEL_BATCH = 64


@dataclass(slots=True)
class _Event:
    command: bytes
    body: bytes
    deadline: float
    moved: bool = False
    extra_ticks: list[tuple[bytes, float]] | None = None


def _coalesce(pending, command, body, deadline):
    """Compact motion without losing movement or refreshing wheel deadlines."""
    if not pending or pending[-1].command != command:
        return False
    last = pending[-1]
    if command == b"DMMV":
        # Returning to the starting point still cancels a deferred click.
        if last.body != body:
            last.body = body
            last.moved = True
        return True
    if command == b"DMWM":
        if last.extra_ticks is None:
            last.extra_ticks = []
        if len(last.extra_ticks) >= WHEEL_BATCH - 1:
            return False
        last.extra_ticks.append((body, deadline))
        return True
    if command != b"DMRM":
        return False

    x, y = struct.unpack("!hh", last.body)
    dx, dy = struct.unpack("!hh", body)
    # Relative motion can clip at an edge before reversing.
    if x * dx < 0 or y * dy < 0:
        return False
    # Start another packet if the sum exceeds Deskflow's signed shorts.
    if not (-32768 <= x + dx <= 32767 and -32768 <= y + dy <= 32767):
        return False
    last.body = struct.pack("!hh", x + dx, y + dy)
    return True


def _axis_path(steps, extent):
    """Keep the turning points and endpoint, as in the helper's extendPath."""
    first = second = end = 0
    for step in steps:
        end += step
        low, high = min(first, second), max(first, second)
        # A sweep makes all earlier motion irrelevant, even for an unknown start.
        if end - low >= extent:
            first, second, end = 0, extent, extent
        elif high - end >= extent:
            first, second, end = 0, -extent, -extent
        elif end > high:
            first, second = low, end
        elif end < low:
            first, second = high, end
    return first, second - first, end - second


def _compact_motion(pending, size):
    """Reduce each relative run independently; never move across an action."""
    for relative, events in groupby(pending, lambda event: event.command == b"DMRM"):
        if not relative:
            yield from events
            continue
        run = list(events)
        if len(run) <= 3:
            yield from run
            continue
        xs, ys = zip(*(struct.unpack("!hh", event.body) for event in run))
        for dx, dy in zip(_axis_path(xs, size[0]), _axis_path(ys, size[1])):
            if dx or dy:
                yield _Event(b"DMRM", struct.pack("!hh", dx, dy), run[0].deadline)


async def relay(client, router, ssh):
    pending = deque()
    available = asyncio.Event()

    async def receive(command, body):
        nonlocal pending
        deadline = control_deadline()
        if command == b"DMWM" and len(body) != 4:
            raise DeskflowProtocolError("Invalid Deskflow wheel packet")
        if command == b"COUT":
            # Keep motion before a click or key so it lands in the right place.
            while pending and pending[-1].command in (b"DMMV", b"DMRM"):
                pending.pop()
            if pending and pending[-1].command == b"COUT":
                return
        elif _coalesce(pending, command, body, deadline):
            return
        if len(pending) >= RELAY_LIMIT:
            # Waiting here would give buffered clicks a fresh deadline after a stall.
            pending = deque(_compact_motion(pending, router.screen_size))
            if len(pending) >= RELAY_LIMIT:
                raise ConnectionError("TV input backlog exceeded")
        pending.append(_Event(command, body, deadline))
        available.set()

    async def forward():
        INPUT_OWNER.set(asyncio.current_task())
        while True:
            await available.wait()
            while pending:
                try:
                    event = pending.popleft()
                    await router.handle(event.command, event.body, event.deadline, event.moved)
                    for body, deadline in event.extra_ticks or ():
                        await router.handle(b"DMWM", body, deadline)
                except struct.error:
                    logging.warning("Invalid Deskflow input packet")
                    return
            available.clear()

    async def deskflow():
        # Only this task's network failures are safe to retry on the same SSH session.
        try:
            await client.run(receive)
        except DeskflowProtocolError as error:
            connection.warning("%s", error)
        except (OSError, EOFError, struct.error, ValueError) as error:
            connection.warning("Deskflow connection ended (%s)", type(error).__name__)

    async def monitor():
        await ssh.wait_closed()
        raise ConnectionError("SSH helper disconnected")

    stopping = False

    async def run(part):
        nonlocal stopping
        try:
            await part()
        finally:
            # End the session in the task that observed the disconnect. Waiting
            # for FIRST_COMPLETED would let already runnable writes go first.
            if not stopping:
                stopping = True
                for task in tasks:
                    if task is not asyncio.current_task():
                        task.cancel()
                await router.close()

    tasks = [asyncio.create_task(run(part)) for part in (deskflow, forward, monitor)]
    await asyncio.gather(*tasks, return_exceptions=True)
    for task in tasks:
        if not task.cancelled():
            task.result()


async def serve(client, ssh, align_entry, interval=2, *, compensate_motion=True, **router_options):
    override = [client.width, client.height] if client.width is not None else None

    async def probe():
        return await ssh.request("ready")

    async def connect():
        try:
            size = await ssh.request("open", {"size": override, "compensate": compensate_motion})
        except CommandError as error:
            if error.outcome != "skipped":
                raise
            connection.warning("TV input not ready: %s", error)
            return
        client.width, client.height = size
        router = InputRouter(TVRemote(ssh), align_entry, screen_size=size, **router_options)
        await relay(client, router, ssh)
        await ssh.stream("retire", None)

    async def reset():
        # Ordered before the next readiness probe; a stream failure ends the helper.
        await ssh.stream("reset", None)

    await supervise(probe, connect, interval, reset=reset)


async def run(args):
    while True:
        ssh = SSHSession(args.ssh)
        try:
            await ssh.start()
            client = DeskflowClient(
                args.deskflow_host,
                args.deskflow_port,
                args.screen.encode(),
                args.width,
                args.height,
                args.server_fingerprint,
                args.client_certificate,
            )
            await serve(
                client,
                ssh,
                args.align_entry,
                compensate_motion=args.compensate_motion,
                bindings=args.bindings,
                scroll_speed=args.scroll_speed,
                invert_scroll=args.invert_scroll,
            )
        except (OSError, EOFError, struct.error, ValueError) as error:
            reason = (
                error
                if isinstance(error, (SSHConnectError, CommandError))
                else type(error).__name__
            )
            connection.warning("Bridge connection ended (%s)", reason)
        finally:
            await ssh.close()
        await asyncio.sleep(2)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        args = parse_args()
        if args is not None:
            connection.addFilter(RetryFilter())
            asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
