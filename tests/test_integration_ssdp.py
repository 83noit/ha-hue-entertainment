"""The SSDP option on the HA test harness: setup, shutdown and pairing.

The responder itself is tested in test_ssdp.py; here it never opens a socket.
Needs ``pytest-homeassistant``; skipped under the plain nix shell.
"""

from __future__ import annotations

import asyncio
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.const import EVENT_HOMEASSISTANT_STOP  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.setup import async_setup_component  # noqa: E402
from pytest_homeassistant.common import MockConfigEntry  # noqa: E402

from custom_components.hue_entertainment.const import (  # noqa: E402
    CONF_API_PORT,
    CONF_BRIDGE_ID,
    CONF_ENTERTAINMENT_PORT,
    CONF_LIGHTS,
    CONF_PAIR_NOW,
    CONF_SSDP,
    DOMAIN,
)
from custom_components.hue_entertainment.ssdp import SsdpResponder  # noqa: E402

LIGHTS = ["light.a", "light.b"]

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "mock_async_zeroconf")


@pytest.fixture(autouse=True)
def _network(mock_async_zeroconf):
    mock_async_zeroconf.zeroconf.registry = Mock()
    base = "custom_components.hue_entertainment"
    with (
        patch(f"{base}.async_get_source_ip", return_value="127.0.0.1"),
        patch(f"{base}.config_flow.async_get_source_ip", return_value="127.0.0.1"),
    ):
        yield


@pytest.fixture(autouse=True)
def ssdp_log():
    """What the responders did, in order: "start", "stop" or "goodbye"."""
    log: list[str] = []

    async def start(self) -> bool:
        self._transport = Mock()
        log.append("start")
        return True

    def stop(self, *, goodbye: bool = False) -> None:
        if self._transport is not None:
            log.append("goodbye" if goodbye else "stop")
        self._transport = None

    with (
        patch.object(SsdpResponder, "async_start", start),
        patch.object(SsdpResponder, "async_stop", stop),
    ):
        yield log


async def _setup(hass: HomeAssistant, **data) -> MockConfigEntry:
    base = {
        CONF_BRIDGE_ID: "001788FFFE0AB1C2",
        CONF_LIGHTS: LIGHTS,
        CONF_API_PORT: 0,
        CONF_ENTERTAINMENT_PORT: 0,
    }
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={**base, **data})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _ha_on_port_80(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "http", {})
    hass.http.server_port = 80


async def _pair(client) -> None:
    resp = await client.post("/api", json={"devicetype": "test#tv", "generateclientkey": True})
    assert "username" in (await resp.json())[0]["success"]
    await asyncio.sleep(0.6)  # _wait_for_pairing polls every 0.5 s


async def test_off_by_default(hass: HomeAssistant, ssdp_log) -> None:
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert ssdp_log == []


async def test_unload_says_goodbye(hass: HomeAssistant, ssdp_log) -> None:
    entry = await _setup(hass, **{CONF_SSDP: True})
    assert ssdp_log == ["start"]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert ssdp_log == ["start", "goodbye"]


async def test_shutdown_is_silent(hass: HomeAssistant, ssdp_log) -> None:
    await _setup(hass, **{CONF_SSDP: True})
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert ssdp_log == ["start", "stop"]


@pytest.mark.parametrize("ssdp", [True, False])
async def test_first_pairing_announces_if_asked(
    hass: HomeAssistant, hass_client_no_auth, ssdp_log, ssdp
) -> None:
    await _ha_on_port_80(hass)
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], {CONF_LIGHTS: LIGHTS})
    result = await flow.async_configure(result["flow_id"], {CONF_SSDP: ssdp})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert ssdp_log == (["start"] if ssdp else [])

    await _pair(await hass_client_no_auth())
    await hass.async_block_till_done()
    result = await flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    # The pairing window's responder made way for the entry's
    assert ssdp_log == (["start", "stop", "start"] if ssdp else [])
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.data[CONF_SSDP] is ssdp
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_switched_on_together_with_pairing(
    hass: HomeAssistant, hass_client_no_auth, ssdp_log
) -> None:
    """The TV must find the bridge in this window, before the entry reloads."""
    await _ha_on_port_80(hass)
    entry = await _setup(hass)
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {CONF_LIGHTS: LIGHTS, CONF_PAIR_NOW: True, CONF_SSDP: True}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert ssdp_log == ["start"]

    await _pair(await hass_client_no_auth())
    result = await options.async_configure(result["flow_id"])
    if result["type"] is FlowResultType.SHOW_PROGRESS_DONE:
        result = await options.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert ssdp_log == ["start", "stop", "start"]
    assert entry.options[CONF_SSDP] is True
    assert await hass.config_entries.async_unload(entry.entry_id)
