"""JointSpace input on the Home Assistant test harness, against the fake TV.

Kept apart from test_integration.py (the bridge input's tests). Needs
``pytest-homeassistant-custom-component``; skipped under the plain nix shell.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import haphilipsjs  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_mock_service,
)

from custom_components.hue_entertainment import jointspace as js  # noqa: E402
from custom_components.hue_entertainment.const import (  # noqa: E402
    CONF_BRIDGE_ID,
    CONF_INPUT,
    CONF_LIGHTS,
    CONF_TV_HOST,
    CONF_TV_PASSWORD,
    CONF_TV_POSITIONS,
    CONF_TV_USERNAME,
    DOMAIN,
    INPUT_JOINTSPACE,
)
from tests import fake_tv  # noqa: E402

BRIDGE_ID = "001788FFFE0AB1C2"
LIGHTS = ["light.a", "light.b"]
BLACK = (0, 0, 0)
RED = (200, 0, 0)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "mock_async_zeroconf")


@pytest.fixture(autouse=True)
def _source_ip():
    with patch("custom_components.hue_entertainment.async_get_source_ip", return_value="127.0.0.1"):
        yield


@pytest.fixture
async def tv(monkeypatch):
    fake = fake_tv.FakeTV()
    fake.paired()
    fake.measured = fake_tv.measured(BLACK)
    port = await fake.start()
    monkeypatch.setattr(haphilipsjs, "HTTP_PORT", port)
    monkeypatch.setattr(haphilipsjs, "HTTPS_PORT", fake_tv.closed_port())
    monkeypatch.setattr(js, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(js, "BACKOFF_MIN", 0.02)
    monkeypatch.setattr(js, "BACKOFF_MAX", 0.08)
    monkeypatch.setattr(js, "BLACK_TIMEOUT", 0.3)
    monkeypatch.setattr(js, "SILENCE_TIMEOUT", 0.3)
    yield fake
    await fake.stop()


def tv_entry(tv: fake_tv.FakeTV, **data) -> MockConfigEntry:
    base = {
        CONF_INPUT: INPUT_JOINTSPACE,
        CONF_BRIDGE_ID: BRIDGE_ID,
        CONF_LIGHTS: LIGHTS,
        CONF_TV_HOST: "127.0.0.1",
        CONF_TV_USERNAME: tv.username,
        CONF_TV_PASSWORD: tv.password,
        CONF_TV_POSITIONS: {"light.a": "270", "light.b": "auto"},
    }
    base.update(data)
    return MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=base, title="Hue Entertainment")


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    for entity_id in LIGHTS:
        hass.states.async_set(entity_id, "on", {"brightness": 120})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


def sensors(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[str, str]:
    registry = er.async_get(hass)
    active = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_entertainment_active"
    )
    status = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_status")
    assert active and status
    return active, status


async def until(condition, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def show(tv: fake_tv.FakeTV, rgb) -> None:
    tv.measured = fake_tv.measured(rgb)


async def test_colours_start_a_session_and_black_ends_it(hass: HomeAssistant, tv) -> None:
    turn_on = async_mock_service(hass, "light", "turn_on")
    with patch(
        "custom_components.hue_entertainment.entertainment.async_reproduce_state", AsyncMock()
    ) as reproduce:
        entry = await setup(hass, tv_entry(tv))
        active, status = sensors(hass, entry)
        await until(lambda: tv.count("ambilight/measured") >= 3)
        assert hass.states.get(status).state == "idle"
        assert hass.states.get(active).state == "off"

        show(tv, RED)
        await until(lambda: hass.states.get(status).state == "streaming")
        assert hass.states.get(active).state == "on"
        await until(lambda: {c.data["entity_id"] for c in turn_on} == set(LIGHTS))
        assert turn_on[0].data["rgb_color"] == [200, 0, 0]
        assert turn_on[0].data["brightness"] == 200

        show(tv, BLACK)
        await until(lambda: hass.states.get(status).state == "idle")
        assert hass.states.get(active).state == "off"
        # The sensors turn idle before the restore itself runs: wait for it
        await until(lambda: reproduce.await_count == 1)  # back to how the lights were
        assert [s.entity_id for s in reproduce.await_args.args[1]] == LIGHTS

        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_silent_tv_ends_the_session_through_the_frame_watchdog(
    hass: HomeAssistant, tv
) -> None:
    async_mock_service(hass, "light", "turn_on")
    with (
        patch("custom_components.hue_entertainment.FRAME_TIMEOUT", 0.4),
        patch("custom_components.hue_entertainment.FRAME_WATCHDOG_INTERVAL", 0.1),
    ):
        entry = await setup(hass, tv_entry(tv))
        _, status = sensors(hass, entry)
        show(tv, RED)
        await until(lambda: hass.states.get(status).state == "streaming")

        tv.status["ambilight/measured"] = 503
        tv.status["ambilight/topology"] = 503
        await until(lambda: hass.states.get(status).state == "idle")

        tv.status.clear()
        await until(lambda: hass.states.get(status).state == "streaming")
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_release_keeps_the_lights_released_while_the_tv_plays_on(
    hass: HomeAssistant, tv
) -> None:
    async_mock_service(hass, "light", "turn_on")
    with (
        patch("custom_components.hue_entertainment.FRAME_WATCHDOG_INTERVAL", 0.1),
        patch(
            "custom_components.hue_entertainment.entertainment.async_reproduce_state", AsyncMock()
        ) as reproduce,
    ):
        entry = await setup(hass, tv_entry(tv))
        poller = entry.runtime_data.poller
        engine = entry.runtime_data.engine
        _, status = sensors(hass, entry)
        show(tv, RED)
        await until(lambda: hass.states.get(status).state == "streaming")

        await hass.services.async_call(DOMAIN, "release", {"seconds": 0.2}, blocking=True)
        assert hass.states.get(status).state == "releasing"
        assert poller.armed is False

        await until(lambda: hass.states.get(status).state == "idle")
        polls = tv.count("ambilight/measured")
        await until(lambda: tv.count("ambilight/measured") >= polls + 15)
        reproduce.assert_not_called()  # released lights are not restored, even a moment later
        assert hass.states.get(status).state == "idle"  # the TV still shows red
        assert not engine.is_active

        show(tv, BLACK)
        await until(lambda: poller.armed)
        assert hass.states.get(status).state == "idle"
        show(tv, RED)
        await until(lambda: hass.states.get(status).state == "streaming")
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pause_keeps_the_session_and_the_polling(hass: HomeAssistant, tv) -> None:
    turn_on = async_mock_service(hass, "light", "turn_on")
    with (
        patch("custom_components.hue_entertainment.FRAME_TIMEOUT", 0.3),
        patch("custom_components.hue_entertainment.FRAME_WATCHDOG_INTERVAL", 0.05),
    ):
        entry = await setup(hass, tv_entry(tv))
        engine = entry.runtime_data.engine
        _, status = sensors(hass, entry)
        show(tv, RED)
        await until(lambda: hass.states.get(status).state == "streaming")
        await until(lambda: len(turn_on) >= 2)

        await hass.services.async_call(DOMAIN, "pause", {"seconds": 30}, blocking=True)
        assert hass.states.get(status).state == "paused"
        polls, sent = tv.count("ambilight/measured"), len(turn_on)
        show(tv, (0, 200, 0))
        await asyncio.sleep(0.6)  # longer than the frame timeout
        assert tv.count("ambilight/measured") > polls
        assert engine.is_active  # polling kept the session alive
        assert len(turn_on) <= sent + 1  # at most a command already on its way

        await hass.services.async_call(DOMAIN, "resume", blocking=True)
        assert hass.states.get(status).state == "streaming"
        await until(lambda: any(c.data.get("rgb_color") == [0, 200, 0] for c in turn_on))
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_stops_polling_before_restoring_the_lights(hass: HomeAssistant, tv) -> None:
    async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv))
    data = entry.runtime_data
    _, status = sensors(hass, entry)
    show(tv, RED)
    await until(lambda: hass.states.get(status).state == "streaming")
    task = data.poller_task
    polling_when_restoring: list[bool] = []

    async def _restore(*_args, **_kwargs) -> None:
        polling_when_restoring.append(not task.done())

    with patch("custom_components.hue_entertainment.entertainment.async_reproduce_state", _restore):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert polling_when_restoring == [False]
    polls = tv.count("ambilight/measured")
    await asyncio.sleep(0.1)
    assert tv.count("ambilight/measured") == polls


async def test_tv_absent_at_setup_does_not_fail_the_entry(
    hass: HomeAssistant, tv, monkeypatch
) -> None:
    port = haphilipsjs.HTTP_PORT
    monkeypatch.setattr(haphilipsjs, "HTTP_PORT", fake_tv.closed_port())
    async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv))
    _, status = sensors(hass, entry)
    await until(lambda: entry.runtime_data.poller.stats["consecutive_failures"] >= 2)
    assert hass.states.get(status).state == "idle"
    monkeypatch.setattr(haphilipsjs, "HTTP_PORT", port)
    show(tv, RED)
    await until(lambda: hass.states.get(status).state == "streaming")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_entry_serves_nothing_and_needs_no_libssl(hass: HomeAssistant, tv) -> None:
    """No HTTP or DTLS listener, no mDNS record, and libssl is never loaded."""
    from custom_components.hue_entertainment.dtls_psk import OpenSSLUnavailable  # noqa: PLC0415

    def _no(*_args, **_kwargs):
        raise AssertionError("not for a JointSpace entry")

    async_mock_service(hass, "light", "turn_on")
    no_libssl = OpenSSLUnavailable("cannot load libssl.so.3")
    with (
        patch("custom_components.hue_entertainment.load_libssl", side_effect=no_libssl),
        patch(
            "custom_components.hue_entertainment.dtls_psk.server.load_libssl",
            side_effect=no_libssl,
        ),
        patch("custom_components.hue_entertainment.hue_api.HueAPIServer.async_start", _no),
        patch("custom_components.hue_entertainment.hue_api.web.TCPSite", _no),
        patch("custom_components.hue_entertainment.discovery.HueBridgeDiscovery.async_start", _no),
    ):
        entry = await setup(hass, tv_entry(tv))
        _, status = sensors(hass, entry)
        assert entry.runtime_data.dtls_server is None
        show(tv, RED)
        await until(lambda: hass.states.get(status).state == "streaming")
        show(tv, BLACK)
        await until(lambda: hass.states.get(status).state == "idle")
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_unload_while_a_session_is_ending_does_not_hang(hass: HomeAssistant, tv) -> None:
    """Unload arriving while the black timeout is ending the session.

    The poller is cancelled while it waits for the engine to end the session.
    Several rounds, since the window is narrow.
    """
    async_mock_service(hass, "light", "turn_on")
    with patch(
        "custom_components.hue_entertainment.entertainment.async_reproduce_state", AsyncMock()
    ):
        for _ in range(5):
            entry = await setup(hass, tv_entry(tv))
            _, status = sensors(hass, entry)
            show(tv, RED)
            await until(lambda: hass.states.get(status).state == "streaming")
            show(tv, BLACK)
            # idle shows as soon as the teardown begins, before it has finished
            await until(lambda: hass.states.get(status).state == "idle")
            async with asyncio.timeout(5):
                assert await hass.config_entries.async_unload(entry.entry_id)
            assert entry.state is ConfigEntryState.NOT_LOADED
            await hass.config_entries.async_remove(entry.entry_id)
            await hass.async_block_till_done()
