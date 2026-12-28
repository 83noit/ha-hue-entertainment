"""Bridge lifecycle across a Home Assistant restart, on the HA test harness.

The TV falls back to its classic mode when the bridge misbehaves around a
restart, so the bridge answers as early as it can while Home Assistant starts,
and at shutdown it goes quiet the way a bridge losing power does: no error
answers and no mDNS goodbye.

Needs ``pytest-homeassistant-custom-component``; skipped under the plain nix shell.
"""

from __future__ import annotations

import socket
from unittest.mock import Mock, patch

import aiohttp
import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.const import (  # noqa: E402
    EVENT_HOMEASSISTANT_CLOSE,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import CoreState, HomeAssistant  # noqa: E402
from homeassistant.setup import async_setup_component  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.hue_entertainment.const import (  # noqa: E402
    CONF_API_PORT,
    CONF_BIND_IP,
    CONF_BRIDGE_ID,
    CONF_ENTERTAINMENT_PORT,
    CONF_HTTP_MODE,
    CONF_LIGHTS,
    DOMAIN,
    HTTP_MODE_HOMEASSISTANT,
)

BRIDGE_ID = "001788FFFE0AB1C2"
USER = "00112233445566778899aabbccddeeff"
CLIENTKEY = "00112233445566778899aabbccddeeff"

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture(autouse=True)
def _source_ip():
    with patch("custom_components.hue_entertainment.async_get_source_ip", return_value="127.0.0.1"):
        yield


@pytest.fixture
def zeroconf(mock_async_zeroconf):
    """HA's zeroconf mock, with the service registry the real Zeroconf has."""
    mock_async_zeroconf.zeroconf.registry = Mock()
    return mock_async_zeroconf


def _free_tcp_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tcp_port_is_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


async def _add_entry(hass: HomeAssistant, **data) -> MockConfigEntry:
    hass.states.async_set("light.a", "on", {"brightness": 200})
    base = {
        CONF_BRIDGE_ID: BRIDGE_ID,
        CONF_LIGHTS: ["light.a"],
        CONF_API_PORT: 0,
        CONF_ENTERTAINMENT_PORT: 0,
    }
    base.update(data)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=base, title="Hue Entertainment")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    entry.runtime_data.user_store.add(USER, CLIENTKEY, "tv")
    return entry


async def _ha_runs(hass: HomeAssistant) -> None:
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# Startup: answer at once, drive the lights once Home Assistant runs
# ---------------------------------------------------------------------------


async def test_hue_api_answers_on_hass_http_while_ha_starts(
    hass: HomeAssistant, hass_client_no_auth, zeroconf
) -> None:
    """No 404 or 503 for the TV between setup and Home Assistant running."""
    assert await async_setup_component(hass, "http", {})
    hass.set_state(CoreState.starting)
    entry = await _add_entry(hass, **{CONF_HTTP_MODE: HTTP_MODE_HOMEASSISTANT})

    client = await hass_client_no_auth()
    for path in ("/description.xml", f"/api/{USER}/groups/1", f"/api/{USER}/capabilities"):
        resp = await client.get(path)
        assert resp.status == 200, path
    zeroconf.async_register_service.assert_awaited_once()  # advertised already

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_session_started_while_ha_starts_is_held_until_it_runs(
    hass: HomeAssistant, zeroconf
) -> None:
    hass.set_state(CoreState.starting)
    entry = await _add_entry(hass)
    data = entry.runtime_data

    with (
        patch.object(data.engine, "async_snapshot_lights") as snapshot,
        patch.object(data.engine, "handle_frame") as handle_frame,
        patch.object(data.engine, "handle_light_command") as handle_light_command,
    ):
        await data.api_server._set_entertainment_active(True, USER)
        assert data.api_server.entertainment_active  # the TV is told it streams
        data.mailbox.put(b"HueStream frame")
        data.api_server._on_light_command(1, {"on": True})
        await hass.async_block_till_done()
        snapshot.assert_not_awaited()  # the lights are not touched yet
        handle_frame.assert_not_called()
        handle_light_command.assert_not_called()

        await _ha_runs(hass)
        snapshot.assert_awaited_once()  # the held session began
        data.mailbox.put(b"HueStream frame")
        await hass.async_block_till_done()
        handle_frame.assert_called_once()

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_session_ended_while_ha_starts_does_not_begin_later(
    hass: HomeAssistant, zeroconf
) -> None:
    hass.set_state(CoreState.starting)
    entry = await _add_entry(hass)
    data = entry.runtime_data

    await data.api_server._set_entertainment_active(True, USER)
    await data.api_server._set_entertainment_active(False, USER)
    with patch.object(data.engine, "async_snapshot_lights") as snapshot:
        await _ha_runs(hass)
    snapshot.assert_not_awaited()

    assert await hass.config_entries.async_unload(entry.entry_id)


# ---------------------------------------------------------------------------
# Shutdown: go quiet like a bridge losing power
# ---------------------------------------------------------------------------


async def test_shutdown_keeps_answering_until_close_and_sends_no_mdns_goodbye(
    hass: HomeAssistant, zeroconf
) -> None:
    http_port = _free_tcp_port()
    entry = await _add_entry(hass, **{CONF_API_PORT: http_port, CONF_BIND_IP: "127.0.0.1"})
    data = entry.runtime_data

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    # The mDNS record left the registry quietly: no goodbye from us, and none
    # from Home Assistant's zeroconf shutdown either, as it is no longer there
    zeroconf.zeroconf.registry.async_remove.assert_called_once()
    zeroconf.async_unregister_service.assert_not_awaited()
    # The API still answers normally, not with an error
    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"http://127.0.0.1:{http_port}/api/{USER}/groups/1",
            timeout=aiohttp.ClientTimeout(total=5),
        ) as resp:
            assert resp.status == 200
    # ...but a session start no longer reaches the lights
    await data.api_server._set_entertainment_active(True, USER)
    assert not data.engine.is_active

    hass.bus.async_fire(EVENT_HOMEASSISTANT_CLOSE)
    await hass.async_block_till_done()
    assert _tcp_port_is_free(http_port)


async def test_unload_still_says_goodbye(hass: HomeAssistant, zeroconf) -> None:
    """A reload or removal is not a power loss: the record is withdrawn openly."""
    entry = await _add_entry(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    zeroconf.async_unregister_service.assert_awaited_once()
    zeroconf.zeroconf.registry.async_remove.assert_not_called()


async def test_bridge_works_without_mdns(hass: HomeAssistant, zeroconf, caplog) -> None:
    """Another bridge with this id on the network, for one, takes the name."""
    zeroconf.async_register_service.side_effect = RuntimeError("name taken")
    entry = await _add_entry(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert "can't be announced" in caplog.text
    assert await hass.config_entries.async_unload(entry.entry_id)
    zeroconf.async_unregister_service.assert_not_called()
