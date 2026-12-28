"""SSDP (UPnP) discovery for the bridge: answers M-SEARCH, announces itself.

Philips TVs of about 2019-2021 (Saphi) are reported to find a Hue bridge only
this way and to ignore the mDNS record. Behind an option, off by default.

Modelled on captures of real BSB002 bridges, which answer every search with the
same three replies, whatever it asked for.

UDP 1900 is shared with Home Assistant's own SSDP integration: the socket is
bound with SO_REUSEADDR / SO_REUSEPORT so both receive the multicast queries.
If the port still can't be had, SSDP simply stays off.
"""

from __future__ import annotations

import asyncio
import logging
import random
import socket
from ipaddress import ip_address
from typing import Any

from .const import BRIDGE_API_VERSION, BRIDGE_UDN_PREFIX

_LOGGER = logging.getLogger(__name__)

SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
NOTIFY_INTERVAL = 60.0  # seconds between ssdp:alive announcements
MAX_AGE = 100
MULTICAST_TTL = 2  # the UPnP default
# Longest wait before answering, in seconds. A real bridge takes some 0.1 s,
# whatever longer time the search allows.
MAX_REPLY_DELAY = 0.2
# Real bridges of this API version start with "Hue/1.0"; old ones (up to about
# 1.35) with "Linux/3.14.0". Never commas: those were the first, round bridge.
SERVER = f"Hue/1.0 UPnP/1.0 IpBridge/{BRIDGE_API_VERSION}"
_ST_ROOT = "upnp:rootdevice"
_ST_BASIC = "urn:schemas-upnp-org:device:basic:1"


class SsdpResponder(asyncio.DatagramProtocol):
    """Answer SSDP M-SEARCH queries for the bridge and announce it periodically."""

    def __init__(
        self,
        host_ip: str,
        http_port: int,
        bridge_id: str,
        mac: str,
        port: int = SSDP_PORT,
    ) -> None:
        self._host_ip = host_ip
        self._port = port
        serial = mac.replace(":", "").lower()
        self._uuid = f"{BRIDGE_UDN_PREFIX}{serial}"  # same as in /description.xml
        self._location = f"http://{host_ip}:{http_port}/description.xml"
        self._bridge_id = bridge_id.upper()
        self._transport: asyncio.DatagramTransport | None = None
        self._notify_task: asyncio.Task | None = None

    # -- lifecycle ---------------------------------------------------------

    @property
    def is_running(self) -> bool:
        """True while the bridge is announced and answers searches."""
        return self._transport is not None

    async def async_start(self) -> bool:
        """Bind and start answering; False (logged) if the port can't be shared."""
        if self._transport is not None:
            return True
        loop = asyncio.get_running_loop()
        try:
            sock = self._make_socket()
        except OSError as err:
            _LOGGER.warning(
                "The bridge can't be announced over SSDP (UDP %d), "
                "so a TV that needs it may not find it: %s",
                self._port,
                err,
            )
            return False
        transport, _ = await loop.create_datagram_endpoint(lambda: self, sock=sock)
        self._transport = transport  # type: ignore[assignment]
        self._notify_task = loop.create_task(self._notify_loop())
        _LOGGER.info("SSDP: answering for %s on UDP %d", self._location, self._port)
        return True

    def async_stop(self, *, goodbye: bool = False) -> None:
        """Stop answering and announcing.

        With ``goodbye``, tell clients that the bridge left. Not for Home
        Assistant's shutdown: see ``HueBridgeDiscovery.async_withdraw``.
        """
        if goodbye:
            self._notify("ssdp:byebye")
        if self._notify_task is not None:
            self._notify_task.cancel()
            self._notify_task = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def _make_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, MULTICAST_TTL)
            sock.bind(("", self._port))
            try:
                mreq = socket.inet_aton(SSDP_ADDR) + socket.inet_aton(self._host_ip)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                sock.setsockopt(
                    socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self._host_ip)
                )
            except OSError as err:
                # Still answers queries sent to it directly, but TVs multicast
                _LOGGER.warning(
                    "SSDP: could not join the multicast group on %s, "
                    "so a TV's search may not be heard: %s",
                    self._host_ip,
                    err,
                )
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        return sock

    # -- protocol ----------------------------------------------------------

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        """Answer an M-SEARCH, whatever it searches for, as a real bridge does."""
        headers = _parse_msearch(data)
        if headers is None or ip_address(addr[0]).is_global:
            # Clients live on the LAN; an answer to a forged internet address
            # would make the bridge part of a reflection attack.
            return
        try:
            mx = max(0, int(headers.get("mx", "1")))
        except ValueError:
            mx = 1
        delay = random.uniform(0, min(mx, MAX_REPLY_DELAY))
        asyncio.get_running_loop().call_later(delay, self._respond, addr)

    def error_received(self, exc: Exception) -> None:
        """A datagram could not be sent, for example while the network is down."""
        _LOGGER.debug("SSDP: %s", exc)

    def _targets(self) -> list[tuple[str, str]]:
        """The (ST or NT, USN) pairs of a bridge, in a real one's order."""
        return [
            (_ST_ROOT, f"{self._uuid}::{_ST_ROOT}"),
            (self._uuid, self._uuid),
            (_ST_BASIC, self._uuid),
        ]

    def _respond(self, addr: tuple[str | Any, int]) -> None:
        if self._transport is None:
            return
        for st, usn in self._targets():
            self._transport.sendto(self._message("HTTP/1.1 200 OK", "EXT:", "ST", st, usn), addr)

    def _notify(self, nts: str) -> None:
        if self._transport is None:
            return
        for nt, usn in self._targets():
            self._transport.sendto(
                self._message("NOTIFY * HTTP/1.1", f"NTS: {nts}", "NT", nt, usn),
                (SSDP_ADDR, SSDP_PORT),
            )

    async def _notify_loop(self) -> None:
        while True:
            self._notify("ssdp:alive")
            await asyncio.sleep(NOTIFY_INTERVAL)

    def _message(self, first: str, second: str, kind: str, target: str, usn: str) -> bytes:
        lines = [
            first,
            f"HOST: {SSDP_ADDR}:{SSDP_PORT}",
            second,
            f"CACHE-CONTROL: max-age={MAX_AGE}",
            f"LOCATION: {self._location}",
            f"SERVER: {SERVER}",
            f"hue-bridgeid: {self._bridge_id}",
            f"{kind}: {target}",
            f"USN: {usn}",
        ]
        return ("\r\n".join(lines) + "\r\n\r\n").encode()


def _parse_msearch(data: bytes) -> dict[str, str] | None:
    """Headers of an ssdp:discover M-SEARCH (lower-case names), or None."""
    lines = data.decode("utf-8", errors="replace").split("\r\n")
    if not lines or not lines[0].upper().startswith("M-SEARCH * HTTP/1.1"):
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip().strip('"')
    if headers.get("man", "").lower() != "ssdp:discover":
        return None
    return headers
