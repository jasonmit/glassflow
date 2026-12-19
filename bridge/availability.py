import asyncio
import logging
from time import monotonic

from .worker import cancel_and_wait

RETRY_REMINDER = 300
connection = logging.getLogger("glassflow.connection")


class RetryFilter(logging.Filter):
    """Log transitions immediately and remind once every five minutes."""

    def __init__(self):
        super().__init__()
        self.previous = None
        self.next_report = 0

    def filter(self, record):
        current = record.levelno, record.getMessage()
        now = monotonic()
        if current == self.previous and now < self.next_report:
            return False
        self.previous = current
        self.next_report = now + RETRY_REMINDER
        return True


async def supervise(probe, connect, interval=2, *, reset=None):
    """Keep a Deskflow session registered while the TV accepts input."""
    session = None
    misses = 0
    try:
        while True:
            ready = await probe()
            misses = misses + 1 if ready is None else 0
            if session is not None and (ready is False or misses >= 2):
                await cancel_and_wait(session)
                session = None
                if reset is not None:
                    await reset()
                connection.info("TV unavailable; Deskflow screen disconnected")
            elif session is None or session.done():
                if session is not None:
                    await session
                # Retain a finished session across one unknown probe: the TV
                # helper still owns input until standby or a second miss.
                if ready is True:
                    session = asyncio.create_task(connect())
            await asyncio.sleep(interval)
    finally:
        if session is not None:
            await cancel_and_wait(session)
