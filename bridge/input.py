import asyncio
import logging
import struct
from time import monotonic

from .ssh import CommandError
from .worker import SerialWorker, close_workers

# Deskflow KeyIDs (KeyTypes.h) mapped to TV actions.
NAVIGATION = {
    0xEF09: "tab",
    0xEE20: "shifttab",  # LeftTab can arrive as a distinct key.
    0xEF0D: "ok",  # Enter
    0xEF1B: "back",  # Escape
    0xEF51: "left",
    0xEF52: "up",
    0xEF53: "right",
    0xEF54: "down",
    0xEF55: "pageup",
    0xEF56: "pagedown",
}
REMOTE_BUTTONS = {
    0xEF50: "home",
    0xE0A6: "back",  # Browser Back
    0xEFBE: "red",  # F1–F4
    0xEFBF: "green",
    0xEFC0: "yellow",
    0xEFC1: "blue",
    0xEFC2: "input",  # F5
}

# Normalize keypad KeyIDs to their regular keyboard equivalents.
KEYPAD = {
    0xEF80: ord(" "),
    0xEF89: 0xEF09,  # Tab
    0xEF8D: 0xEF0D,  # Enter
    0xEF96: 0xEF51,  # Left
    0xEF97: 0xEF52,  # Up
    0xEF98: 0xEF53,  # Right
    0xEF99: 0xEF54,  # Down
    0xEF9F: 0xEFFF,  # Delete
    0xEFBD: ord("="),
    # Keypad operators and digits have consecutive IDs from Multiply through 9.
    **{0xEFAA + i: ord(char) for i, char in enumerate("*+,-./0123456789")},
}
VOLUME_STEPS = {0xE0AE: -1, 0xE0AF: 1}
MUTE = 0xE0AD
PLAYBACK = {0xE0B0: "next", 0xE0B1: "previous", 0xE0B2: "stop", 0xE0B3: "playpause"}
MAX_KEY_REPEATS = 32  # Bound serial TV requests from a single packet.
MAX_SCREEN_SIZE = 10000
WHEEL_TICK = 120  # Deskflow wheel units per notch.
CONTROL_TTL = 0.5
LOST_FOCUS = object()


def control_deadline():
    return monotonic() + CONTROL_TTL


def _merge_volume(previous, incoming):
    direction, deadlines = previous
    step, new_deadlines = incoming
    if direction == step:
        # Preserve reversals. Only the newest 100 steps can affect a clamped level.
        return direction, (deadlines + new_deadlines)[-100:]


