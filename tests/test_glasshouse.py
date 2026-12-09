import unittest

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from bridge.glasshouse import GlasshouseRemote


class GlasshouseTests(unittest.IsolatedAsyncioTestCase):
    async def test_auth_payloads_and_standby_with_http_still_running(self):
        events = []

        async def pointer(request):
            self.assertEqual(request.headers["Authorization"], "Bearer test-token")
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                events.append(message.json())
            return ws

        async def control(request):
            self.assertEqual(request.headers["Authorization"], "Bearer test-token")
            events.append(await request.json())
            return web.json_response({"ok": True})

        power = {"systemOn": True, "screenOn": True}

        async def stats(request):
            self.assertEqual(request.headers["Authorization"], "Bearer test-token")
            return web.json_response({"powerState": power})

        app = web.Application()
        app.router.add_get("/api/pointer", pointer)
        app.router.add_get("/api/stats", stats)
        app.router.add_post("/api/control", control)
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            remote = GlasshouseRemote(session, server.make_url("/"), "test-token")
            self.assertTrue(await remote.ready())
            await remote.open()
            await remote.move(4, -2)
            await remote.click()
            await remote.scroll(0, -120)
            await remote.scroll(0, 120)
            await remote.move(10000, 0)
            await remote.close()
            await remote.text("é")
            await remote.backspace()
            power["systemOn"] = False
            self.assertFalse(await remote.ready())

        self.assertEqual(events, [
            {"move": [{"dx": 4, "dy": -2}]},
            {"click": True},
            {"scroll": {"dx": 0, "dy": -1}},
            {"scroll": {"dx": 0, "dy": 1}},
            {"move": [{"dx": 100, "dy": 0}] * 100},
            {"action": "sendText", "value": {"text": "é", "replace": 0, "full": "é"}},
            {"action": "keyboardKey", "value": "backspace"},
        ])
