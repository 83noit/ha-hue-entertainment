"""Hue Entertainment Bridge — entertainment mode for HA lights."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from dtls_psk import DTLSPSKServer, OpenSSLUnavailable, load_libssl
from homeassistant.components.network import async_get_source_ip
from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_CLOSE,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import (
    CoreState,
    Event,
    EventStateChangedData,
    HassJob,
    HomeAssistant,
    ServiceCall,
    callback,
)
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.network import get_url
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.network import is_loopback

from .config_flow import mac_from_bridge_id
from .const import (
    COLOR_SPACE_RGB,
    CONF_API_PORT,
    CONF_BIND_IP,
    CONF_BRIDGE_ID,
    CONF_ENTERTAINMENT_PORT,
    CONF_HTTP_MODE,
    CONF_INPUT,
    CONF_LIGHTS,
    CONF_SSDP,
    CONF_TV_HOST,
    CONF_TV_PASSWORD,
    CONF_TV_POSITIONS,
    CONF_TV_USERNAME,
    DEFAULT_API_PORT,
    DEFAULT_ENTERTAINMENT_PORT,
    DEFAULT_HTTP_MODE,
    DEFAULT_SSDP,
    DOMAIN,
    FRAME_TIMEOUT,
    FRAME_WATCHDOG_INTERVAL,
    INPUT_HUESTREAM,
    INPUT_JOINTSPACE,
    MAX_SETTLE_SECONDS,
    MAX_YIELD_SECONDS,
    SIGNAL_ENTERTAINMENT_CHANGED,
)
from .discovery import HueBridgeDiscovery
from .entertainment import EntertainmentEngine, FrameMailbox, LightMapping
from .ha_http import async_get_http_host, resolve_use_ha_http
from .history import EventHistory
from .hue_api import HueAPIServer
from .jointspace import JointSpaceClient, JointSpacePoller
from .light_test import TEST_FRAME_INTERVAL, TEST_SECONDS, picture_channels
from .ssdp import SsdpResponder
from .user_store import UserStore

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR]

# The "client" that owns the session of a light test
OWNER_LIGHT_TEST = "light test"

# Service names — see services.yaml for field schemas and docs/pause-release.md
# for the full contract these implement.
SERVICE_PAUSE = "pause"
SERVICE_RESUME = "resume"
SERVICE_RELEASE = "release"
ATTR_SECONDS = "seconds"
ATTR_SETTLE_SECONDS = "settle_seconds"

_SECONDS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_SECONDS, default=0): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=MAX_YIELD_SECONDS)
        ),
    }
)

# release() only: settle_seconds blocks the calling automation itself (a real
# asyncio.sleep before the service call returns), so it gets a much tighter
# cap than the seconds/MAX_YIELD_SECONDS grace period below — see
# entertainment.py's async_release docstring and const.MAX_SETTLE_SECONDS.
_RELEASE_SCHEMA = _SECONDS_SCHEMA.extend(
    {
        vol.Optional(ATTR_SETTLE_SECONDS, default=0): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=MAX_SETTLE_SECONDS)
        ),
    }
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _loaded_entries(hass: HomeAssistant) -> list[HueEntertainmentConfigEntry]:
    """The loaded bridge entries a service call fans out over.

    Raises ServiceValidationError when none is loaded (integration not set
    up, or mid-reload) so the caller's automation sees a clear error rather
    than a silent no-op.
    """
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_bridge_loaded")
    return entries


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the domain services (once per HA run, independent of entries).

    Services live here rather than in async_setup_entry so they exist for the
    whole lifetime of HA and never need unregister-on-last-unload bookkeeping
    (HA quality scale: "action-setup"). Each call fans out over whatever
    entries are loaded at that moment — in practice exactly one bridge.
    """

    async def _async_handle_pause(call: ServiceCall) -> None:
        for entry in _loaded_entries(hass):
            await entry.runtime_data.engine.async_pause(call.data[ATTR_SECONDS])

    async def _async_handle_resume(call: ServiceCall) -> None:
        for entry in _loaded_entries(hass):
            await entry.runtime_data.engine.async_resume()

    async def _async_handle_release(call: ServiceCall) -> None:
        for entry in _loaded_entries(hass):
            # Advisory: tell a compliant TV the stream is over (it notices on
            # its next poll and disconnects on its own). Independent of
            # engine.async_release()'s own guaranteed local suppression —
            # see docs/pause-release.md.
            entry.runtime_data.api_server.clear_entertainment()
            # A polled TV can't be told: the poller holds back instead
            if (poller := entry.runtime_data.poller) is not None:
                poller.release()
            await entry.runtime_data.engine.async_release(
                call.data[ATTR_SECONDS], call.data[ATTR_SETTLE_SECONDS]
            )

    hass.services.async_register(DOMAIN, SERVICE_PAUSE, _async_handle_pause, _SECONDS_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_RESUME, _async_handle_resume)
    hass.services.async_register(DOMAIN, SERVICE_RELEASE, _async_handle_release, _RELEASE_SCHEMA)
    return True


