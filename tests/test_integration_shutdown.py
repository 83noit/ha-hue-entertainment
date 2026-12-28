"""Home Assistant stopping in the middle of a session: the lights must be put back.

Home Assistant stops in stages. It first runs the shutdown jobs, then fires
the stop event, on which every integration tears down: the one that owns the
lights too (ZHA's radio is gone a fraction of a second later). A restore that
starts on the stop event comes too late, so the integration registers a
shutdown job that ends the session and restores the lights before that.

The harness's own ``hass.async_stop()`` belongs to the fixture, so these tests
run the two stages the way core does: the registered jobs, then the event.
"""

from __future__ import annotations

import logging
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.const import EVENT_HOMEASSISTANT_STOP  # noqa: E402
from homeassistant.core import HassJob, HomeAssistant, ServiceCall  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.hue_entertainment.const import (  # noqa: E402
    COLOR_SPACE_RGB,
    CONF_BRIDGE_ID,
    CONF_LIGHTS,
    DOMAIN,
)
from custom_components.hue_entertainment.entertainment import ChannelColor  # noqa: E402

LIGHTS = ["light.a", "light.b"]
BEFORE = 120  # brightness of the lights before the session

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "mock_async_zeroconf")


@pytest.fixture(autouse=True)
def _zeroconf_registry(mock_async_zeroconf):
    """The service registry the real Zeroconf has (the stop event withdraws from it)."""
    mock_async_zeroconf.zeroconf.registry = Mock()


@pytest.fixture(autouse=True)
def _source_ip():
    with patch("custom_components.hue_entertainment.async_get_source_ip", return_value="127.0.0.1"):
        yield


class ShutdownJobs:
    """What the integration registers with ``hass.async_add_shutdown_job``."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.jobs: list[HassJob] = []
        self.removed = 0
        self._add = hass.async_add_shutdown_job

    def add(self, job: HassJob, *args):
        self.jobs.append(job)
        remove = self._add(job, *args)

        def remove_and_note() -> None:
            self.removed += 1
            self.jobs.remove(job)
            remove()

        return remove_and_note

    async def run(self) -> None:
        """Stage 1 of Home Assistant's stop."""
        for job in list(self.jobs):
            await job.target()


