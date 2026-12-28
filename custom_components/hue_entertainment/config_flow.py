"""Config flow for Hue Entertainment Bridge."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import uuid

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.network import async_get_source_ip
from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import (
    CONF_BIND_IP,
    CONF_BRIDGE_ID,
    CONF_HTTP_MODE,
    CONF_INPUT,
    CONF_LIGHTS,
    CONF_PAIR_NOW,
    CONF_SSDP,
    DEFAULT_API_PORT,
    DEFAULT_HTTP_MODE,
    DEFAULT_SSDP,
    DOMAIN,
    HTTP_MODE_AUTO,
    HTTP_MODE_HOMEASSISTANT,
    HTTP_MODE_STANDALONE,
    INPUT_HUESTREAM,
    INPUT_JOINTSPACE,
    LINK_BUTTON_TIMEOUT,
)
from .discovery import HueBridgeDiscovery
from .ha_http import async_get_http_host, resolve_use_ha_http
from .hue_api import HueAPIServer
from .ssdp import SsdpResponder
from .tv_flow import TVFlowMixin
from .user_store import UserStore

PAIRING_TIMEOUT = LINK_BUTTON_TIMEOUT

_LOGGER = logging.getLogger(__name__)


def _is_ipv4(value: str) -> bool:
    """True for a well-formed dotted-quad IPv4 address."""
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return True


async def _wait_for_pairing(user_store: UserStore, pairings_before: int, timeout: float) -> bool:
    """Poll user_store until a client pairs or timeout. Returns True if paired.

    Counts pairings rather than users: a TV that was reset pairs again under
    the same devicetype and gets its old credentials back, so no user is new.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if user_store.pairings > pairings_before:
            return True
        await asyncio.sleep(0.5)
    return False


async def _announce_and_wait_for_pairing(
    ssdp: SsdpResponder, user_store: UserStore, pairings_before: int, timeout: float
) -> bool:
    """``_wait_for_pairing``, with the bridge announced over SSDP meanwhile."""
    if ssdp.is_running:
        return await _wait_for_pairing(user_store, pairings_before, timeout)
    try:
        await ssdp.async_start()
        return await _wait_for_pairing(user_store, pairings_before, timeout)
    finally:
        # No goodbye: the bridge stays, and the saved entry announces it again
        ssdp.async_stop()


def new_bridge_id() -> str:
    """A random EUI-64 bridge id (MAC with FFFE inserted), e.g. ``3A1B2CFFFE4D5E6F``.

    The first octet's multicast bit is cleared: a MAC with it set isn't a
    valid unicast address, and strict clients may reject the bridge.
    """
    raw = bytearray(uuid.uuid4().bytes[:6])
    raw[0] &= 0xFE
    mac = raw.hex().upper()
    return mac[:6] + "FFFE" + mac[6:]


def mac_from_bridge_id(bridge_id: str) -> str:
    """Derive a colon-separated MAC from a 16-char Hue bridge ID."""
    # Positional, not replace("FFFE", ""): the MAC itself may contain FFFE
    hex12 = (bridge_id[:6] + bridge_id[10:16]).lower()
    return ":".join(hex12[i : i + 2] for i in range(0, 12, 2))


