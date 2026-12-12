import asyncio
import hashlib
import hmac
import ssl
import struct


DEFAULT_READ_TIMEOUT = 20


class DeskflowProtocolError(ValueError):
    """A Deskflow protocol failure safe to show in the service log."""


async def read_frame(reader):
    size, = struct.unpack("!I", await reader.readexactly(4))
    if not 4 <= size <= 1024 * 1024:
        raise DeskflowProtocolError("Invalid Deskflow frame size")
    return await reader.readexactly(size)


async def send_frame(writer, payload):
    writer.write(struct.pack("!I", len(payload)) + payload)
    await writer.drain()


async def exchange(reader, writer, name, width, height, on_input):
    hello = await asyncio.wait_for(read_frame(reader), 5)
    if len(hello) != 11 or hello[:7] not in (b"Synergy", b"Barrier"):
        raise DeskflowProtocolError("Invalid Deskflow hello")
    major, minor = struct.unpack("!HH", hello[7:])
    if major != 1 or minor < 8:
        raise DeskflowProtocolError("Deskflow protocol 1.8 required")
    await send_frame(writer, hello[:7] + struct.pack("!HHI", 1, 8, len(name)) + name)
    read_timeout = DEFAULT_READ_TIMEOUT
    while True:
        packet = await asyncio.wait_for(read_frame(reader), read_timeout)
        command, body = packet[:4], packet[4:]
        if command == b"QINF":
            await send_frame(writer, b"DINF" + struct.pack(
                "!7h", 0, 0, width, height, 0, width // 2, height // 2
            ))
        elif command == b"CALV":
            await send_frame(writer, b"CALV")
        elif command == b"CROP":
            read_timeout = DEFAULT_READ_TIMEOUT
        elif command == b"DSOP":
            if len(body) < 4:
                raise DeskflowProtocolError("Invalid Deskflow options")
            count, = struct.unpack_from("!I", body)
            if count % 2 or len(body) != 4 + count * 4:
                raise DeskflowProtocolError("Invalid Deskflow options")
            for option, value in struct.iter_unpack("!4si", body[4:]):
                if option == b"HART":
                    # Deskflow gives the interval in ms and allows three missed beats.
                    read_timeout = 3 * value / 1000 if value > 0 else None
        elif command == b"CBYE":
            return
        elif command in (b"EICV", b"EBSY", b"EUNK", b"EBAD"):
            raise DeskflowProtocolError(f"Deskflow rejected screen ({command.decode()})")
        elif command in (b"CINN", b"COUT", b"DMMV", b"DMRM", b"DMWM",
                         b"DMDN", b"DKDN", b"DKDL", b"DKRP"):
            await on_input(command, body)


class DeskflowClient:
    def __init__(self, host, port, name, width, height, fingerprint, certificate=None):
        self.host = host
        self.port = port
        self.name = name
        self.width = width
        self.height = height
        self.fingerprint = fingerprint
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.check_hostname = False
        self.context.verify_mode = ssl.CERT_NONE
        if certificate:
            self.context.load_cert_chain(certificate)

    async def run(self, on_input):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, ssl=self.context), 5
        )
        try:
            certificate = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            if not hmac.compare_digest(hashlib.sha256(certificate).digest(), self.fingerprint):
                raise DeskflowProtocolError("Deskflow server certificate fingerprint mismatch")
            await exchange(reader, writer, self.name, self.width, self.height, on_input)
        finally:
            writer.close()
            await on_input(b"COUT", b"")
