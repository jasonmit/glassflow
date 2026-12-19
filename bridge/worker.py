import asyncio
from collections import deque


async def cancel_and_wait(*tasks):
    """Cancel all senders before yielding to any one sender's cleanup."""
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for task in tasks:
        if not task.cancelled():
            task.result()  # Surface unexpected child failures.


class SerialWorker:
    """Drain one queue in order, starting a task only when work arrives."""

    def __init__(self, send, on_error, limit):
        self._pending = deque()
        self._limit = limit
        self._task = None
        self._send = send
        self._on_error = on_error

    def submit(self, item, *, merge=None, reject_if_full=False, overflow_marker=None):
        queue = self._pending
        if merge and queue:
            combined = merge(queue[-1], item)
            if combined is not None:
                queue[-1] = combined
                return True
        if len(queue) >= self._limit:
            if reject_if_full:
                # Reserve one FIFO boundary even when all work slots are occupied.
                if overflow_marker is not None and len(queue) == self._limit:
                    queue.append(overflow_marker)
                return False
            queue.popleft()
        queue.append(item)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._drain())
        return True

    async def _drain(self):
        while self._pending:
            try:
                await self._send(self._pending.popleft())
            except (OSError, ValueError) as error:
                self._on_error(error)

    def clear(self):
        self._pending.clear()

    def replace_from(self, matches, replacement):
        """Replace the first matching item and its dependents at the same FIFO position."""
        for index, item in enumerate(self._pending):
            if matches(item):
                while len(self._pending) > index:
                    self._pending.pop()
                self._pending.append(replacement)
                return

    async def wait(self, timeout=None):
        """Return False on timeout without cancelling the active request."""
        task = self._task
        if task is None:
            return True
        if not task.done():
            _, pending = await asyncio.wait({task}, timeout=timeout)
            if pending:
                return False
        task.result()
        return True


async def close_workers(*workers):
    tasks = []
    for worker in workers:
        worker.clear()
        if worker._task is not None:
            tasks.append(worker._task)
            worker._task = None
    await cancel_and_wait(*tasks)
