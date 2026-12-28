"""JointSpace input on the Home Assistant test harness, against the fake TV.

Kept apart from test_integration.py (the bridge input's tests). Needs
``pytest-homeassistant-custom-component``; skipped under the plain nix shell.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import haphilipsjs  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED  # noqa: E402
from homeassistant.core import CoreState, HomeAssistant  # noqa: E402
from homeassistant.helpers import config_validation as cv  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_mock_service,
)

from custom_components.hue_entertainment import jointspace as js  # noqa: E402
from custom_components.hue_entertainment import light_test  # noqa: E402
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


async def test_fade_to_black_in_small_steps_turns_the_lights_off(hass: HomeAssistant, tv) -> None:
    turn_on = async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv))
    show(tv, (100, 0, 0))
    await until(lambda: any(c.data["brightness"] == 100 for c in turn_on))
    show(tv, (12, 0, 0))
    await until(lambda: turn_on[-1].data["brightness"] == 12)
    show(tv, BLACK)
    await until(lambda: turn_on[-1].data["brightness"] == 0)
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
    from dtls_psk import OpenSSLUnavailable  # noqa: PLC0415

    def _no(*_args, **_kwargs):
        raise AssertionError("not for a JointSpace entry")

    async_mock_service(hass, "light", "turn_on")
    no_libssl = OpenSSLUnavailable("cannot load libssl.so.3")
    with (
        patch("custom_components.hue_entertainment.load_libssl", side_effect=no_libssl),
        patch("dtls_psk.server.load_libssl", side_effect=no_libssl),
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


# ---------------------------------------------------------------------------
# Config flow, options flow, diagnostics
# ---------------------------------------------------------------------------

from homeassistant.data_entry_flow import FlowResultType  # noqa: E402

from custom_components.hue_entertainment.const import INPUT_HUESTREAM  # noqa: E402


@pytest.fixture
def unpaired_tv(tv):
    tv.username = tv.password = None
    return tv


async def _start_tv_flow(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_LIGHTS: LIGHTS, CONF_INPUT: INPUT_JOINTSPACE}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "tv"
    return result


async def _configure(hass: HomeAssistant, result, data):
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


async def test_config_flow_pairs_by_pin_and_creates_a_jointspace_entry(
    hass: HomeAssistant, unpaired_tv, monkeypatch
) -> None:
    tv = unpaired_tv
    monkeypatch.setattr(light_test, "BLINK_INTERVAL", 0.01)
    async_mock_service(hass, "light", "turn_off")
    blinks = async_mock_service(hass, "light", "turn_on")
    hass.states.async_set("light.a", "off", {"friendly_name": "Sofa lamp"})
    result = await _start_tv_flow(hass)
    with patch(
        "custom_components.hue_entertainment.config_flow.HueAPIServer.async_start",
        side_effect=AssertionError("no pairing window for a JointSpace entry"),
    ):
        result = await _configure(hass, result, {CONF_TV_HOST: " 127.0.0.1 "})
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "tv_pin"
        assert tv.count("pair/request") == 1

        result = await _configure(hass, result, {"pin": fake_tv.PIN})
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "tv_position"
        assert result["description_placeholders"] == {
            "light": "Sofa lamp",
            "number": "1",
            "count": "2",
        }
        result = await _configure(hass, result, {"position": "270"})
        assert result["step_id"] == "tv_position"
        assert {call.data["entity_id"] for call in blinks} == {"light.a"}  # which one is it?
        assert result["description_placeholders"]["light"] == "light.b"
        result = await _configure(hass, result, {"position": "auto"})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_INPUT] == INPUT_JOINTSPACE
    assert data[CONF_LIGHTS] == LIGHTS
    assert data[CONF_TV_HOST] == "127.0.0.1"
    assert (data[CONF_TV_USERNAME], data[CONF_TV_PASSWORD]) == (tv.username, tv.password)
    assert data[CONF_TV_POSITIONS] == {"light.a": "270", "light.b": "auto"}
    assert len(data[CONF_BRIDGE_ID]) == 16
    assert "initial_users" not in data

    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.dtls_server is None
    await until(lambda: entry.runtime_data.poller.stats["light_pixels"])
    assert entry.runtime_data.poller.stats["light_pixels"]["light.a"] == ["left:1", "left:2"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_config_flow_wrong_pin_asks_the_tv_for_a_new_one(
    hass: HomeAssistant, unpaired_tv
) -> None:
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    result = await _configure(hass, result, {"pin": "0000"})
    assert result["step_id"] == "tv_pin"
    assert result["errors"] == {"base": "invalid_auth"}
    assert unpaired_tv.count("pair/request") == 2
    result = await _configure(hass, result, {"pin": fake_tv.PIN})
    assert result["step_id"] == "tv_position"


async def test_config_flow_tv_without_pairing_skips_the_pin(hass: HomeAssistant, tv) -> None:
    tv.pairing = False
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["step_id"] == "tv_position"
    assert tv.count("pair/request") == 0


async def test_config_flow_cannot_connect(hass: HomeAssistant, tv, monkeypatch) -> None:
    port = haphilipsjs.HTTP_PORT
    monkeypatch.setattr(haphilipsjs, "HTTP_PORT", fake_tv.closed_port())
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["step_id"] == "tv"
    assert result["errors"] == {"base": "cannot_connect"}
    # the form can be submitted again once the TV is on
    monkeypatch.setattr(haphilipsjs, "HTTP_PORT", port)
    tv.pairing = False
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["step_id"] == "tv_position"


async def test_config_flow_timeout(hass: HomeAssistant, tv, monkeypatch) -> None:
    tv.pairing = False
    monkeypatch.setattr(js, "REQUEST_TIMEOUT", 0.05)
    tv.delay["ambilight/topology"] = 0.5
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["step_id"] == "tv"
    assert result["errors"] == {"base": "timeout"}


@pytest.mark.parametrize(
    "topology", [{"left": 0, "top": 0, "right": 0, "bottom": 0}, "Context Service not started"]
)
async def test_config_flow_invalid_topology(hass: HomeAssistant, tv, topology) -> None:
    tv.pairing = False
    tv.topology = topology
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["step_id"] == "tv"
    assert result["errors"] == {"base": "invalid_topology"}


async def test_config_flow_topology_failure_after_pairing_does_not_pair_twice(
    hass: HomeAssistant, unpaired_tv
) -> None:
    tv = unpaired_tv
    tv.status["ambilight/topology"] = 503
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    result = await _configure(hass, result, {"pin": fake_tv.PIN})
    assert result["step_id"] == "tv"
    assert result["errors"] == {"base": "invalid_topology"}
    tv.status.clear()
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["step_id"] == "tv_position"
    assert tv.count("pair/request") == 1


async def test_bridge_input_stays_the_default_of_the_first_step(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_LIGHTS: LIGHTS}
    )
    assert result["step_id"] == "pre_pairing"
    hass.config_entries.flow.async_abort(result["flow_id"])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_LIGHTS: LIGHTS, CONF_INPUT: INPUT_HUESTREAM}
    )
    assert result["step_id"] == "pre_pairing"


def test_importing_the_integration_loads_no_libssl() -> None:
    """The DTLS package is imported with the integration, libssl only by a bridge entry.

    In a fresh interpreter, with every dlopen made to fail: the integration
    (and with it the dtls_psk package) still imports, so a host without
    OpenSSL 3 can run a JointSpace entry.
    """
    script = (
        "import cffi\n"
        "def no_dlopen(*args, **kwargs):\n"
        "    raise OSError('no library on this host')\n"
        "cffi.FFI.dlopen = no_dlopen\n"
        "import custom_components.hue_entertainment as integration\n"
        "import dtls_psk\n"
        "assert integration.DTLSPSKServer is dtls_psk.DTLSPSKServer\n"
        "try:\n"
        "    dtls_psk.load_libssl()\n"
        "except dtls_psk.OpenSSLUnavailable:\n"
        "    print('imported, no libssl')\n"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "imported, no libssl" in result.stdout


async def test_bridge_entry_has_no_poller_and_keeps_its_options_form(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={
            CONF_BRIDGE_ID: BRIDGE_ID,
            CONF_LIGHTS: LIGHTS,
            "api_port": 0,
            "entertainment_port": 0,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.poller is None
    assert entry.runtime_data.dtls_server is not None
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    assert CONF_TV_HOST not in result["data_schema"].schema
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_flow_edits_lights_and_positions_without_pairing_again(
    hass: HomeAssistant, tv
) -> None:
    async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv))
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "tv"
    schema = {str(key): key.default() for key in result["data_schema"].schema}
    assert schema == {CONF_LIGHTS: LIGHTS, CONF_TV_HOST: "127.0.0.1", "tv_pair_again": False}

    lights = ["light.b", "light.c"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LIGHTS: lights, CONF_TV_HOST: "127.0.0.1"}
    )
    assert result["step_id"] == "tv_position"
    assert tv.count("pair/request") == 0
    # light.b keeps its stored position as the default; light.c is new
    assert [k.default() for k in result["data_schema"].schema] == ["auto"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"position": "90"}
    )
    assert [k.default() for k in result["data_schema"].schema] == ["auto"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"position": "45"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert dict(entry.options) == {
        CONF_LIGHTS: lights,
        CONF_TV_HOST: "127.0.0.1",
        CONF_TV_USERNAME: tv.username,
        CONF_TV_PASSWORD: tv.password,
        CONF_TV_POSITIONS: {"light.b": "90", "light.c": "45"},
    }
    assert entry.state is ConfigEntryState.LOADED  # reloaded with the new settings
    assert entry.runtime_data.engine.stats["lights"] == lights
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_flow_can_pair_again(hass: HomeAssistant, tv) -> None:
    async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv, **{CONF_TV_POSITIONS: {"light.a": "172.5"}}))
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_LIGHTS: LIGHTS, CONF_TV_HOST: "127.0.0.1", "tv_pair_again": True},
    )
    assert result["step_id"] == "tv_pin"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"pin": fake_tv.PIN}
    )
    assert result["step_id"] == "tv_position"
    # an angle that is not one of the eight directions survives being shown
    (key,) = result["data_schema"].schema
    assert key.default() == "172.5"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"position": "172.5"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"position": "auto"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_TV_USERNAME] == tv.username != "device"
    assert entry.options[CONF_TV_POSITIONS] == {"light.a": "172.5", "light.b": "auto"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_flow_refused_credentials(hass: HomeAssistant, tv) -> None:
    async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv))
    tv.password = "changed-by-a-factory-reset"
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LIGHTS: LIGHTS, CONF_TV_HOST: "127.0.0.1"}
    )
    assert result["step_id"] == "tv"
    assert result["errors"] == {"base": "invalid_auth"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_diagnostics_redact_tv_credentials_and_show_the_layout(
    hass: HomeAssistant, tv
) -> None:
    from custom_components.hue_entertainment.diagnostics import (  # noqa: PLC0415
        async_get_config_entry_diagnostics,
    )

    async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv))
    hass.config_entries.async_update_entry(
        entry, options={CONF_TV_USERNAME: tv.username, CONF_TV_PASSWORD: tv.password}
    )
    await hass.async_block_till_done()
    await until(lambda: entry.runtime_data.poller.stats["polls"])
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["data"][CONF_TV_USERNAME] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_TV_PASSWORD] == "**REDACTED**"
    assert diag["entry"]["options"][CONF_TV_PASSWORD] == "**REDACTED**"
    assert tv.password not in str(diag)
    assert diag["entry"]["data"][CONF_TV_HOST] == "**REDACTED**"
    assert diag["jointspace"]["topology"]["top"] == 6
    assert diag["jointspace"]["light_pixels"]["light.a"] == ["left:1", "left:2"]
    assert diag["jointspace"]["polls"] >= 1
    assert await hass.config_entries.async_unload(entry.entry_id)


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


async def test_config_flow_malformed_address_is_a_form_error(hass: HomeAssistant, tv) -> None:
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "[::1"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "tv"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    "system",
    [
        {"name": "Odd TV", "featuring": None},
        {"name": "Odd TV", "featuring": {"systemfeatures": None}},
    ],
)
async def test_config_flow_system_without_features(hass: HomeAssistant, tv, system) -> None:
    tv.pairing = False
    tv.system = system
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "tv_position"


async def test_config_flow_undecodable_system_is_a_form_error(hass: HomeAssistant, tv) -> None:
    tv.system = {"name": "Odd TV", "serialnumber_encrypted": "not base64 at all"}
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "tv"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_options_flow_mistyped_address_keeps_the_stored_pairing(
    hass: HomeAssistant, tv
) -> None:
    async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv))
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LIGHTS: LIGHTS, CONF_TV_HOST: "[::1"}
    )
    assert result["step_id"] == "tv"
    assert result["errors"] == {"base": "cannot_connect"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LIGHTS: LIGHTS, CONF_TV_HOST: "127.0.0.1"}
    )
    assert result["step_id"] == "tv_position"  # no PIN step
    assert tv.count("pair/request") == 0
    for _ in LIGHTS:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"position": "auto"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_TV_USERNAME] == tv.username == "device"
    assert entry.options[CONF_TV_PASSWORD] == tv.password
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_config_flow_pairing_survives_a_mistyped_address_afterwards(
    hass: HomeAssistant, unpaired_tv
) -> None:
    """Paired, then the layout read fails, then a typo, then the right address: one pairing."""
    tv = unpaired_tv
    tv.status["ambilight/topology"] = 503
    result = await _start_tv_flow(hass)
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    result = await _configure(hass, result, {"pin": fake_tv.PIN})
    assert result["step_id"] == "tv" and result["errors"] == {"base": "invalid_topology"}
    tv.status.clear()
    result = await _configure(hass, result, {CONF_TV_HOST: "[::1"})
    assert result["errors"] == {"base": "cannot_connect"}
    result = await _configure(hass, result, {CONF_TV_HOST: "127.0.0.1"})
    assert result["step_id"] == "tv_position"
    assert tv.count("pair/request") == 1


async def test_shutdown_job_restores_the_lights_and_the_poller_starts_no_new_session(
    hass: HomeAssistant, tv
) -> None:
    """Home Assistant stopping: its shutdown jobs run before the lights' integration goes."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP  # noqa: PLC0415

    turn_on = async_mock_service(hass, "light", "turn_on")
    jobs = []
    add_job = hass.async_add_shutdown_job

    def note(job, *args):
        jobs.append(job)
        return add_job(job, *args)

    with (
        patch(
            "custom_components.hue_entertainment.entertainment.async_reproduce_state", AsyncMock()
        ) as reproduce,
        patch.object(hass, "async_add_shutdown_job", side_effect=note),
    ):
        entry = await setup(hass, tv_entry(tv))
        _, status = sensors(hass, entry)
        show(tv, RED)
        await until(lambda: hass.states.get(status).state == "streaming")
        await until(lambda: len(turn_on) >= 2)

        (job,) = jobs
        await job.target()  # stage 1 of Home Assistant's stop

        reproduce.assert_awaited_once()
        assert entry.runtime_data.poller_task is None
        assert not entry.runtime_data.engine.is_active
        polls, sent = tv.count("ambilight/measured"), len(turn_on)
        await asyncio.sleep(0.2)  # the TV still shows colours
        assert tv.count("ambilight/measured") == polls
        assert len(turn_on) == sent
        assert hass.states.get(status).state == "idle"

        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)  # stage 2
        await hass.async_block_till_done()
        reproduce.assert_awaited_once()  # not a second time


