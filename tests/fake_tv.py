"""A fake Philips TV speaking just enough JointSpace for the tests (plain HTTP).

Serves ``/6/system``, ``/6/ambilight/{topology,measured,processed}`` and the
PIN pairing pair, with real Digest checks. Tests point ``ha-philipsjs`` at it
by patching the library's port constants (it has no port argument).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import socket
from typing import Any

from aiohttp import web

REALM = "XTV"
NONCE = "fake-nonce"
DEVICE_KEY = "f" * 64
PIN = "1234"

TOPOLOGY = {"layers": "1", "left": 4, "top": 6, "right": 4, "bottom": 0}


def measured(rgb: tuple[int, int, int] = (0, 0, 0), topology: dict | None = None) -> dict:
    """An ``ambilight/measured`` body with every pixel the same colour."""
    topology = topology or TOPOLOGY
    r, g, b = rgb
    return {
        "layer1": {
            side: {str(i): {"r": r, "g": g, "b": b} for i in range(int(topology[side]))}
            for side in ("left", "top", "right", "bottom")
        }
    }


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()  # noqa: S324


def closed_port() -> int:
    """A TCP port nothing listens on (connections are refused at once)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class FakeTV:
    def __init__(self, *, pairing: bool = True, topology: dict | None = None) -> None:
        self.pairing = pairing
        self.topology: Any = dict(topology or TOPOLOGY)
        self.measured: Any = measured((200, 100, 50), self.topology)
        self.processed: Any = measured((0, 0, 0), self.topology)
        self.system: Any = None  # replaces the generated /6/system body when set
        self.username: str | None = None
        self.password: str | None = None
        self.status: dict[str, int] = {}  # path suffix -> status to answer with
        self.delay: dict[str, float] = {}  # path suffix -> seconds to stall
        self.requests: list[str] = []
        self.challenges = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.port = 0
        self._pending_device: str | None = None
        self._runner: web.AppRunner | None = None

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> int:
        app = web.Application(middlewares=[self._track])
        app.router.add_get("/6/system", self._system)
        app.router.add_get("/6/ambilight/{what}", self._ambilight)
        app.router.add_post("/6/pair/request", self._pair_request)
        app.router.add_post("/6/pair/grant", self._pair_grant)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        return self.port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def paired(self, username: str = "device", password: str = DEVICE_KEY) -> tuple[str, str]:
        """Pretend pairing already happened; returns the credentials."""
        self.username, self.password = username, password
        return username, password

    def count(self, suffix: str) -> int:
        return sum(1 for path in self.requests if path.endswith(suffix))

    # -- handlers ----------------------------------------------------------

    @web.middleware
    async def _track(self, request: web.Request, handler):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            suffix = request.path.removeprefix("/6/")
            self.requests.append(suffix)
            if delay := self.delay.get(suffix):
                await asyncio.sleep(delay)
            if status := self.status.get(suffix):
                return web.Response(status=status, text="error")
            return await handler(request)
        finally:
            self.in_flight -= 1

    def _authorized(self, request: web.Request, username: str | None, password: str | None) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Digest ") or username is None or password is None:
            return False
        fields = dict(re.findall(r'(\w+)="?([^",]+)"?', header[7:]))
        if fields.get("username") != username or fields.get("nonce") != NONCE:
            return False
        ha1 = _md5(f"{username}:{REALM}:{password}")
        ha2 = _md5(f"{request.method}:{fields.get('uri')}")
        expected = _md5(
            f"{ha1}:{NONCE}:{fields.get('nc')}:{fields.get('cnonce')}:{fields.get('qop')}:{ha2}"
        )
        return fields.get("response") == expected

    def _challenge(self) -> web.Response:
        self.challenges += 1
        return web.Response(
            status=401,
            headers={
                "WWW-Authenticate": f'Digest realm="{REALM}", nonce="{NONCE}", qop="auth", algorithm=MD5'
            },
        )

    async def _system(self, request: web.Request) -> web.Response:
        if self.system is not None:
            return web.json_response(self.system)
        features = {"secured_transport": "false"}
        if self.pairing:
            features["pairing_type"] = "digest_auth_pairing"
        return web.json_response(
            {
                "name": "Fake TV",
                "api_version": {"Major": 6, "Minor": 2, "Patch": 0},
                "featuring": {
                    "jsonfeatures": {"ambilight": ["LoungeLight", "Hue", "Ambilight"]},
                    "systemfeatures": features,
                },
            }
        )

    async def _ambilight(self, request: web.Request) -> web.Response:
        if self.pairing and not self._authorized(request, self.username, self.password):
            return self._challenge()
        what = request.match_info["what"]
        body = {"topology": self.topology, "measured": self.measured, "processed": self.processed}
        if what not in body:
            return web.Response(status=404)
        if isinstance(body[what], str):
            return web.Response(text=body[what], content_type="application/json")
        return web.json_response(body[what])

    async def _pair_request(self, request: web.Request) -> web.Response:
        data = await request.json()
        self._pending_device = data["device"]["id"]
        return web.json_response(
            {"error_id": "SUCCESS", "error_text": "", "timestamp": 12345, "auth_key": DEVICE_KEY}
        )

    async def _pair_grant(self, request: web.Request) -> web.Response:
        if not self._authorized(request, self._pending_device, DEVICE_KEY):
            return self._challenge()
        data = await request.json()
        if data["auth"]["pin"] != PIN:
            return web.json_response({"error_id": "INVALID_PIN", "error_text": "wrong pin"})
        self.username, self.password = self._pending_device, DEVICE_KEY
        return web.json_response({"error_id": "SUCCESS", "error_text": ""})
