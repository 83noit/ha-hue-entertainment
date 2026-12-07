"""End-to-end integration test: pair → DTLS stream → frames received.

HTTP pairing uses aiohttp TestClient (no real port).
DTLS uses a real DTLSPSKServer + openssl s_client subprocess.

Needs the dtls-psk package, OpenSSL 3's libssl and the openssl binary:
    pytest tests/test_e2e.py -v
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import struct
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from conftest import free_udp_port

# The DTLS server is the dtls-psk package (requirements_test.txt); these tests
# are skipped where it is not installed, such as the plain nix shell.
DTLSPSKServer = pytest.importorskip("dtls_psk").DTLSPSKServer

# ---------------------------------------------------------------------------
# Bootstrap: load hue_entertainment modules without a real HA install
# ---------------------------------------------------------------------------

_base = Path(__file__).parent.parent / "custom_components" / "hue_entertainment"

_pkg_stub = types.ModuleType("hue_entertainment")
_pkg_stub.__path__ = [str(_base)]  # type: ignore[attr-defined]
_pkg_stub.__package__ = "hue_entertainment"
sys.modules.setdefault("hue_entertainment", _pkg_stub)


def _load(name: str, filename: str):
    path = _base / filename
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_load("hue_entertainment.const", "const.py")
_load("hue_entertainment.user_store", "user_store.py")
_hue_api = _load("hue_entertainment.hue_api", "hue_api.py")

HueAPIServer = _hue_api.HueAPIServer

# ---------------------------------------------------------------------------
# Test constants
# ---------------------------------------------------------------------------

_BRIDGE_ID = "001788FFFE654321"
_MAC = "00:17:88:65:43:21"
_CONFIG_ID = "e2e-config-uuid-0001"
_LIGHTS = ["light.a", "light.b", "light.c"]


# ---------------------------------------------------------------------------
# Helper: build a HueStream v2 frame
# ---------------------------------------------------------------------------


def build_huestream_frame(config_id: str, channels: list[tuple[int, int, int, int]]) -> bytes:
    """Build a minimal HueStream v2 frame.

    channels: list of (channel_id, r, g, b) with 16-bit values.
    """
    header = bytearray()
    header.extend(b"HueStream")  # 9 bytes
    header.extend(b"\x02\x00")  # API version 2.0
    header.append(0x01)  # sequence number
    header.extend(b"\x00\x00")  # reserved
    header.append(0x00)  # colorspace: RGB
    header.append(0x00)  # reserved
    header.extend(config_id.encode("ascii")[:36].ljust(36, b"\x00"))  # 36-byte UUID

    for channel_id, r, g, b in channels:
        header.append(channel_id)
        header.extend(struct.pack(">HHH", r, g, b))

    return bytes(header)


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def dtls_port() -> int:
    """The UDP port the bridge fixture's DTLS server listens on."""
    return free_udp_port()


