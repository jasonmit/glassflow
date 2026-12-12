import asyncio
from contextlib import suppress

import aiohttp
from yarl import URL


class GlasshouseRemote:
    def __init__(self, session, url, token):
        self.session = session
        self.url = URL(url)
        self.auth = {"Authorization": f"Bearer {token}"} if token else {}
        self.socket = None
        self.receiver = None

    async def ready(self):
        try:
            async with self.session.get(
                self.url / "api" / "stats", headers=self.auth, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=4),
            ) as response:
                if response.status != 200:
                    return None
                stats = await response.json()
                power = stats.get("powerState")
                if not isinstance(power, dict):
                    return None
                return power.get("systemOn") is True and power.get("screenOn") is True
        except (aiohttp.ClientError, TimeoutError, ValueError, AttributeError):
            return None

    async def open(self):
        async with asyncio.timeout(4):
            self.socket = await self.session.ws_connect(
                self.url / "api" / "pointer", headers=self.auth,
                timeout=aiohttp.ClientWSTimeout(ws_close=0.5),
            )
        self.receiver = asyncio.create_task(self.receive_errors())

    async def receive_errors(self):
        async for message in self.socket:
            if message.type == aiohttp.WSMsgType.TEXT:
                return

    async def wait_for_pointer_loss(self):
        await asyncio.shield(self.receiver)
        raise ConnectionError("Glasshouse pointer unavailable")

    async def close(self):
        if self.receiver is not None:
            self.receiver.cancel()
            with suppress(asyncio.CancelledError):
                await self.receiver
            self.receiver = None
        if self.socket is not None:
            await self.socket.close()
            self.socket = None

    async def pointer(self, payload):
        if self.socket is None or self.socket.closed or self.receiver.done():
            raise ConnectionError("Glasshouse pointer unavailable")
        async with asyncio.timeout(1):
            await self.socket.send_json(payload)

    async def move(self, dx, dy):
        if dx or dy:
            moves = []
            while dx or dy:
                # webOS may clamp individual relative events even though
                # Glasshouse accepts larger deltas.
                step_x = max(-100, min(100, dx))
                step_y = max(-100, min(100, dy))
                moves.append({"dx": step_x, "dy": step_y})
                dx -= step_x
                dy -= step_y
            for offset in range(0, len(moves), 120):
                await self.pointer({"move": moves[offset:offset + 120]})

    async def click(self):
        await self.pointer({"click": True})

    async def scroll(self, dx, dy):
        def scale(delta):
            if not delta:
                return 0
            steps = max(1, round(abs(delta) / 120))
            return steps if delta > 0 else -steps

        if dx or dy:
            await self.pointer({"scroll": {"dx": -scale(dx), "dy": scale(dy)}})

    async def control(self, action, value):
        async with self.session.post(
            self.url / "api" / "control", headers=self.auth, allow_redirects=False,
            json={"action": action, "value": value}, timeout=aiohttp.ClientTimeout(total=2),
        ) as response:
            if response.status != 200:
                raise ConnectionError("Glasshouse refused input")
            # Unsupported or unfocused text fields are normal on webOS.
            result = await response.json()
            if not isinstance(result, dict):
                raise ConnectionError("Invalid Glasshouse control response")
            if result.get("ok") is not True and action != "sendText":
                raise ConnectionError("Glasshouse rejected remote key")

    async def button(self, name):
        await self.control("rcu", name)

    async def backspace(self):
        await self.control("keyboardKey", "backspace")

    async def text(self, value):
        await self.control("sendText", {"text": value, "replace": 0, "full": value})
