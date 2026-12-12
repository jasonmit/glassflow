import struct


NAVIGATION = {
    0xef0d: "ok", 0xef1b: "back",
    0xef51: "left", 0xef52: "up", 0xef53: "right", 0xef54: "down",
}
VOLUME_STEPS = {0xe0ae: -1, 0xe0af: 1}


def entry_moves(x, y, width, height):
    horizontal_distance = min(x, width - 1 - x)
    vertical_distance = min(y, height - 1 - y)
    if min(horizontal_distance, vertical_distance) > 1:
        return ()

    left = x < width / 2
    top = y < height / 2
    sweep = (-10000 if left else 10000, -10000 if top else 10000)
    if horizontal_distance <= vertical_distance:
        return sweep, (0, y if top else y - (height - 1))
    return sweep, (x if left else x - (width - 1), 0)


class InputRouter:
    def __init__(self, remote, entry_geometry=None):
        self.remote = remote
        self.entry_geometry = entry_geometry
        self.position = None

    async def handle(self, command, body):
        if command == b"CINN":
            self.position = struct.unpack_from("!hh", body)
            if self.entry_geometry is not None:
                # Sweep to a known corner, then move along the shared edge.
                for dx, dy in entry_moves(*self.position, *self.entry_geometry):
                    await self.remote.move(dx, dy)
        elif command == b"COUT":
            self.position = None
        elif self.position is not None:
            if command == b"DMMV":
                x, y = struct.unpack("!hh", body)
                previous_x, previous_y = self.position
                self.position = (x, y)
                await self.remote.move(x - previous_x, y - previous_y)
            elif command == b"DMRM":
                await self.remote.move(*struct.unpack("!hh", body))
            elif command == b"DMWM":
                await self.remote.scroll(*struct.unpack("!hh", body))
            elif command == b"DMDN" and body == b"\x01":
                await self.remote.click()
            elif command in (b"DKDN", b"DKDL", b"DKRP"):
                key, modifiers = struct.unpack_from("!HH", body)
                if modifiers & 0x1e:  # Control, Alt, Meta, Super
                    return
                if key == 0xef08:
                    if modifiers & 0x01:  # Shift
                        await self.remote.button("back")
                    else:
                        await self.remote.backspace()
                elif key in VOLUME_STEPS:
                    await self.remote.control("volumeStep", VOLUME_STEPS[key])
                elif key in NAVIGATION:
                    await self.remote.button(NAVIGATION[key])
                elif not 0xe000 <= key <= 0xf8ff and chr(key).isprintable():
                    await self.remote.text(chr(key))