class HueEntertainmentConfigFlow(TVFlowMixin, config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow for Hue Entertainment Bridge."""

    VERSION = 1

    def __init__(self) -> None:
        self._lights: list[str] = []
        self._bridge_id = ""
        self._ssdp = DEFAULT_SSDP
        self._paired = False
        self._pairing_task: asyncio.Task | None = None
        self._temp_api: HueAPIServer | None = None
        self._temp_discovery: HueBridgeDiscovery | None = None
        self._temp_user_store: UserStore | None = None

    async def _cleanup_temp_servers(self) -> None:
        """Stop temporary API/discovery servers started during pairing."""
        if self._temp_api:
            await self._temp_api.async_stop()
            self._temp_api = None
        if self._temp_discovery:
            await self._temp_discovery.async_stop()
            self._temp_discovery = None
        if self._pairing_task and not self._pairing_task.done():
            self._pairing_task.cancel()
            self._pairing_task = None

    @staticmethod
    @config_entries.callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> OptionsFlowHandler:
        return OptionsFlowHandler()

    async def async_step_user(self, user_input=None):
        """Step 1: select lights."""
        if user_input is not None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            self._lights = user_input[CONF_LIGHTS]
            self._bridge_id = new_bridge_id()
            if user_input.get(CONF_INPUT) == INPUT_JOINTSPACE:
                self._tv_lights = self._lights
                return await self.async_step_tv()
            return await self.async_step_pre_pairing()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LIGHTS): EntitySelector(
                        EntitySelectorConfig(domain="light", multiple=True)
                    ),
                    vol.Optional(CONF_INPUT, default=INPUT_HUESTREAM): SelectSelector(
                        SelectSelectorConfig(
                            options=[INPUT_HUESTREAM, INPUT_JOINTSPACE],
                            translation_key=CONF_INPUT,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    def _tv_finish(self, settings):
        """JointSpace input configured: the entry needs no bridge pairing."""
        return self.async_create_entry(
            title="Hue Entertainment Bridge",
            data={CONF_INPUT: INPUT_JOINTSPACE, CONF_BRIDGE_ID: self._bridge_id, **settings},
        )

    async def async_step_pre_pairing(self, user_input=None):
        """Step 2: inform the user about the pairing step before starting it."""
        if user_input is not None:
            self._ssdp = user_input.get(CONF_SSDP, DEFAULT_SSDP)
            return await self.async_step_pairing()
        return self.async_show_form(
            step_id="pre_pairing",
            data_schema=vol.Schema(
                {vol.Optional(CONF_SSDP, default=DEFAULT_SSDP): BooleanSelector()}
            ),
        )

    async def async_step_pairing(self, user_input=None):
        """Step 3: start a temporary bridge and wait for the TV to pair."""
        if self._pairing_task is None:
            host_ip = await async_get_source_ip(self.hass)
            use_ha_http = resolve_use_ha_http(self.hass, DEFAULT_HTTP_MODE)
            http_port = self.hass.http.server_port if use_ha_http else DEFAULT_API_PORT
            self._temp_user_store = UserStore()
            self._temp_api = HueAPIServer(
                bridge_id=self._bridge_id,
                mac=mac_from_bridge_id(self._bridge_id),
                host_ip=host_ip,
                http_port=http_port,
                channel_count=len(self._lights),
                light_entities=self._lights,
                user_store=self._temp_user_store,
                http_host=async_get_http_host(self.hass) if use_ha_http else None,
            )
            try:
                await self._temp_api.async_start()
            except OSError:
                _LOGGER.warning(
                    "Port %d is in use; cannot open the pairing window", DEFAULT_API_PORT
                )
                await self._cleanup_temp_servers()
                return self.async_abort(reason="port_in_use")
            self._temp_api.set_link_button(True)

            async_zc = await async_get_async_instance(self.hass)
            self._temp_discovery = HueBridgeDiscovery(
                bridge_id=self._bridge_id,
                host_ip=host_ip,
                port=http_port,
                async_zeroconf=async_zc,
            )
            await self._temp_discovery.async_start()

            if self._ssdp:
                ssdp = SsdpResponder(
                    host_ip, http_port, self._bridge_id, mac_from_bridge_id(self._bridge_id)
                )
                wait = _announce_and_wait_for_pairing(
                    ssdp, self._temp_user_store, 0, PAIRING_TIMEOUT
                )
            else:
                wait = _wait_for_pairing(self._temp_user_store, 0, PAIRING_TIMEOUT)
            self._pairing_task = self.hass.async_create_task(wait)

        if not self._pairing_task.done():
            return self.async_show_progress(
                step_id="pairing",
                progress_action="waiting_for_tv",
                progress_task=self._pairing_task,
            )

        try:
            self._paired = self._pairing_task.result()
        except Exception:  # noqa: BLE001
            self._paired = False

        await self._cleanup_temp_servers()

        return self.async_show_progress_done(
            next_step_id="paired" if self._paired else "not_paired"
        )

    async def async_step_paired(self, user_input=None):
        """TV paired — create the entry immediately."""
        return self._create_entry()

    async def async_step_not_paired(self, user_input=None):
        """Pairing timed out — acknowledge then create the entry."""
        if user_input is not None:
            return self._create_entry()
        return self.async_show_form(step_id="not_paired", data_schema=vol.Schema({}))

    def _create_entry(self):
        initial_users = dict(self._temp_user_store.users) if self._temp_user_store else {}
        return self.async_create_entry(
            title="Hue Entertainment Bridge",
            data={
                CONF_LIGHTS: self._lights,
                CONF_BRIDGE_ID: self._bridge_id,
                CONF_SSDP: self._ssdp,
                "initial_users": initial_users,
            },
        )


class OptionsFlowHandler(TVFlowMixin, config_entries.OptionsFlow):
    """Handle options for Hue Entertainment Bridge."""

    def __init__(self) -> None:
        super().__init__()
        self._lights: list[str] = []
        self._bind_ip: str | None = None
        self._http_mode: str = DEFAULT_HTTP_MODE
        self._ssdp = DEFAULT_SSDP
        self._paired = False
        self._pairing_task: asyncio.Task | None = None

    async def async_step_init(self, user_input=None):
        """Show lights selection and optional re-pair toggle."""
        if self.config_entry.data.get(CONF_INPUT) == INPUT_JOINTSPACE:
            self._tv_edit_lights = True
            return await self.async_step_tv()
        errors: dict[str, str] = {}
        if user_input is not None:
            self._lights = user_input[CONF_LIGHTS]
            self._http_mode = user_input.get(CONF_HTTP_MODE, DEFAULT_HTTP_MODE)
            self._ssdp = user_input.get(CONF_SSDP, DEFAULT_SSDP)
            raw_ip = (user_input.get(CONF_BIND_IP) or "").strip()
            if raw_ip and not _is_ipv4(raw_ip):
                errors[CONF_BIND_IP] = "invalid_ip"
            else:
                self._bind_ip = raw_ip or None
                if user_input.get(CONF_PAIR_NOW, False):
                    return await self.async_step_pairing()
                return self.async_create_entry(title="", data=self._options())

        current_lights = self.config_entry.options.get(
            CONF_LIGHTS, self.config_entry.data.get(CONF_LIGHTS, [])
        )
        current_bind_ip = (
            self.config_entry.options.get(
                CONF_BIND_IP, self.config_entry.data.get(CONF_BIND_IP, "")
            )
            or ""
        )
        current_mode = self.config_entry.options.get(
            CONF_HTTP_MODE, self.config_entry.data.get(CONF_HTTP_MODE, DEFAULT_HTTP_MODE)
        )
        current_ssdp = self.config_entry.options.get(
            CONF_SSDP, self.config_entry.data.get(CONF_SSDP, DEFAULT_SSDP)
        )
        if user_input is not None:
            # Re-show what the user typed
            current_lights = user_input[CONF_LIGHTS]
            current_bind_ip = user_input.get(CONF_BIND_IP, "")
            current_mode = user_input.get(CONF_HTTP_MODE, current_mode)
            current_ssdp = user_input.get(CONF_SSDP, current_ssdp)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LIGHTS, default=current_lights): EntitySelector(
                        EntitySelectorConfig(domain="light", multiple=True)
                    ),
                    vol.Optional(CONF_PAIR_NOW, default=False): BooleanSelector(),
                    # Plain selector: validators inside the schema can't be
                    # serialised for the frontend (voluptuous_serialize)
                    vol.Optional(CONF_BIND_IP, default=current_bind_ip): TextSelector(),
                    vol.Optional(CONF_HTTP_MODE, default=current_mode): SelectSelector(
                        SelectSelectorConfig(
                            options=[HTTP_MODE_AUTO, HTTP_MODE_STANDALONE, HTTP_MODE_HOMEASSISTANT],
                            translation_key=CONF_HTTP_MODE,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_SSDP, default=current_ssdp): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    def _tv_current(self):
        return {**self.config_entry.data, **self.config_entry.options}

    def _tv_finish(self, settings):
        return self.async_create_entry(title="", data=settings)

    def _options(self) -> dict:
        return {
            CONF_LIGHTS: self._lights,
            CONF_BIND_IP: self._bind_ip,
            CONF_HTTP_MODE: self._http_mode,
            CONF_SSDP: self._ssdp,
        }

    async def async_step_pairing(self, user_input=None):
        """Open the link button and wait for the TV to pair."""
        if self._pairing_task is None:
            runtime = self.config_entry.runtime_data
            api_server: HueAPIServer = runtime.api_server
            user_store: UserStore = runtime.user_store
            pairings_before = user_store.pairings
            api_server.set_link_button(True)
            if self._ssdp and runtime.ssdp is not None:
                # Switched on in this form: not announced yet, the entry only
                # reloads once the flow is done
                wait = _announce_and_wait_for_pairing(
                    runtime.ssdp, user_store, pairings_before, PAIRING_TIMEOUT
                )
            else:
                wait = _wait_for_pairing(user_store, pairings_before, PAIRING_TIMEOUT)
            self._pairing_task = self.hass.async_create_task(wait)

        if not self._pairing_task.done():
            return self.async_show_progress(
                step_id="pairing",
                progress_action="waiting_for_tv",
                progress_task=self._pairing_task,
            )

        try:
            self._paired = self._pairing_task.result()
        except Exception:  # noqa: BLE001
            self._paired = False

        return self.async_show_progress_done(
            next_step_id="paired" if self._paired else "not_paired"
        )

    async def async_step_paired(self, user_input=None):
        """TV paired — save options immediately."""
        return self.async_create_entry(title="", data=self._options())

    async def async_step_not_paired(self, user_input=None):
        """Pairing timed out — acknowledge then save options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=self._options())
        return self.async_show_form(step_id="not_paired", data_schema=vol.Schema({}))
