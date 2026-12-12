import argparse
import asyncio
import logging
import os
import struct

import aiohttp
from yarl import URL

from .availability import supervise
from .deskflow import DeskflowClient, DeskflowProtocolError
from .glasshouse import GlasshouseRemote
from .input import InputRouter


async def relay(client, router, remote):
    # Reserve one slot for the screen-leave event.
    queue = asyncio.Queue(maxsize=129)

    async def receive(command, body):
        if command == b"COUT":
            pending = []
            while not queue.empty():
                pending.append(queue.get_nowait())
            # Keep motion before a click or key so it lands in the right place.
            while pending and pending[-1][0] in (b"DMMV", b"DMRM"):
                pending.pop()
            for event in pending:
                queue.put_nowait(event)
            if pending and pending[-1][0] == b"COUT":
                return
        elif queue.qsize() >= queue.maxsize - 1:
            raise ConnectionError("TV input backlog exceeded")
        queue.put_nowait((command, body))

    async def forward():
        while True:
            await router.handle(*(await queue.get()))

    tasks = [
        asyncio.create_task(client.run(receive)),
        asyncio.create_task(forward()),
        asyncio.create_task(remote.wait_for_pointer_loss()),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await router.handle(b"COUT", b"")


def parse_args():
    parser = argparse.ArgumentParser(description="Use a Glasshouse TV as a Deskflow screen")
    parser.add_argument("--glasshouse", required=True, type=URL, help="TV dashboard base URL")
    parser.add_argument("--deskflow-host", default="127.0.0.1")
    parser.add_argument("--deskflow-port", type=int, default=24800)
    parser.add_argument("--screen", default="TV")
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--align-entry", action="store_true",
                        help="Align the TV pointer to the edge used to enter")
    parser.add_argument("--server-fingerprint", required=True, help="Deskflow SHA-256 certificate pin")
    parser.add_argument("--client-certificate", help="PEM containing client certificate and private key")
    args = parser.parse_args()
    try:
        args.server_fingerprint = bytes.fromhex(args.server_fingerprint.replace(":", ""))
        if len(args.server_fingerprint) != 32:
            raise ValueError
    except ValueError:
        parser.error("--server-fingerprint must contain 32 hexadecimal bytes")
    url = args.glasshouse
    if (url.scheme not in ("http", "https") or not url.host or url.user is not None
            or url.query_string or url.fragment or url.path not in ("", "/")):
        parser.error("--glasshouse must be an HTTP(S) origin without credentials or a path")
    if not 1 <= args.deskflow_port <= 65535:
        parser.error("--deskflow-port must be between 1 and 65535")
    if not all(2 <= size <= 10000 for size in (args.width, args.height)):
        parser.error("Screen dimensions must be between 2 and 10000")
    if not args.screen or len(args.screen.encode()) > 128 or any(
        character.isspace() for character in args.screen
    ):
        parser.error("--screen must contain 1 to 128 bytes without whitespace")
    return args


async def run(args):
    client = DeskflowClient(
        args.deskflow_host, args.deskflow_port, args.screen.encode(), args.width,
        args.height, args.server_fingerprint, args.client_certificate,
    )
    async with aiohttp.ClientSession() as session:
        remote = GlasshouseRemote(session, args.glasshouse, os.getenv("GLASSHOUSE_TOKEN"))
        geometry = (args.width, args.height) if args.align_entry else None
        router = InputRouter(remote, entry_geometry=geometry)

        async def connect():
            try:
                await remote.open()
                await relay(client, router, remote)
            except DeskflowProtocolError as error:
                logging.warning("%s", error)
            except (aiohttp.ClientError, OSError, EOFError, struct.error) as error:
                logging.warning("Bridge connection ended (%s)", type(error).__name__)
            except ValueError:
                logging.warning("Invalid bridge response")
            finally:
                await remote.close()

        await supervise(remote.ready, connect)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