class InputRouter:
    def __init__(
        self, remote, align_entry=False, *, screen_size=(MAX_SCREEN_SIZE, MAX_SCREEN_SIZE)
    ):
        self.remote = remote
        self.align_entry = align_entry
        self.screen_size = screen_size
        self.pressed = set()
        self.position = None
        self.focus_known = False
        self._recover_after = 0
        self.controls = SerialWorker(self._send_control, self._control_failed, limit=128)
        self.media = SerialWorker(self._send_media, self._media_failed, limit=32)
        self.volume = SerialWorker(remote.adjust_volume, self._volume_failed, limit=32)
        self._click_action = remote.click

    async def close(self):
        self.position = None
        await close_workers(self.controls, self.media, self.volume)

    async def _leave(self):
        # Only focus-sensitive work expires when the pointer leaves the TV.
        self.pressed.clear()
        self.position = None
        await close_workers(self.controls)

    async def _send_media(self, item):
        deadline, key = item
        if monotonic() >= deadline:
            return
        if key == MUTE:
            await self.remote.toggle_mute(deadline)
        else:
            await self.remote.playback(PLAYBACK[key], deadline)

    @staticmethod
    def _media_failed(error):
        logging.warning("TV media command failed (%s)", type(error).__name__)

    def _volume_failed(self, error):
        # A timed-out write may have succeeded. Don't replay stale presses.
        self.volume.clear()
        self._media_failed(error)

    def _retire_pending_clicks(self, cutoff):
        # Only keys after the click depend on its intended target.
        self.controls.replace_from(lambda item: item[1] is self._click_action, (cutoff, LOST_FOCUS))

    def _control_failed(self, error):
        refused = isinstance(error, CommandError) and error.outcome == "refused"
        if self.focus_known and not refused:
            # An uncertain edit could still land after a focus change.
            self._retire_pending_clicks(control_deadline())
        logging.warning("TV control failed (%s)", type(error).__name__)

    def _lose_focus(self, cutoff):
        self.focus_known = False
        # A queued cancellation must not supersede a later failure or fresh press.
        self._recover_after = max(self._recover_after, cutoff)

    async def _send_control(self, item):
        if item[1] is LOST_FOCUS:
            self._lose_focus(item[0])
            return
        deadline, action, args, edit, fresh = item
        # A new press after failure can recover. Queued keys and repeats cannot.
        can_recover = action is self._click_action or (fresh and deadline > self._recover_after)
        if not self.focus_known and not can_recover:
            return
        if monotonic() >= deadline:
            if not edit:
                # Compare press deadlines against the actual expiry, not worker wake-up.
                self._lose_focus(deadline + CONTROL_TTL)
            return
        try:
            await action(*args, deadline=deadline)
        except (OSError, ValueError) as error:
            if not edit:
                expired = isinstance(error, CommandError) and error.outcome == "expired"
                # The helper's conservative clock offset can expire input early.
                cutoff = min(deadline, monotonic()) if expired else monotonic()
                self._lose_focus(cutoff + CONTROL_TTL)
            raise
        self.focus_known = True

    def queue_control(self, deadline, action, *args, count=1, edit=False, fresh=False):
        item = (deadline, action, args, edit, fresh)
        for _ in range(count):
            if not self.controls.submit(
                item, reject_if_full=True, overflow_marker=None if edit else (deadline, LOST_FOCUS)
            ):
                logging.warning("TV control backlog full; dropping input")
                return False
        return True

    async def handle(self, command, body, deadline=None, moved=False):
        if deadline is None:
            deadline = control_deadline()
        if command == b"CINN":
            self.pressed.clear()
            self.controls.clear()
            self.focus_known = True
            self.position = struct.unpack_from("!hh", body)
            self.wheel_x = self.wheel_y = 0
            if self.align_entry:
                await self.remote.align(*self.position)
        elif command == b"COUT":
            await self._leave()
            await self.remote.leave()
        elif self.position is None:
            return
        elif command in (b"DMMV", b"DMRM"):
            dx, dy = struct.unpack("!hh", body)
            previous_x, previous_y = self.position
            if command == b"DMMV":
                self.position = (dx, dy)
                dx -= previous_x
                dy -= previous_y
            else:
                width, height = self.screen_size
                self.position = (
                    max(0, min(width - 1, previous_x + dx)),
                    max(0, min(height - 1, previous_y + dy)),
                )
            if moved or dx or dy:
                self._retire_pending_clicks(deadline)
            if dx or dy:
                await self.remote.move(dx, dy)
        elif command == b"DMWM":
            await self._scroll(*struct.unpack("!hh", body), deadline)
        elif command == b"DMDN" and body == b"\x01":
            await self._click(deadline)
        elif command == b"DMDN" and body == b"\x04":  # First side button
            self.queue_control(deadline, self.remote.button, "back", fresh=True)
        elif command == b"DKUP":
            (button,) = struct.unpack_from("!H", body, 4)
            self.pressed.discard(button)
        elif command in (b"DKDN", b"DKDL", b"DKRP"):
            self._key(command, body, deadline)

    async def _click(self, deadline):
        if self.queue_control(deadline, self._click_action):
            # Let an idle worker dispatch before motion, but never hold up COUT
            # waiting for a previous key or the click acknowledgement.
            await asyncio.sleep(0)

    async def _scroll(self, dx, dy, deadline):
        self.wheel_x += dx
        self.wheel_y += dy
        # Truncate toward zero so negative deltas also wait for a full tick.
        ticks_x = int(self.wheel_x / WHEEL_TICK)
        ticks_y = int(self.wheel_y / WHEEL_TICK)
        if ticks_x or ticks_y:
            self._retire_pending_clicks(deadline)
            self.wheel_x -= ticks_x * WHEEL_TICK
            self.wheel_y -= ticks_y * WHEEL_TICK
            # Let an earlier navigation key start without waiting for its release.
            await asyncio.sleep(0)
            if monotonic() < deadline:
                await self.remote.scroll(ticks_x, ticks_y, deadline=deadline)

    def _key(self, command, body, deadline):
        # The button identifies the physical key across press, repeat and release.
        if command == b"DKRP":
            key, modifiers, count, button = struct.unpack_from("!HHHH", body)
            if button not in self.pressed:
                return
            count = min(count, MAX_KEY_REPEATS)
        else:
            key, modifiers, button = struct.unpack_from("!HHH", body)
            self.pressed.add(button)
            count = 1
        key = KEYPAD.get(key, key)
        if modifiers & 0x1E:  # Control, Alt, Meta, Super
            return
        if key in REMOTE_BUTTONS:
            if command != b"DKRP":
                self.queue_control(deadline, self.remote.button, REMOTE_BUTTONS[key], fresh=True)
            return
        if key == MUTE or key in PLAYBACK:
            if command != b"DKRP":
                self.media.submit((deadline, key))
            return

        navigation = NAVIGATION.get(key)
        if navigation == "tab" and modifiers & 0x01:
            navigation = "shifttab"
        if navigation:
            self.queue_control(
                deadline, self.remote.button, navigation, count=count, fresh=command != b"DKRP"
            )
        elif key == 0xEF08:
            self.queue_control(deadline, self.remote.backspace, count=count, edit=True)
        elif key == 0xEFFF:
            self.queue_control(deadline, self.remote.button, "delete", count=count, edit=True)
        elif key in VOLUME_STEPS:
            if monotonic() >= deadline:
                return
            if count:
                self.volume.submit((VOLUME_STEPS[key], (deadline,) * count), merge=_merge_volume)
        # Deskflow uses Unicode's private-use range for special keys.
        elif not 0xE000 <= key <= 0xF8FF and chr(key).isprintable():
            self.queue_control(deadline, self.remote.text, chr(key), count=count, edit=True)