class Lights:
    """A light integration: a ``turn_on`` service that goes away on the stop event."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.log: list[str] = []  # "turn_on <entity> <brightness>" and "integration stopped"
        hass.services.async_register("light", "turn_on", self._turn_on)
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)

    async def _turn_on(self, call: ServiceCall) -> None:
        entities = call.data["entity_id"]
        for entity_id in [entities] if isinstance(entities, str) else entities:
            brightness = call.data.get("brightness")
            self.log.append(f"turn_on {entity_id} {brightness}")
            # As a real light does: its state follows (a restore is only sent
            # to a light whose state differs from the one to put back)
            self.hass.states.async_set(entity_id, "on", {"brightness": brightness})

    async def _stop(self, _event) -> None:
        self.log.append("integration stopped")
        self.hass.services.async_remove("light", "turn_on")

    @property
    def restored(self) -> list[str]:
        return sorted(line for line in self.log if line.endswith(f" {BEFORE}"))


@pytest.fixture
async def session(hass: HomeAssistant):
    """A loaded bridge entry with a session under way and one frame sent to the lights."""
    lights = Lights(hass)
    for entity_id in LIGHTS:
        hass.states.async_set(entity_id, "on", {"brightness": BEFORE})
    jobs = ShutdownJobs(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={
            CONF_BRIDGE_ID: "001788FFFE0AB1C2",
            CONF_LIGHTS: LIGHTS,
            "api_port": 0,
            "entertainment_port": 0,
        },
    )
    entry.add_to_hass(hass)
    with patch.object(hass, "async_add_shutdown_job", side_effect=jobs.add):
        assert await hass.config_entries.async_setup(entry.entry_id)
    data = entry.runtime_data
    await data.api_server._set_entertainment_active(True, "tvuser")
    _frame(data.engine)
    await _until_logged(hass, lights, 2)
    assert data.engine.is_active
    return entry, lights, jobs


def _frame(engine) -> None:
    engine.handle_channels(
        [ChannelColor(1, 0xFFFF, 0, 0), ChannelColor(2, 0xFFFF, 0, 0)], COLOR_SPACE_RGB
    )


async def _until_logged(hass: HomeAssistant, lights: Lights, count: int) -> None:
    import asyncio

    async with asyncio.timeout(5):
        while len(lights.log) < count:
            await asyncio.sleep(0.01)


async def _settle() -> None:
    import asyncio

    await asyncio.sleep(0.1)


async def test_one_shutdown_job_is_registered_and_removed_on_unload(
    hass: HomeAssistant, session
) -> None:
    entry, _lights, jobs = session
    assert len(jobs.jobs) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert jobs.removed == 1 and jobs.jobs == []


async def test_shutdown_job_restores_the_lights_through_the_light_service(
    hass: HomeAssistant, session, caplog: pytest.LogCaptureFixture
) -> None:
    entry, lights, jobs = session
    with caplog.at_level(logging.WARNING):
        await jobs.run()
    assert lights.restored == [f"turn_on light.a {BEFORE}", f"turn_on light.b {BEFORE}"]
    assert not entry.runtime_data.engine.is_active
    assert entry.runtime_data.engine.status == "idle"
    assert "Could not restore" not in caplog.text


async def test_restore_is_issued_before_the_stop_event_takes_the_lights_away(
    hass: HomeAssistant, session, caplog: pytest.LogCaptureFixture
) -> None:
    """The order core uses: shutdown jobs, then the stop event."""
    _entry, lights, jobs = session
    with caplog.at_level(logging.WARNING):
        await jobs.run()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()

    stopped = lights.log.index("integration stopped")
    restores = [i for i, line in enumerate(lights.log) if line.endswith(f" {BEFORE}")]
    assert len(restores) == 2 and max(restores) < stopped
    assert lights.log[stopped + 1 :] == []  # nothing was tried after the lights were gone
    assert "Could not restore" not in caplog.text


async def test_stop_event_after_the_job_does_not_restore_again(
    hass: HomeAssistant, session, caplog: pytest.LogCaptureFixture
) -> None:
    entry, lights, jobs = session
    await jobs.run()
    sent = list(lights.log)
    with (
        caplog.at_level(logging.WARNING),
        patch("custom_components.hue_entertainment.entertainment.async_reproduce_state") as again,
    ):
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
    again.assert_not_called()
    assert [line for line in lights.log if line.startswith("turn_on")] == sent
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and DOMAIN in r.name]
    assert entry.runtime_data.engine.status == "idle"


async def test_nothing_restarts_or_feeds_a_session_once_the_job_has_run(
    hass: HomeAssistant, session
) -> None:
    """The servers are still up until the stop event: the TV goes on streaming."""
    entry, lights, jobs = session
    data = entry.runtime_data
    await jobs.run()
    sent = list(lights.log)

    _frame(data.engine)  # a frame of the stream that is still coming in
    await data.api_server._set_entertainment_active(False)
    await data.api_server._set_entertainment_active(True, "tvuser")  # the TV starts again
    _frame(data.engine)
    data.engine.handle_light_command(1, {"on": True, "bri": 254})  # or falls back to classic
    await _settle()

    assert lights.log == sent
    assert not data.engine.is_active
    assert data.engine.status == "idle"


async def test_frames_arriving_while_the_job_restores_send_nothing(
    hass: HomeAssistant, session
) -> None:
    import asyncio

    entry, lights, jobs = session
    data = entry.runtime_data
    job = asyncio.create_task(jobs.run())
    await asyncio.sleep(0)  # the job has started
    _frame(data.engine)
    await job
    await _settle()
    stream = [line for line in lights.log if line.endswith(" 255")]
    assert len(stream) == 2  # only the frame from before the shutdown
    assert len(lights.restored) == 2


async def test_stop_event_alone_still_ends_the_session_and_tries_to_restore(
    hass: HomeAssistant, session, caplog: pytest.LogCaptureFixture
) -> None:
    """The job did not run (it failed, or timed out): the old path is still there."""
    entry, _lights, _jobs = session
    with (
        caplog.at_level(logging.WARNING),
        patch("custom_components.hue_entertainment.entertainment.async_reproduce_state") as attempt,
    ):
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
    attempt.assert_called_once()
    assert not entry.runtime_data.engine.is_active


async def test_shutdown_job_without_a_session_does_nothing(hass: HomeAssistant, session) -> None:
    entry, lights, jobs = session
    await entry.runtime_data.api_server._set_entertainment_active(False)
    await _settle()
    sent = list(lights.log)
    await jobs.run()
    assert lights.log == sent
