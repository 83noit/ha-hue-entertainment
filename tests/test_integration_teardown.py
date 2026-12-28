"""HueStream path on the Home Assistant harness: an unload or shutdown that
arrives while a session is being torn down still ends with the lights restored.

Needs ``pytest-homeassistant-custom-component``; skipped under the plain nix shell.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import Mock, patch

import aiohttp
import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.const import EVENT_HOMEASSISTANT_STOP  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.hue_entertainment.const import (  # noqa: E402
    CONF_API_PORT,
    CONF_BRIDGE_ID,
    CONF_ENTERTAINMENT_PORT,
    CONF_LIGHTS,
    DOMAIN,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "mock_async_zeroconf")


@pytest.fixture(autouse=True)
def _zeroconf_registry(mock_async_zeroconf):
    """The service registry the real Zeroconf has (the stop event withdraws from it)."""
    mock_async_zeroconf.zeroconf.registry = Mock()


@pytest.fixture(autouse=True)
def _source_ip():
    with patch("custom_components.hue_entertainment.async_get_source_ip", return_value="127.0.0.1"):
        yield


class SlowRestore:
    def __init__(self, seconds: float = 0.3) -> None:
        self.seconds = seconds
        self.entered = asyncio.Event()
        self.completed = 0

    async def __call__(self, *_args, **_kwargs) -> None:
        self.entered.set()
        await asyncio.sleep(self.seconds)
        self.completed += 1


async def _streaming_entry(hass: HomeAssistant) -> MockConfigEntry:
    hass.states.async_set("light.a", "on", {"brightness": 200})
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={
            CONF_BRIDGE_ID: "001788FFFE0AB1C2",
            CONF_LIGHTS: ["light.a"],
            CONF_API_PORT: 0,
            CONF_ENTERTAINMENT_PORT: 0,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.api_server._set_entertainment_active(True, "tvuser")
    assert entry.runtime_data.engine.is_active
    # As if a frame had come: only then is there something to restore
    entry.runtime_data.engine._mappings[1].touched = True
    return entry


async def test_unload_during_the_watchdogs_teardown_still_restores_the_lights(
    hass: HomeAssistant,
) -> None:
    """The frame watchdog is restoring the lights when the unload cancels it."""
    restore = SlowRestore()
    with (
        patch("custom_components.hue_entertainment.FRAME_TIMEOUT", 0.2),
        patch("custom_components.hue_entertainment.FRAME_WATCHDOG_INTERVAL", 0.05),
        patch("custom_components.hue_entertainment.entertainment.async_reproduce_state", restore),
    ):
        entry = await _streaming_entry(hass)
        await asyncio.wait_for(restore.entered.wait(), 3)  # silence: the watchdog tears down
        assert restore.completed == 0

        async with asyncio.timeout(5):
            assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert restore.completed == 1  # unload returned only once the lights were back


async def test_shutdown_during_the_watchdogs_teardown_still_restores_the_lights(
    hass: HomeAssistant,
) -> None:
    restore = SlowRestore()
    with (
        patch("custom_components.hue_entertainment.FRAME_TIMEOUT", 0.2),
        patch("custom_components.hue_entertainment.FRAME_WATCHDOG_INTERVAL", 0.05),
        patch("custom_components.hue_entertainment.entertainment.async_reproduce_state", restore),
    ):
        entry = await _streaming_entry(hass)
        await asyncio.wait_for(restore.entered.wait(), 3)

        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        async with asyncio.timeout(5):
            await hass.async_block_till_done()
        assert restore.completed == 1
        assert not entry.runtime_data.engine.is_active


async def test_http_stop_during_the_watchdogs_teardown_is_answered_at_once(
    hass: HomeAssistant,
) -> None:
    """The TV's PUT stream.active=false while the watchdog is restoring the lights.

    It cancels the watchdog, which must not abandon the restore; and it must
    not be kept waiting for that restore either.
    """
    restore = SlowRestore(seconds=1.5)
    with (
        patch("custom_components.hue_entertainment.FRAME_TIMEOUT", 0.2),
        patch("custom_components.hue_entertainment.FRAME_WATCHDOG_INTERVAL", 0.05),
        patch("custom_components.hue_entertainment.entertainment.async_reproduce_state", restore),
    ):
        entry = await _streaming_entry(hass)
        data = entry.runtime_data
        data.user_store.add("tvuser", "00112233445566778899aabbccddeeff", "tv")
        port = data.api_server._http_runner.addresses[0][1]
        await asyncio.wait_for(restore.entered.wait(), 3)

        started = time.monotonic()
        async with aiohttp.ClientSession() as session:
            async with session.put(
                f"http://127.0.0.1:{port}/api/tvuser/groups/1",
                json={"stream": {"active": False}},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as response:
                body = await response.json()
        elapsed = time.monotonic() - started
        assert response.status == 200
        assert body == [{"success": {"/groups/1/stream/active": False}}]
        assert elapsed < 0.75, f"the stop waited {elapsed:.2f} s for the restore"
        assert restore.completed == 0  # still on its way: not abandoned, not waited for

        async with asyncio.timeout(5):
            assert await hass.config_entries.async_unload(entry.entry_id)
    assert restore.completed == 1  # the unload, though, waited for the lights


async def test_stop_callback_during_the_watchdogs_teardown_returns_at_once(
    hass: HomeAssistant,
) -> None:
    restore = SlowRestore(seconds=1.0)
    with (
        patch("custom_components.hue_entertainment.FRAME_TIMEOUT", 0.2),
        patch("custom_components.hue_entertainment.FRAME_WATCHDOG_INTERVAL", 0.05),
        patch("custom_components.hue_entertainment.entertainment.async_reproduce_state", restore),
    ):
        entry = await _streaming_entry(hass)
        await asyncio.wait_for(restore.entered.wait(), 3)

        async with asyncio.timeout(0.5):
            await entry.runtime_data.api_server._set_entertainment_active(False, "tvuser")
        assert restore.completed == 0
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert restore.completed == 1


async def test_unload_while_paused_and_idle_leaves_no_timer_behind(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={
            CONF_BRIDGE_ID: "001788FFFE0AB1C2",
            CONF_LIGHTS: ["light.a"],
            CONF_API_PORT: 0,
            CONF_ENTERTAINMENT_PORT: 0,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine = entry.runtime_data.engine
    await hass.services.async_call(DOMAIN, "pause", {"seconds": 30}, blocking=True)
    assert engine.status == "paused"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert engine.status == "idle"
    assert engine._pause_cancel is None

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine = entry.runtime_data.engine
    await hass.services.async_call(DOMAIN, "release", {"seconds": 30}, blocking=True)
    assert engine.status == "releasing"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert engine.status == "idle"
    assert engine._release_cancel is None