async def test_sessions_start_when_the_entry_was_set_up_before_home_assistant_ran(
    hass: HomeAssistant, tv
) -> None:
    """The usual case: every restart of Home Assistant."""
    async_mock_service(hass, "light", "turn_on")
    hass.set_state(CoreState.starting)
    entry = await setup(hass, tv_entry(tv))
    _, status = sensors(hass, entry)
    show(tv, RED)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await until(lambda: hass.states.get(status).state == "streaming")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_diagnostics_tell_what_happened_without_the_tv_address(
    hass: HomeAssistant, tv
) -> None:
    from custom_components.hue_entertainment.diagnostics import (  # noqa: PLC0415
        async_get_config_entry_diagnostics,
    )

    async_mock_service(hass, "light", "turn_on")
    entry = await setup(hass, tv_entry(tv))
    _, status = sensors(hass, entry)
    show(tv, RED)
    await until(lambda: hass.states.get(status).state == "streaming")
    show(tv, BLACK)
    await until(lambda: hass.states.get(status).state == "idle")
    await tv.stop()
    poller = entry.runtime_data.poller
    await until(lambda: poller.stats["consecutive_failures"])
    poller._last_error = "TVUnreachable: http://127.0.0.1:1925/6/system"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    events = [event.split(" ", 1)[1] for event in diag["events"]]
    assert events[0] == "session started"
    assert events[1].startswith("session ended (picture black): ")
    assert events[2].startswith("TV lost (TV")
    assert diag["jointspace"]["last_error"] == "TVUnreachable: http://**REDACTED**:1925/6/system"
    assert "127.0.0.1" not in str(diag)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_light_switched_off_during_a_session_stays_off(hass: HomeAssistant, tv) -> None:
    """Also when Home Assistant takes the "off" for the result of our last command."""
    calls: list = []

    async def turn_on(call) -> None:
        calls.append(call)
        for entity_id in cv.ensure_list(call.data["entity_id"]):
            hass.states.async_set(entity_id, "on", dict(call.data), context=call.context)

    hass.services.async_register("light", "turn_on", turn_on)
    entry = await setup(hass, tv_entry(tv))
    show(tv, RED)
    await until(lambda: {c.data["entity_id"] for c in calls} >= set(LIGHTS))
    hass.states.async_set("light.a", "off", context=calls[-1].context)
    await asyncio.sleep(0.05)
    calls.clear()
    show(tv, (0, 0, 200))
    await until(lambda: calls)
    await asyncio.sleep(0.2)
    assert {call.data["entity_id"] for call in calls} == {"light.b"}
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.states.get("light.a").state == "off"
