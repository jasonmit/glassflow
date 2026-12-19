from time import monotonic

from .ssh import CommandError


class TVRemote:
    def __init__(self, ssh):
        self.ssh = ssh

    async def _without_focus_change(self, op, value, *, deadline):
        # Only clicks and navigation require a confirmed new focus target.
        try:
            await self.ssh.request(op, value, deadline=deadline)
        except CommandError as error:
            if error.outcome not in ("skipped", "expired"):
                raise

    async def align(self, x, y):
        await self.ssh.stream("pointer", {"align": {"x": x, "y": y}})

    async def move(self, dx, dy):
        await self.ssh.stream("pointer", {"move": {"dx": dx, "dy": dy}})

    async def leave(self):
        await self.ssh.stream("leave", None)

    async def click(self, *, deadline):
        await self.ssh.request("pointer", {"click": True}, deadline=deadline)

    async def scroll(self, ticks_x, ticks_y, *, deadline):
        await self.ssh.stream(
            "pointer", {"scroll": {"dx": -ticks_x, "dy": ticks_y}}, deadline=deadline
        )

    async def adjust_volume(self, batch):
        direction, deadlines = batch
        latest = deadlines[-1]
        if monotonic() >= latest:
            return
        # Other remotes can change the level between any two batches.
        level = (await self.ssh.request("audio")).get("volume")
        if type(level) is not int or not 0 <= level <= 100:
            raise ValueError("Unknown TV volume")

        # The helper applies only steps still fresh on arrival. Ages are
        # relative to the newest step, independent of either machine's clock.
        now = monotonic()
        if now >= latest:
            return
        ages = [latest - d for d in deadlines if d > now]
        await self._without_focus_change(
            "volume",
            {
                "level": level,
                "step": direction,
                "ages": ages,
            },
            deadline=latest,
        )

    async def toggle_mute(self, deadline):
        muted = (await self.ssh.request("audio")).get("muted")
        if isinstance(muted, bool) and monotonic() < deadline:
            await self._without_focus_change("mute", not muted, deadline=deadline)

    async def play_pause(self, deadline):
        await self._without_focus_change("playpause", None, deadline=deadline)

    async def button(self, name, *, deadline):
        await self.ssh.request("button", name, deadline=deadline)

    async def backspace(self, *, deadline):
        await self.text("", replace=1, deadline=deadline)

    async def text(self, value, *, deadline, replace=0):
        await self._without_focus_change(
            "text", {"text": value, "replace": replace}, deadline=deadline
        )
