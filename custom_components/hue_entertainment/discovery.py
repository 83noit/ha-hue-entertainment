"""mDNS advertisement for the Hue Entertainment Bridge."""

from __future__ import annotations

import logging
import socket

from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from .const import BRIDGE_MODEL_ID

_LOGGER = logging.getLogger(__name__)


class HueBridgeDiscovery:
    """Advertise the bridge via mDNS (_hue._tcp.local)."""

    def __init__(
        self,
        bridge_id: str,
        host_ip: str,
        port: int,
        async_zeroconf: AsyncZeroconf,
    ) -> None:
        self._bridge_id = bridge_id
        self._host_ip = host_ip
        self._port = port
        self._zeroconf = async_zeroconf  # HA's shared instance — never closed here
        self._service_info: AsyncServiceInfo | None = None

    async def async_start(self) -> None:
        """Register the mDNS service."""
        last6 = self._bridge_id[-6:].upper()
        service_name = f"Philips Hue - {last6}._hue._tcp.local."

        self._service_info = AsyncServiceInfo(
            type_="_hue._tcp.local.",
            name=service_name,
            addresses=[socket.inet_aton(self._host_ip)],
            port=self._port,
            properties={
                "bridgeid": self._bridge_id.upper(),
                "modelid": BRIDGE_MODEL_ID,
            },
            server=f"philips-hue-{last6.lower()}.local.",
        )

        try:
            await self._zeroconf.async_register_service(self._service_info)
        except Exception:
            self._service_info = None  # nothing to unregister later
            raise
        _LOGGER.info(
            "mDNS: advertising %s at %s:%d",
            service_name,
            self._host_ip,
            self._port,
        )

    def async_withdraw(self) -> None:
        """Stop answering for the service without announcing that it left.

        For Home Assistant's shutdown. A bridge that loses power sends no
        goodbye, and clients keep it in their cache until the records expire;
        a goodbye tells them it is gone at once, and the TV is seen to give up
        on entertainment after an outage. Home Assistant's own zeroconf
        shutdown sends goodbyes for every service still registered, so the
        service has to be out of the registry before that.
        """
        if self._service_info:
            self._zeroconf.zeroconf.registry.async_remove(self._service_info)
            self._service_info = None
            _LOGGER.debug("mDNS: service withdrawn without a goodbye")

    async def async_stop(self) -> None:
        """Unregister the mDNS service, announcing that it left."""
        if self._service_info:
            await self._zeroconf.async_unregister_service(self._service_info)
            self._service_info = None
            _LOGGER.info("mDNS: service unregistered")
