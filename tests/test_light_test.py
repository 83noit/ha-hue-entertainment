"""The test picture and the blinking light, on the Home Assistant test harness."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant, ServiceCall  # noqa: E402
from homeassistant.exceptions import ServiceValidationError  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

import custom_components.hue_entertainment as integration  # noqa: E402
from custom_components.hue_entertainment import light_test  # noqa: E402
from custom_components.hue_entertainment.const import (  # noqa: E402
    COLOR_SPACE_XY,
    CONF_API_PORT,
    CONF_BRIDGE_ID,
    CONF_ENTERTAINMENT_PORT,
    CONF_INPUT,
    CONF_LIGHTS,
    CONF_TV_HOST,
    CONF_TV_POSITIONS,
    DOMAIN,
    INPUT_JOINTSPACE,
)
from custom_components.hue_entertainment.entertainment import ChannelColor  # noqa: E402

LIGHTS = ["light.a", "light.b", "light.c"]
RED, GREEN, BLUE = [255, 0, 0], [0, 255, 0], [0, 0, 255]

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "mock_async_zeroconf")


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(integration, "TEST_SECONDS", 0.6)
    monkeypatch.setattr(integration, "TEST_FRAME_INTERVAL", 0.05)
    monkeypatch.setattr(light_test, "BLINK_INTERVAL", 0.01)
    with patch("custom_components.hue_entertainment.async_get_source_ip", return_value="127.0.0.1"):
        yield


@pytest.fixture
def lights(hass: HomeAssistant) -> list[ServiceCall]:
    """Lights that do as they are told; the calls they got."""
    calls: list[ServiceCall] = []

    async def switch(call: ServiceCall) -> None:
        calls.append(call)
        ids = call.data["entity_id"]
        for entity_id in [ids] if isinstance(ids, str) else ids:
            hass.states.async_set(entity_id, call.service.removeprefix("turn_"), dict(call.data))

    for service in ("turn_on", "turn_off"):
        hass.services.async_register("light", service, switch)
    for entity_id in LIGHTS:
        hass.states.async_set(entity_id, "off")
    return calls


async def _entry(hass: HomeAssistant, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={
            CONF_BRIDGE_ID: "001788FFFE0AB1C2",
            CONF_LIGHTS: LIGHTS,
            CONF_API_PORT: 0,
            CONF_ENTERTAINMENT_PORT: 0,
            **data,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _press(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    button = er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{entry.entry_id}_test_lights"
    )
    assert button
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)


async def _until(condition) -> None:
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(0.01)


def _shown(hass: HomeAssistant) -> list:
    return [hass.states.get(entity_id).attributes.get("rgb_color") for entity_id in LIGHTS]


async def test_bridge_lights_are_told_apart_by_their_order(hass: HomeAssistant, lights) -> None:
    entry = await _entry(hass)
    await _press(hass, entry)
    await _until(lambda: _shown(hass) == [RED, GREEN, BLUE])
    with pytest.raises(ServiceValidationError):
        await _press(hass, entry)  # one at a time
    await _until(lambda: all(hass.states.get(e).state == "off" for e in LIGHTS))
    assert entry.runtime_data.engine.status == "idle"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_positioned_lights_show_the_colour_of_their_side(hass: HomeAssistant, lights) -> None:
    """With the TV off."""
    entry = await _entry(
        hass,
        **{
            CONF_INPUT: INPUT_JOINTSPACE,
            CONF_TV_HOST: "127.0.0.1",
            CONF_TV_POSITIONS: {"light.a": "90", "light.b": "270", "light.c": "auto"},
        },
    )
    await _press(hass, entry)
    await _until(lambda: _shown(hass) == [BLUE, RED, GREEN])
    await _until(lambda: entry.runtime_data.engine.status == "idle")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_tv_takes_over_and_the_lights_return_to_before_the_test(
    hass: HomeAssistant, lights
) -> None:
    entry = await _entry(hass)
    data = entry.runtime_data
    await _press(hass, entry)
    await _until(lambda: _shown(hass) == [RED, GREEN, BLUE])
    await data.api_server._set_entertainment_active(True, "tvuser")
    await asyncio.sleep(0.8)  # past the end of the test
    assert data.engine.status == "streaming"
    await data.api_server._set_entertainment_active(False, "tvuser")
    await _until(lambda: all(hass.states.get(e).state == "off" for e in LIGHTS))
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_tv_takes_over_with_a_black_picture(hass: HomeAssistant, lights) -> None:
    entry = await _entry(hass)
    data = entry.runtime_data
    await _press(hass, entry)
    await _until(lambda: _shown(hass) == [RED, GREEN, BLUE])
    await data.api_server._set_entertainment_active(True, "tvuser")
    lights.clear()
    data.engine.handle_channels(
        [ChannelColor(i, 20000, 20000, 0) for i in range(4)], COLOR_SPACE_XY
    )
    await _until(lambda: len(lights) == 3)
    assert all(call.data["brightness"] == 0 for call in lights)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_no_test_while_the_tv_drives_the_lights(hass: HomeAssistant, lights) -> None:
    entry = await _entry(hass)
    await entry.runtime_data.api_server._set_entertainment_active(True, "tvuser")
    with pytest.raises(ServiceValidationError):
        await _press(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_during_a_test_puts_the_lights_back(hass: HomeAssistant, lights) -> None:
    entry = await _entry(hass)
    await _press(hass, entry)
    await _until(lambda: _shown(hass) == [RED, GREEN, BLUE])
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert all(hass.states.get(entity_id).state == "off" for entity_id in LIGHTS)


def test_every_direction_has_a_colour_of_its_own() -> None:
    directions = ["0", "45", "90", "135", "180", "225", "270", "315"]
    channels = light_test.picture_channels(len(directions), directions)
    assert len({(c.r, c.g, c.b) for c in channels}) == len(directions)


@pytest.mark.parametrize("state", ["on", "off"])
async def test_blinking_ends_as_it_began(hass: HomeAssistant, lights, state) -> None:
    hass.states.async_set("light.a", state)
    await light_test.async_blink(hass, "light.a")
    assert len(lights) >= 4
    assert hass.states.get("light.a").state == state


@pytest.mark.parametrize("fails_at", [1, 2, 3])
async def test_a_light_that_fails_while_blinking_is_put_back(
    hass: HomeAssistant, lights, fails_at
) -> None:
    hass.states.async_set("light.a", "on")
    calls = 0

    async def switch(call: ServiceCall) -> None:
        nonlocal calls
        calls += 1
        if calls == fails_at + 1:
            raise RuntimeError("radio")
        hass.states.async_set("light.a", call.service.removeprefix("turn_"))

    for service in ("turn_on", "turn_off"):
        hass.services.async_register("light", service, switch)
    await light_test.async_blink(hass, "light.a")
    assert calls == fails_at + 2
    assert hass.states.get("light.a").state == "on"


async def test_blinking_a_light_that_fails_is_no_problem(hass: HomeAssistant) -> None:
    hass.services.async_register("light", "turn_on", AsyncMock(side_effect=RuntimeError))
    hass.states.async_set("light.a", "off")
    await light_test.async_blink(hass, "light.a")
    await light_test.async_blink(hass, "light.unknown")