@dataclass
class HueEntertainmentData:
    """Runtime objects for one bridge (entry.runtime_data)."""

    bridge_id: str
    api_server: HueAPIServer
    dtls_server: DTLSPSKServer | None  # None for a JointSpace entry
    discovery: HueBridgeDiscovery
    ssdp: SsdpResponder | None  # None for a JointSpace entry; idle unless the option is on
    engine: EntertainmentEngine
    user_store: UserStore
    mailbox: FrameMailbox
    cancel_watchdog: Callable[[], None]
    history: EventHistory
    start_light_test: Callable[[], None]
    poller: JointSpacePoller | None = None
    poller_task: asyncio.Task | None = None

    async def async_stop_poller(self) -> None:
        task, self.poller_task = self.poller_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


type HueEntertainmentConfigEntry = ConfigEntry[HueEntertainmentData]


def entry_input(entry: ConfigEntry) -> str:
    """Which input feeds this entry's lights (entries from before the choice: HueStream)."""
    return str(entry.data.get(CONF_INPUT, INPUT_HUESTREAM))


def _option(entry: ConfigEntry, key: str) -> Any:
    return entry.options.get(key, entry.data.get(key))


async def async_setup_entry(hass: HomeAssistant, entry: HueEntertainmentConfigEntry) -> bool:
    """Set up Hue Entertainment Bridge from a config entry."""
    # A JointSpace entry asks the TV for its colours: it serves nothing, so
    # the bridge's servers, mDNS record and libssl stay out of it.
    bridge = entry_input(entry) != INPUT_JOINTSPACE

    if bridge:
        # Entertainment streaming needs OpenSSL 3's libssl. Fail permanently (no
        # retry: a missing library won't appear) with a readable reason.
        try:
            await hass.async_add_executor_job(load_libssl)
        except OpenSSLUnavailable as err:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="openssl_unavailable",
                translation_placeholders={"error": str(err)},
            ) from err

    light_entities: list[str] = entry.options.get(CONF_LIGHTS, entry.data.get(CONF_LIGHTS, []))

    bridge_id: str = entry.data[CONF_BRIDGE_ID]
    mac = mac_from_bridge_id(bridge_id)

    # If a bind IP is explicitly configured, use it directly — no need to probe.
    bind_ip: str | None = entry.options.get(CONF_BIND_IP) or entry.data.get(CONF_BIND_IP)
    if bind_ip:
        host_ip = bind_ip
    else:
        host_ip = await _async_get_host_ip(hass)

    # Resolve port config (options take precedence over data, data over defaults)
    ent_port = entry.options.get(
        CONF_ENTERTAINMENT_PORT,
        entry.data.get(CONF_ENTERTAINMENT_PORT, DEFAULT_ENTERTAINMENT_PORT),
    )
    http_mode = entry.options.get(CONF_HTTP_MODE, entry.data.get(CONF_HTTP_MODE, DEFAULT_HTTP_MODE))
    use_ha_http = resolve_use_ha_http(hass, http_mode)
    if use_ha_http:
        http_port = hass.http.server_port
        http_host = async_get_http_host(hass)
        if hass.http.ssl_certificate is not None or http_port != 80:
            # Explicit "homeassistant" mode on a setup the TV can't reach: Hue
            # clients only ever try plain HTTP on port 80.
            _LOGGER.warning(
                "Hue API is served by Home Assistant on %s:%d, but Hue clients expect plain HTTP "
                "on port 80 — set Home Assistant's HTTP server port to 80 without a certificate, "
                "or switch the 'Hue API server' option back to Automatic",
                "https" if hass.http.ssl_certificate else "http",
                http_port,
            )
    else:
        http_port = entry.options.get(
            CONF_API_PORT, entry.data.get(CONF_API_PORT, DEFAULT_API_PORT)
        )
        http_host = None

    # Light mappings keyed by 1-based v1 light id; the engine resolves v2
    # frames' 0-based channel ids by position in this list.
    mappings = [
        LightMapping(channel_id=i + 1, entity_id=entity_id)
        for i, entity_id in enumerate(light_entities)
    ]

    history = EventHistory()
    engine = EntertainmentEngine(
        hass,
        mappings,
        notify=lambda: async_dispatcher_send(hass, SIGNAL_ENTERTAINMENT_CHANGED),
        history=history,
    )

    @callback
    def _on_light_state(event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        engine.handle_light_state(
            event.data["entity_id"], old.state if old else None, new.state if new else None
        )

    entry.async_on_unload(async_track_state_change_event(hass, light_entities, _on_light_state))

    # HA-idiomatic persistent user store
    ha_store: Store[dict[str, dict]] = Store(hass, version=1, key=f"{DOMAIN}.users")
    user_store = UserStore(ha_store=ha_store)
    await user_store.async_load()

    # Import users paired during the config flow's pairing step (one-time on first start)
    initial_users: dict = entry.data.get("initial_users", {})
    for username, info in initial_users.items():
        if user_store.get_psk(username) is None:
            user_store.add(username, info["clientkey"], info.get("devicetype", "unknown"))
    if initial_users:
        await user_store.async_save()

    # API server (HTTP only — TV never uses HTTPS)
    api_server = HueAPIServer(
        bridge_id=bridge_id,
        mac=mac,
        host_ip=host_ip,
        http_port=http_port,
        channel_count=len(light_entities),
        light_entities=light_entities,
        user_store=user_store,
        bind_ip=bind_ip,
        http_host=http_host,
    )

    # The bridge answers from setup on, while Home Assistant may still be
    # starting, so the TV never finds the Hue routes missing (a likely cause
    # of its falling back to classic mode until it is rebooted). The lights
    # are only driven once Home Assistant runs (their integrations may not be
    # up before); a session the TV starts before that is held and begins then.
    lights_ready = hass.state is CoreState.running
    held_session_owner: str | None = None

    def _on_frame(frame: bytes) -> None:
        if lights_ready:
            engine.handle_frame(frame)

    def _on_light_command(light_id: int, body: dict[str, Any]) -> None:
        if lights_ready:
            engine.handle_light_command(light_id, body)

    # DTLS server — always listening; TV may probe before the REST "start" action
    def psk_lookup(identity: str) -> bytes | None:
        hex_key = api_server.get_user_psk(identity)
        if hex_key is None:
            return None
        return bytes.fromhex(hex_key)

    # The DTLS server is the dtls-psk package: it logs under the dtls_psk logger
    # (enable separately for handshake-level debug).
    # The server delivers frames on the event loop. They go through a
    # single-slot mailbox (freshest wins), so that of a burst of frames only
    # the last one is parsed.
    mailbox = FrameMailbox(hass.loop, _on_frame)

    @callback
    def _on_dtls_session_end(reason: str) -> None:
        # A client that closes its stream cleanly is done: end the session now
        # (as a real bridge does) instead of waiting for the frame watchdog.
        if reason == "closed" and engine.is_active:
            entry.async_create_background_task(
                hass, _on_entertainment_stop("stream closed"), name=f"{DOMAIN}_dtls_closed"
            )

    dtls_server = (
        DTLSPSKServer(
            host=bind_ip or "0.0.0.0",
            port=ent_port,
            psk_callback=psk_lookup,
            frame_callback=mailbox.put,
            read_timeout=FRAME_TIMEOUT,
            session_end_callback=_on_dtls_session_end,
        )
        if bridge
        else None
    )

    # mDNS discovery — use HA's shared zeroconf instance
    async_zc = await async_get_async_instance(hass)
    discovery = HueBridgeDiscovery(
        bridge_id=bridge_id,
        host_ip=host_ip,
        port=http_port,
        async_zeroconf=async_zc,
    )
    ssdp = SsdpResponder(host_ip, http_port, bridge_id, mac) if bridge else None

    watchdog_task: asyncio.Task | None = None
    session_owner: str | None = None

    def _cancel_watchdog() -> None:
        nonlocal watchdog_task
        if watchdog_task is not None and not watchdog_task.done():
            watchdog_task.cancel()
        watchdog_task = None

    async def _async_stop_entertainment_session(reason: str) -> None:
        """Tear down a session: clear the API-side flags and restore lights.

        Shared by every path that can end a session — the API-driven stop
        (`_on_entertainment_stop`), the watchdog timeout, and (indirectly, via
        `engine.async_restore_lights` itself) a release's forced teardown —
        so they can never diverge. `engine.async_restore_lights()` flips
        `engine.is_active` and notifies listeners (e.g. the sensors)
        immediately, before attempting the bounded, best-effort light
        restore.
        """
        nonlocal session_owner
        session_owner = None
        api_server.clear_entertainment()
        # End the DTLS session too, so the server is free for the next client
        # right away instead of sitting in the old read loop until it idles out.
        if dtls_server is not None:
            dtls_server.abort_session()
        await engine.async_restore_lights(reason)

    async def _frame_watchdog() -> None:
        try:
            while engine.is_active:
                await asyncio.sleep(FRAME_WATCHDOG_INTERVAL)
                if not engine.is_active:
                    break
                # No `break` after a teardown: a session that starts while the
                # teardown is still restoring the lights finds this task not
                # done() and doesn't arm its own watchdog, so keep watching
                # (the loop ends by itself if nothing started).
                if engine.release_forcing:
                    # release() grace period over and the TV didn't comply:
                    # tear down now rather than after a full FRAME_TIMEOUT.
                    _LOGGER.info("Release grace period over, ending the session")
                    await _async_stop_entertainment_session("released")
                    continue
                elapsed = time.monotonic() - engine.last_frame_time
                if elapsed > FRAME_TIMEOUT:
                    _LOGGER.warning(
                        "No entertainment frames for %.1f seconds, auto-stopping", elapsed
                    )
                    await _async_stop_entertainment_session("no more colours")
        except asyncio.CancelledError:
            pass

    async def _on_entertainment_start(username: str) -> None:
        nonlocal watchdog_task, session_owner, held_session_owner
        if not lights_ready:
            held_session_owner = username
            _LOGGER.info(
                "Entertainment started by %s… before Home Assistant is running; "
                "the lights follow once it is",
                username[:6],
            )
            return
        _LOGGER.info("Entertainment started by %s…", username[:6])
        if engine.is_active and session_owner not in (None, username):
            # Another client takes over: drop the previous client's stream so
            # the newcomer's DTLS handshake isn't stuck behind it. The room's
            # "before" snapshot stays; listeners learn the new owner.
            if dtls_server is not None:
                dtls_server.abort_session()
            engine.forget_colours()
            history.add("session taken over by another client")
            async_dispatcher_send(hass, SIGNAL_ENTERTAINMENT_CHANGED)
        session_owner = username
        await engine.async_snapshot_lights()
        if watchdog_task is None or watchdog_task.done():
            # Owned by the entry: cancelled automatically on unload
            watchdog_task = entry.async_create_background_task(
                hass, _frame_watchdog(), name=f"{DOMAIN}_frame_watchdog"
            )

    async def _on_entertainment_stop(reason: str = "stop request") -> None:
        nonlocal held_session_owner
        held_session_owner = None
        _cancel_watchdog()
        await _async_stop_entertainment_session(reason)

    async def _light_test() -> None:
        """A short session showing a test picture. The TV may take it over."""
        await _on_entertainment_start(OWNER_LIGHT_TEST)
        positions: dict[str, Any] = _option(entry, CONF_TV_POSITIONS) or {}
        channels = picture_channels(
            len(light_entities),
            None if bridge else [positions.get(entity_id) for entity_id in light_entities],
        )
        end = time.monotonic() + TEST_SECONDS
        while engine.is_active and session_owner == OWNER_LIGHT_TEST:
            if time.monotonic() >= end:
                await _on_entertainment_stop("end of the light test")
                return
            engine.handle_channels(channels, COLOR_SPACE_RGB)
            await asyncio.sleep(TEST_FRAME_INTERVAL)

    @callback
    def _start_light_test() -> None:
        if not lights_ready or engine.status != "idle":
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="lights_in_use")
        history.add("light test")
        entry.async_create_background_task(hass, _light_test(), name=f"{DOMAIN}_light_test")

    api_server.set_entertainment_callbacks(_on_entertainment_start, _on_entertainment_stop)
    # TV "classic" mode (no DTLS stream): per-light REST commands follow the
    # same Zigbee-paced drain loop.
    api_server.set_light_command_callback(_on_light_command)

    # Runtime objects for the platforms, the options flow and diagnostics
    entry.runtime_data = HueEntertainmentData(
        bridge_id=bridge_id,
        api_server=api_server,
        dtls_server=dtls_server,
        discovery=discovery,
        ssdp=ssdp,
        engine=engine,
        user_store=user_store,
        mailbox=mailbox,
        cancel_watchdog=_cancel_watchdog,
        history=history,
        start_light_test=_start_light_test,
    )

    if not bridge:
        # Experimental: Ambilight colours polled from the TV. The poller runs
        # sessions through the same start/stop paths as the Hue API.
        entry.runtime_data.poller = JointSpacePoller(
            JointSpaceClient(
                _option(entry, CONF_TV_HOST),
                _option(entry, CONF_TV_USERNAME),
                _option(entry, CONF_TV_PASSWORD),
            ),
            light_entities,
            _option(entry, CONF_TV_POSITIONS) or {},
            handle_channels=engine.handle_channels,
            start_session=lambda: _on_entertainment_start(INPUT_JOINTSPACE),
            stop_session=lambda: _on_entertainment_stop("picture black"),
            # A light test is not the TV's session: the poller neither adds
            # its colours to it nor ends it, but may take it over.
            is_active=lambda: engine.is_active and session_owner != OWNER_LIGHT_TEST,
            history=history,
        )

    def _start_poller() -> None:
        data = entry.runtime_data
        if data.poller is not None:
            data.poller_task = entry.async_create_background_task(
                hass, data.poller.run(), name=f"{DOMAIN}_jointspace_poller"
            )

    async def _async_start_bridge(dtls_server: DTLSPSKServer) -> None:
        """Start the Hue API, the DTLS server and the announcements."""
        try:
            await api_server.async_start()
            await dtls_server.async_start()
        except (OSError, RuntimeError) as err:
            # Whichever of the two failed, neither stays up: a listener left
            # behind would hold its port against the next attempt.
            await dtls_server.async_stop()
            await api_server.async_stop()
            if isinstance(err, OSError):
                # Port in use (typically :80) or bind IP not on this host:
                # that can change, so Home Assistant retries.
                raise ConfigEntryNotReady(
                    f"Cannot bind Hue bridge ports (http={http_port}, dtls={ent_port}): {err}"
                ) from err
            # The DTLS server could not be configured (OpenSSL refused its
            # settings). Trying again would fail the same way: no retry.
            raise ConfigEntryError(
                f"Cannot start the Hue bridge servers (DTLS on :{ent_port}): {err}"
            ) from err
        try:
            await discovery.async_start()
        except Exception as err:  # noqa: BLE001
            # A TV that is paired already may well find the bridge without it
            _LOGGER.warning(
                "The bridge can't be announced on the network (mDNS), "
                "so a TV may not find it: %s: %s",
                type(err).__name__,
                err,
            )
        if ssdp is not None and entry.options.get(
            CONF_SSDP, entry.data.get(CONF_SSDP, DEFAULT_SSDP)
        ):
            await ssdp.async_start()
        _LOGGER.info(
            "Hue Entertainment Bridge started: bridge_id=%s, http=%s:%d, dtls=:%d, lights=%d, users=%d",
            bridge_id,
            "hass" if use_ha_http else "standalone",
            http_port,
            ent_port,
            len(light_entities),
            len(user_store.users),
        )

    async def _async_on_running(_event: Event | None = None) -> None:
        """Home Assistant runs: the lights can be driven."""
        nonlocal lights_ready, held_session_owner
        lights_ready = True
        if dtls_server is None:
            _start_poller()
            _LOGGER.info(
                "Hue Entertainment started on the JointSpace input (experimental): tv=%s, lights=%d",
                _option(entry, CONF_TV_HOST),
                len(light_entities),
            )
            return
        owner, held_session_owner = held_session_owner, None
        if (
            owner is not None
            and api_server.entertainment_active
            and api_server.entertainment_owner == owner
        ):
            await _on_entertainment_start(owner)

    if dtls_server is not None:
        # Right away, even while Home Assistant starts (see lights_ready).
        await _async_start_bridge(dtls_server)

    async def _async_restore_before_stop() -> None:
        """Put the lights back while the light integrations are still running.

        A shutdown job: Home Assistant runs these before it fires the stop
        event. On that event the light integrations go down too (ZHA's radio
        is gone within a fraction of a second), so a restore started from
        the stop listener below comes too late. The servers stay up until
        that listener runs; the engine, once shut down, ignores what they
        still deliver, and a session start from the TV or the poller.
        """
        _cancel_watchdog()
        await entry.runtime_data.async_stop_poller()
        await engine.async_shutdown()

    entry.async_on_unload(hass.async_add_shutdown_job(HassJob(_async_restore_before_stop)))

    async def _async_stop(event: Event) -> None:
        """On HA shutdown: stop announcing the bridge, quietly, and shut the engine down.

        The lights were put back by the shutdown job above. If that job did
        not run or was cut short, the engine's shutdown here still tries,
        for what it is worth by then. The servers stay up until the close
        event, so to the TV Home Assistant's shutdown looks like a bridge
        losing power: no error answers and no goodbye, only silence.
        The engine, shut down, ignores what they still deliver.
        """
        _cancel_watchdog()
        await entry.runtime_data.async_stop_poller()
        discovery.async_withdraw()
        if ssdp is not None:
            ssdp.async_stop()
        await engine.async_shutdown()

    async def _async_close(event: Event) -> None:
        """Last stage of HA shutdown: stop the servers."""
        if dtls_server is not None:
            await dtls_server.async_stop()
        await api_server.async_stop()
        _LOGGER.info("Hue Entertainment Bridge stopped")

    if hass.state is CoreState.running:
        await _async_on_running()
    else:
        unsub_started = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _async_on_running)

        def _cancel_on_running() -> None:
            # A fired one-shot listener has already removed itself; removing it
            # again makes HA log "Unable to remove unknown job listener".
            if hass.state is not CoreState.running:
                unsub_started()

        entry.async_on_unload(_cancel_on_running)

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, _async_close))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Options (lights, bind IP) are resolved once above — reload to apply changes
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    return True


async def _async_update_listener(hass: HomeAssistant, entry: HueEntertainmentConfigEntry) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: HueEntertainmentConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    data = entry.runtime_data
    data.cancel_watchdog()
    # Same order as HA shutdown: stop the inputs first so no frame re-dirties a
    # slot while the lights are being restored.
    await data.async_stop_poller()
    if data.dtls_server is not None:
        await data.dtls_server.async_stop()
    await data.api_server.async_stop()
    await data.discovery.async_stop()
    if data.ssdp is not None:
        data.ssdp.async_stop(goodbye=True)
    await data.engine.async_shutdown()
    return unload_ok


async def _async_get_host_ip(hass: HomeAssistant) -> str:
    """IP to advertise to the TV: HA's internal URL host if it is an IP, else the source IP."""
    try:
        host = urlparse(get_url(hass, prefer_external=False)).hostname
        if host and _is_ip(host) and not is_loopback(ipaddress.ip_address(host)):
            return host
    except Exception:  # noqa: BLE001
        _LOGGER.debug("No usable internal URL; using HA's source IP")
    return await async_get_source_ip(hass)


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True
