import asyncio
import logging
from contextlib import suppress


async def supervise(probe, connect, interval=2):
    """Keep a Deskflow session registered while the TV accepts input."""
    session = None
    misses = 0
    try:
        while True:
            ready = await probe()
            misses = misses + 1 if ready is None else 0
            if session is not None and session.done():
                await session
                session = None
            if session is not None and (ready is False or misses >= 2):
                session.cancel()
                with suppress(asyncio.CancelledError):
                    await session
                session = None
                logging.info("TV unavailable; Deskflow screen disconnected")
            elif session is None and ready is True:
                session = asyncio.create_task(connect())
            await asyncio.sleep(interval)
    finally:
        if session is not None:
            session.cancel()
            with suppress(asyncio.CancelledError):
                await session