@pytest_asyncio.fixture
async def bridge(dtls_port):
    """Wire HueAPIServer (TestClient) + DTLSPSKServer (real port)."""
    frames: list[bytes] = []
    frame_event = asyncio.Event()

    def on_frame(data: bytes) -> None:
        frames.append(data)
        frame_event.set()

    api_server = HueAPIServer(
        bridge_id=_BRIDGE_ID,
        mac=_MAC,
        host_ip="127.0.0.1",
        http_port=0,
        channel_count=len(_LIGHTS),
        light_entities=_LIGHTS,
    )
    api_server.set_link_button(True)

    def psk_lookup(identity: str) -> bytes | None:
        hex_key = api_server.get_user_psk(identity)
        return bytes.fromhex(hex_key) if hex_key else None

    dtls_server = DTLSPSKServer(
        host="127.0.0.1",
        port=dtls_port,
        psk_callback=psk_lookup,
        frame_callback=on_frame,
    )

    app = web.Application()
    api_server._register_routes(app)

    await dtls_server.async_start()
    try:
        async with TestClient(TestServer(app)) as client:
            yield client, api_server, dtls_server, frames, frame_event
    finally:
        await dtls_server.async_stop()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestE2EFlow:
    @pytest.mark.asyncio
    async def test_full_tv_flow(self, bridge, dtls_port):
        """Pair → start entertainment → DTLS stream → frames arrive."""
        client, api_server, dtls_server, frames, frame_event = bridge

        # Pair
        resp = await client.post("/api", json={"devicetype": "tv#test", "generateclientkey": True})
        body = await resp.json()
        username = body[0]["success"]["username"]
        clientkey = body[0]["success"]["clientkey"]

        # Start entertainment (v1 group PUT)
        put_resp = await client.put(
            f"/api/{username}/groups/1",
            json={"stream": {"active": True}},
        )
        assert put_resp.status == 200

        # Connect via DTLS and send HueStream frames
        proc = subprocess.Popen(
            [
                "openssl",
                "s_client",
                "-dtls",
                "-psk",
                clientkey,
                "-psk_identity",
                username,
                "-connect",
                f"127.0.0.1:{dtls_port}",
                "-quiet",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        try:
            frame = build_huestream_frame(
                _CONFIG_ID, [(0, 0xFFFF, 0, 0), (1, 0, 0xFFFF, 0), (2, 0, 0, 0xFFFF)]
            )
            for _ in range(5):
                proc.stdin.write(frame)
                proc.stdin.flush()
                time.sleep(0.05)

            await asyncio.wait_for(frame_event.wait(), timeout=5.0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        assert len(frames) >= 1
        assert frames[0].startswith(b"HueStream")

        # Stop entertainment (v1 group PUT)
        await client.put(
            f"/api/{username}/groups/1",
            json={"stream": {"active": False}},
        )

    @pytest.mark.asyncio
    async def test_wrong_psk_rejected(self, bridge, dtls_port):
        """Client with correct identity but wrong PSK gets no frames."""
        client, api_server, dtls_server, frames, frame_event = bridge

        # Pair (server now knows the correct clientkey)
        resp = await client.post("/api", json={"devicetype": "tv#test", "generateclientkey": True})
        body = await resp.json()
        username = body[0]["success"]["username"]
        wrong_key = "0000000000000000000000000000000f"  # 16 bytes, wrong value

        proc = subprocess.Popen(
            [
                "openssl",
                "s_client",
                "-dtls",
                "-psk",
                wrong_key,
                "-psk_identity",
                username,
                "-connect",
                f"127.0.0.1:{dtls_port}",
                "-quiet",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        try:
            proc.stdin.write(b"bad data")
            proc.stdin.flush()
            await asyncio.sleep(1.0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        assert len(frames) == 0, "Frames received despite wrong PSK"

    @pytest.mark.asyncio
    async def test_unpaired_identity_rejected(self, bridge, dtls_port):
        """Client with an unknown identity gets no frames."""
        client, api_server, dtls_server, frames, frame_event = bridge

        unknown_user = "never-paired-identity"
        some_key = "aabbccddeeff00112233445566778899"

        proc = subprocess.Popen(
            [
                "openssl",
                "s_client",
                "-dtls",
                "-psk",
                some_key,
                "-psk_identity",
                unknown_user,
                "-connect",
                f"127.0.0.1:{dtls_port}",
                "-quiet",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        try:
            proc.stdin.write(b"bad data")
            proc.stdin.flush()
            await asyncio.sleep(1.0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        assert len(frames) == 0, "Frames received for unknown identity"


# ---------------------------------------------------------------------------
# Failed handshakes, as the dtls-psk package reports them
# ---------------------------------------------------------------------------

_DTLS_LOGGER = "dtls_psk.server"


def _s_client(port: int, identity: str, key: str) -> subprocess.Popen:
    return subprocess.Popen(
        [
            "openssl",
            "s_client",
            "-dtls",
            "-psk",
            key,
            "-psk_identity",
            identity,
            "-connect",
            f"127.0.0.1:{port}",
            "-quiet",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _handshake_failures(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == _DTLS_LOGGER and "handshake with" in record.getMessage()
    ]


async def _until(condition, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)


class TestFailedHandshakes:
    async def _pair(self, client) -> tuple[str, str]:
        resp = await client.post("/api", json={"devicetype": "tv#test", "generateclientkey": True})
        success = (await resp.json())[0]["success"]
        return success["username"], success["clientkey"]

    @pytest.mark.asyncio
    async def test_wrong_key_is_given_up_after_five_seconds_with_one_warning(
        self, bridge, dtls_port, caplog
    ):
        """A wrong key looks like a client that stopped answering: 5 s, then the next client.

        The server's read timeout is 10 s here (as in the integration): the
        handshake limit is the shorter one.
        """
        client, _api, dtls_server, frames, frame_event = bridge
        username, clientkey = await self._pair(client)
        caplog.set_level(logging.DEBUG, logger=_DTLS_LOGGER)

        started = time.monotonic()
        proc = _s_client(dtls_port, username, "0000000000000000000000000000000f")
        try:
            await _until(lambda: _handshake_failures(caplog), timeout=9.0)
            elapsed = time.monotonic() - started
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        assert 4.0 < elapsed < 8.0, elapsed
        (failure,) = _handshake_failures(caplog)
        assert failure.levelno == logging.WARNING
        assert failure.exc_info is None  # a line, not a traceback
        assert "127.0.0.1:" in failure.getMessage()
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not frames and not dtls_server.in_session

        # ...and the server is free again: the right key gets in
        proc = _s_client(dtls_port, username, clientkey)
        try:
            frame = build_huestream_frame(_CONFIG_ID, [(0, 0xFFFF, 0, 0)])
            deadline = time.monotonic() + 5.0
            while not frame_event.is_set() and time.monotonic() < deadline:
                proc.stdin.write(frame)
                proc.stdin.flush()
                await asyncio.sleep(0.1)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        assert frames and frames[0].startswith(b"HueStream")

    @pytest.mark.asyncio
    async def test_unknown_identity_is_one_warning_not_an_error(self, bridge, dtls_port, caplog):
        _client, _api, dtls_server, frames, _event = bridge
        caplog.set_level(logging.DEBUG, logger=_DTLS_LOGGER)

        proc = _s_client(dtls_port, "never-paired-identity", "aabbccddeeff00112233445566778899")
        try:
            await _until(lambda: _handshake_failures(caplog), timeout=9.0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        (failure,) = _handshake_failures(caplog)
        assert failure.levelno == logging.WARNING
        assert failure.exc_info is None
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not frames
