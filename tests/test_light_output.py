"""What reaches the lights: which colours are sent, when, and how they fade.

The drain loop runs for real here, against a stand-in for the light service.
Hermetic, like test_drain_superseded.py.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.engine_harness import (
    EntertainmentEngine,
    LightMapping,
    no_tasks_left_behind,  # noqa: F401  (fixture)
    scheduled_calls,
)
from tests.engine_harness import const as _const
from tests.engine_harness import ent as _ent

RGB = _const.COLOR_SPACE_RGB
XY = _const.COLOR_SPACE_XY

pytestmark = pytest.mark.usefixtures("no_tasks_left_behind")


class Lights:
    """The light service and the lights' states."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.states: dict[str, str] = {}
        self.failing: set[str] = set()
        self.hanging: dict[str, asyncio.Event] = {}  # until the event is set
        self.finished: list[str] = []

    async def __call__(self, _domain, service, data, blocking=True) -> None:
        self.calls.append({"service": service, **data})
        if (gate := self.hanging.get(data["entity_id"])) is not None:
            await gate.wait()
        if data["entity_id"] in self.failing:
            raise RuntimeError("no answer from the light")
        self.finished.append(data["entity_id"])

    def to(self, light: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["entity_id"] == light]


async def _restore_nothing(*_args, **_kwargs) -> None:
    return None


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(_ent, "async_reproduce_state", _restore_nothing)
    monkeypatch.setattr(_ent, "MIN_COMMAND_INTERVAL", 0)  # but for the tests about it
    scheduled_calls.clear()
    yield
    scheduled_calls.clear()


async def _session(count: int = 1) -> tuple[EntertainmentEngine, Lights]:
    """An engine with a session running, for light.1 to light.<count>."""
    lights = Lights()
    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    hass.services.async_call = lights
    hass.states.get = lambda entity_id: MagicMock(state=lights.states.get(entity_id, "on"))
    engine = EntertainmentEngine(
        hass, [LightMapping(channel_id=i + 1, entity_id=f"light.{i + 1}") for i in range(count)]
    )
    await engine.async_snapshot_lights()
    return engine, lights


async def _grey(
    engine: EntertainmentEngine, level: int, space: int = RGB, light: int = 1, wait: float = 0.01
) -> None:
    """One frame of a grey of this level (0-255), and time for it to be sent."""
    value = level * 257
    colour = (20000, 20000, value) if space == XY else (value, value, value)
    engine.handle_channels([_ent.ChannelColor(light, *colour)], space)
    await asyncio.sleep(wait)


# ---------------------------------------------------------------------------
# Black
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("space", [RGB, XY])
async def test_fade_to_black_reaches_black(space):
    """The last step to black is small, and must not be dropped as such."""
    engine, lights = await _session()
    for level in (100, 12, 0):
        await _grey(engine, level, space)
    assert [call["brightness"] for call in lights.calls] == [100, 12, 0]


@pytest.mark.parametrize("space", [RGB, XY])
async def test_black_is_sent_once_and_noise_above_it_does_not_relight(space):
    engine, lights = await _session()
    for level in (100, 0, 0, 3, 0, 15, 0):
        await _grey(engine, level, space)
    assert [call["brightness"] for call in lights.calls] == [100, 0]
    await _grey(engine, 16, space)
    assert lights.calls[-1]["brightness"] == 16


@pytest.mark.parametrize("space", [RGB, XY])
async def test_dark_scene_is_followed_in_small_steps(space):
    engine, lights = await _session()
    for level in (100, 17, 16, 10, 9, 5, 2, 1):
        await _grey(engine, level, space)
    assert [call["brightness"] for call in lights.calls] == [100, 17, 10, 5, 0]


async def test_black_with_another_hue_is_still_black():
    """An XY frame's colour means nothing without brightness."""
    engine, lights = await _session()
    await _grey(engine, 0, XY)
    engine.handle_channels([_ent.ChannelColor(1, 40000, 10000, 0)], XY)
    await asyncio.sleep(0.01)
    assert len(lights.calls) == 1


# ---------------------------------------------------------------------------
# Fades
# ---------------------------------------------------------------------------


def _still_for(engine: EntertainmentEngine, seconds: float, light: int = 1) -> None:
    """As if nothing had been sent to this light for that long."""
    engine._mappings[light].last_sent -= seconds


@pytest.mark.parametrize("space", [RGB, XY])
async def test_cut_after_a_still_scene_is_fast(space):
    engine, lights = await _session()
    await _grey(engine, 50, space)
    _still_for(engine, 3)
    await _grey(engine, 250, space)
    assert lights.calls[-1]["transition"] == 0.1


async def test_cut_to_another_colour_of_the_same_brightness_is_fast():
    engine, lights = await _session()
    engine.handle_channels([_ent.ChannelColor(1, 40000, 20000, 50000)], XY)
    await asyncio.sleep(0.01)
    _still_for(engine, 3)
    engine.handle_channels([_ent.ChannelColor(1, 10000, 5000, 50000)], XY)
    await asyncio.sleep(0.01)
    assert lights.calls[-1]["transition"] == 0.1


@pytest.mark.parametrize("space", [RGB, XY])
async def test_small_change_after_a_while_keeps_its_slow_fade(space):
    """A slow drift of the picture sends a small step now and then: no jumps."""
    engine, lights = await _session()
    await _grey(engine, 50, space)
    _still_for(engine, 1.2)
    await _grey(engine, 70, space)
    assert lights.calls[-1]["transition"] == 1.2


async def test_big_change_in_a_moving_scene_fades_over_its_wait():
    """With many lights a colour waits its turn: the fade covers that time."""
    engine, lights = await _session()
    await _grey(engine, 50)
    mapping = engine._mappings[1]
    engine.handle_channels([_ent.ChannelColor(1, 200 * 257, 0, 0)], RGB)
    mapping.last_sent -= 0.7
    mapping.waiting_since -= 0.7
    engine.handle_channels([_ent.ChannelColor(1, 250 * 257, 0, 0)], RGB)  # still waiting
    await asyncio.sleep(0.01)
    assert lights.calls[-1]["rgb_color"] == [250, 0, 0]
    assert lights.calls[-1]["transition"] == 0.7


# ---------------------------------------------------------------------------
# Colours that did not make it
# ---------------------------------------------------------------------------


async def test_light_back_from_unavailable_gets_its_colour_on_a_still_picture():
    engine, lights = await _session()
    lights.states["light.1"] = "unavailable"
    for _ in range(3):
        await _grey(engine, 200)
    assert lights.calls == []
    lights.states["light.1"] = "on"
    for _ in range(3):
        await _grey(engine, 200)
    assert [(call["brightness"], call["transition"]) for call in lights.calls] == [(200, 0)]


async def test_failed_command_is_sent_again_on_a_still_picture(monkeypatch):
    monkeypatch.setattr(_ent, "RETRY_MIN", 0.05)
    engine, lights = await _session()
    lights.failing.add("light.1")
    await _grey(engine, 200)
    lights.failing.clear()
    await _grey(engine, 200)
    assert len(lights.calls) == 1  # not at once
    await asyncio.sleep(0.1)  # no other frame needed
    await _grey(engine, 200)
    assert [call["brightness"] for call in lights.calls] == [200, 200]


async def test_retries_of_a_failing_light_are_spaced_out_and_cost_the_others_nothing(monkeypatch):
    monkeypatch.setattr(_ent, "RETRY_MIN", 0.04)
    monkeypatch.setattr(_ent, "RETRY_MAX", 0.1)
    engine, lights = await _session(2)
    lights.failing.add("light.1")
    for turn in range(40):
        await _grey(engine, 200, light=1, wait=0)
        await _grey(engine, 100 if turn % 2 else 200, light=2)
    # 40 frames in some 0.4 s: at 0, then after 0.04, 0.08, 0.1, 0.1... s
    assert 3 <= len(lights.to("light.1")) <= 10
    assert len(lights.to("light.2")) >= 20


async def test_delay_between_retries_starts_over_after_a_success(monkeypatch):
    monkeypatch.setattr(_ent, "RETRY_MIN", 0.01)
    engine, lights = await _session()
    lights.failing.add("light.1")
    for _ in range(6):
        await _grey(engine, 200)
    assert engine._mappings[1].failures > 1
    lights.failing.clear()
    async with asyncio.timeout(2):
        while engine._mappings[1].failures:
            await _grey(engine, 200)


async def test_a_light_that_fails_for_hours_is_still_tried(monkeypatch):
    engine, lights = await _session()
    lights.failing.add("light.1")
    engine._mappings[1].failures = 5000
    await _grey(engine, 200)
    assert engine._mappings[1].failures == 5001
    assert not engine._drain_task.done()


async def test_classic_command_does_not_wait_for_a_retry():
    engine, lights = await _session()
    lights.failing.add("light.1")
    await _grey(engine, 200)
    engine.handle_light_command(1, {"on": False})
    await asyncio.sleep(0.01)
    assert [call["service"] for call in lights.calls] == ["turn_on", "turn_off"]


async def test_failed_classic_command_is_not_repeated(monkeypatch):
    """The TV sends the next one by itself; a late repeat could undo it."""
    monkeypatch.setattr(_ent, "RETRY_MIN", 0.01)
    engine, lights = await _session()
    lights.failing.add("light.1")
    engine.handle_light_command(1, {"on": True, "bri": 100})
    await asyncio.sleep(0.05)
    assert len(lights.calls) == 1


# ---------------------------------------------------------------------------
# A light that does not answer
# ---------------------------------------------------------------------------


@pytest.fixture
def quick_timeout(monkeypatch):
    monkeypatch.setattr(_ent, "COMMAND_TIMEOUT", 0.05)


async def test_hanging_light_holds_the_others_up_only_once(quick_timeout, caplog):
    engine, lights = await _session(2)
    gate = lights.hanging["light.1"] = asyncio.Event()
    for turn in range(20):
        await _grey(engine, 50 + 10 * turn, light=1, wait=0)
        await _grey(engine, 200 if turn % 2 else 100, light=2)
    assert len(lights.to("light.1")) == 1  # nothing more while it hangs
    assert len(lights.to("light.2")) >= 10
    assert caplog.text.count("light.1 has not answered") == 1

    await _grey(engine, 10, light=1)
    lights.hanging.clear()
    gate.set()
    await asyncio.sleep(0.02)  # no frame needed: its latest colour is waiting
    assert [call["brightness"] for call in lights.to("light.1")] == [50, 10]


async def test_commands_still_go_out_one_at_a_time():
    engine, lights = await _session(2)
    gate = lights.hanging["light.1"] = asyncio.Event()
    await _grey(engine, 200, light=1)
    await _grey(engine, 200, light=2)
    assert lights.to("light.2") == []  # well within the time limit
    gate.set()
    await asyncio.sleep(0.01)
    assert len(lights.to("light.2")) == 1


async def test_late_failure_is_retried(quick_timeout, monkeypatch):
    monkeypatch.setattr(_ent, "RETRY_MIN", 0.02)
    engine, lights = await _session()
    gate = lights.hanging["light.1"] = asyncio.Event()
    lights.failing.add("light.1")
    await _grey(engine, 200, wait=0.1)
    gate.set()
    await asyncio.sleep(0.01)
    lights.failing.clear()
    await asyncio.sleep(0.03)
    await _grey(engine, 200)
    assert [call["brightness"] for call in lights.calls] == [200, 200]


async def test_end_of_session_takes_a_hanging_command_with_it(quick_timeout):
    """Nothing of the session may reach a light after its restore."""
    engine, lights = await _session()
    gate = lights.hanging["light.1"] = asyncio.Event()
    await _grey(engine, 200, wait=0.1)
    loop_task = engine._drain_task
    await asyncio.wait_for(engine.async_restore_lights(), 1)
    assert loop_task.done()
    gate.set()
    await asyncio.sleep(0.01)
    assert lights.finished == []


async def test_next_session_is_not_held_back_by_a_light_that_hung_in_the_last(quick_timeout):
    engine, lights = await _session()
    lights.hanging["light.1"] = asyncio.Event()
    await _grey(engine, 200, wait=0.1)
    await engine.async_restore_lights()
    lights.hanging.clear()
    await engine.async_snapshot_lights()
    await _grey(engine, 200)
    assert lights.finished == ["light.1"]


async def test_classic_loop_does_not_go_idle_under_a_hanging_command(quick_timeout, monkeypatch):
    monkeypatch.setattr(_ent, "CLASSIC_DRAIN_IDLE", 0.03)
    engine, lights = await _session()
    await engine.async_restore_lights()
    gate = lights.hanging["light.1"] = asyncio.Event()
    engine.handle_light_command(1, {"on": True})
    await asyncio.sleep(0.2)
    assert engine.status == "classic" and lights.finished == []
    gate.set()
    await asyncio.sleep(0.15)
    assert engine.status == "idle" and lights.finished == ["light.1"]


# ---------------------------------------------------------------------------
# A light service that returns at once
# ---------------------------------------------------------------------------


async def test_commands_to_a_light_keep_a_minimum_distance(monkeypatch):
    monkeypatch.setattr(_ent, "MIN_COMMAND_INTERVAL", 0.05)
    engine, lights = await _session(2)
    start = asyncio.get_running_loop().time()
    for turn in range(40):
        for light in (1, 2):
            await _grey(engine, 200 if turn % 2 else 100, light=light, wait=0)
        await asyncio.sleep(0.005)
    elapsed = asyncio.get_running_loop().time() - start
    for light in ("light.1", "light.2"):
        assert 3 <= len(lights.to(light)) <= elapsed / 0.05 + 1


async def test_last_colour_before_a_still_picture_is_not_lost_to_the_distance(monkeypatch):
    monkeypatch.setattr(_ent, "MIN_COMMAND_INTERVAL", 0.05)
    engine, lights = await _session()
    for level in (50, 100, 250):
        await _grey(engine, level, wait=0.005)
    assert [call["brightness"] for call in lights.calls] == [50]
    await asyncio.sleep(0.08)  # no other frame
    assert [call["brightness"] for call in lights.calls] == [50, 250]


async def test_classic_commands_keep_the_distance_too(monkeypatch):
    monkeypatch.setattr(_ent, "MIN_COMMAND_INTERVAL", 0.05)
    engine, lights = await _session()
    engine.handle_light_command(1, {"on": True})
    await asyncio.sleep(0.01)
    engine.handle_light_command(1, {"on": False})
    await asyncio.sleep(0.01)
    assert len(lights.calls) == 1
    await asyncio.sleep(0.06)
    assert [call["service"] for call in lights.calls] == ["turn_on", "turn_off"]


# ---------------------------------------------------------------------------
# The event history
# ---------------------------------------------------------------------------


def _events(engine: EntertainmentEngine) -> list[str]:
    return [event.split(" ", 1)[1] for event in engine._history.as_list()]


async def test_history_has_changes_only(quick_timeout, monkeypatch):
    monkeypatch.setattr(_ent, "RETRY_MIN", 0)
    engine, lights = await _session()
    lights.failing.add("light.1")
    for level in (50, 100, 150):
        await _grey(engine, level)
    lights.failing.clear()
    for level in (50, 100):
        await _grey(engine, level)
    engine.last_frame_time -= 3
    await _grey(engine, 200)
    await engine.async_restore_lights("stream closed")
    assert _events(engine) == [
        "session started",
        "light.1 failed to take a command",
        "light.1 takes commands again",
        "no colours for 3.0 s",
        "session ended (stream closed): 6 frames, 6 commands",
    ]


def test_history_keeps_the_latest():
    history = _ent.EventHistory()
    for number in range(100):
        history.add(str(number))
    events = [event.split(" ", 1)[1] for event in history.as_list()]
    assert events == [str(number) for number in range(36, 100)]


# ---------------------------------------------------------------------------
# Lights switched off by somebody else
# ---------------------------------------------------------------------------


@pytest.fixture
def restored(monkeypatch) -> list[str]:
    """The lights put back at the end of a session."""
    lights: list[str] = []

    async def reproduce(_hass, states, **_kwargs) -> None:
        lights.extend(state.entity_id for state in states)

    monkeypatch.setattr(_ent, "async_reproduce_state", reproduce)
    return lights


def _with_names(engine: EntertainmentEngine) -> None:
    engine._saved_states = [
        MagicMock(state="on", entity_id=m.entity_id) for m in engine._mappings.values()
    ]


@pytest.fixture
def quick_reports(monkeypatch):
    monkeypatch.setattr(_ent, "STATE_REPORT_DELAY", 0.05)


def _sent(lights: Lights, light: str = "light.1") -> list[Any]:
    """Each command to a light: its brightness, or "off"."""
    return [call.get("brightness", "off") for call in lights.to(light)]


async def test_light_switched_off_is_left_alone_until_switched_on(restored, quick_reports):
    engine, lights = await _session(2)
    _with_names(engine)
    for light in (1, 2):
        await _grey(engine, 100, light=light)
    await asyncio.sleep(0.06)
    engine.handle_light_state("light.1", "on", "off")
    for light in (1, 2):
        await _grey(engine, 200, light=light)
    assert _sent(lights) == [100]
    assert _sent(lights, "light.2") == [100, 200]
    assert engine.stats["switched_off_lights"] == ["light.1"]

    engine.handle_light_state("light.1", "off", "on")
    await _grey(engine, 200, light=1)
    assert _sent(lights) == [100, 200]

    engine.handle_light_state("light.1", "on", "off")
    await engine.async_restore_lights()
    assert restored == ["light.2"]
    assert engine.stats["switched_off_lights"] == []  # for this session only


async def test_colour_still_queued_elsewhere_does_not_bring_the_light_back(quick_reports):
    """A service that returns at once: the light gets the colour some time later."""
    engine, lights = await _session()
    await _grey(engine, 100)
    engine.handle_light_state("light.1", "on", "off")
    engine.handle_light_state("light.1", "off", "on")  # the colour arrives
    await _grey(engine, 200)
    engine.handle_light_state("light.1", "on", "off")  # and our "off"
    await asyncio.sleep(0.06)
    await _grey(engine, 200)
    assert _sent(lights) == [100, "off"]


@pytest.mark.parametrize("under_way", [True, False])
async def test_off_and_soon_on_again_rejoins(quick_reports, under_way):
    engine, lights = await _session()
    gate = asyncio.Event()
    if under_way:
        lights.hanging["light.1"] = gate
    await _grey(engine, 100)
    engine.handle_light_state("light.1", "on", "off")
    lights.hanging.clear()
    gate.set()
    await asyncio.sleep(0.02)
    engine.handle_light_state("light.1", "off", "on")
    await _grey(engine, 200)
    assert _sent(lights) == [100, "off"]  # can't tell yet
    await asyncio.sleep(0.06)
    await _grey(engine, 200)
    assert _sent(lights) == [100, "off", 200]


async def test_light_switched_off_as_the_session_ends_stays_off(restored):
    engine, lights = await _session(2)
    _with_names(engine)
    await _grey(engine, 100, light=2)
    lights.hanging["light.1"] = asyncio.Event()
    await _grey(engine, 100, light=1)
    engine.handle_light_state("light.1", "on", "off")
    lights.hanging.clear()
    await engine.async_restore_lights()
    assert lights.calls[-1] == {"service": "turn_off", "entity_id": ["light.1"]}
    assert restored == ["light.2"]


async def test_session_ending_on_a_black_command_forgets_it(quick_reports, monkeypatch):
    monkeypatch.setattr(_ent, "DRAIN_STOP_TIMEOUT", 0.01)
    monkeypatch.setattr(_ent, "RESTORE_TRANSITION", 0)
    monkeypatch.setattr(_ent, "RESTORE_TIMEOUT", 0)
    engine, lights = await _session()
    lights.hanging["light.1"] = asyncio.Event()
    await _grey(engine, 0)
    await engine.async_restore_lights()
    lights.hanging.clear()
    await engine.async_snapshot_lights()
    await _grey(engine, 100)
    await asyncio.sleep(0.06)
    engine.handle_light_state("light.1", "on", "off")
    assert engine.stats["switched_off_lights"] == ["light.1"]


async def test_power_cut_during_a_still_picture():
    engine, lights = await _session()
    await _grey(engine, 200)
    engine.handle_light_state("light.1", "on", "unavailable")
    engine.handle_light_state("light.1", "unavailable", "on")
    await _grey(engine, 200)
    assert _sent(lights) == [200, 200]


async def test_light_the_session_never_drove_is_not_restored(restored):
    engine, _lights = await _session(2)
    _with_names(engine)
    await _grey(engine, 100, light=2)
    await engine.async_restore_lights()
    assert restored == ["light.2"]


async def test_colour_waiting_for_a_light_switched_off_is_dropped(monkeypatch):
    monkeypatch.setattr(_ent, "MIN_COMMAND_INTERVAL", 0.05)
    engine, lights = await _session()
    await _grey(engine, 100)
    await _grey(engine, 200)  # waits for the minimum distance
    engine.handle_light_state("light.1", "on", "off")
    await asyncio.sleep(0.08)
    assert _sent(lights) == [100, "off"]


async def test_command_under_way_does_not_leave_the_light_on():
    engine, lights = await _session()
    gate = lights.hanging["light.1"] = asyncio.Event()
    await _grey(engine, 200)
    engine.handle_light_state("light.1", "on", "off")
    lights.hanging.clear()
    gate.set()
    engine.handle_light_state("light.1", "off", "on")  # the command has landed
    await asyncio.sleep(0.02)
    assert [call["service"] for call in lights.calls] == ["turn_on", "turn_off"]
    engine.handle_light_state("light.1", "on", "off")  # and so has the second
    await _grey(engine, 100)
    assert len(lights.calls) == 2


async def test_off_of_our_own_is_not_somebody_elses(quick_reports):
    engine, lights = await _session()
    await _grey(engine, 100)
    await _grey(engine, 0)
    engine.handle_light_state("light.1", "on", "off")
    await _grey(engine, 100)
    engine.handle_light_state("light.1", "off", "on")
    engine.handle_light_state("light.1", "on", "off")  # a late report
    await _grey(engine, 200)
    assert [call["brightness"] for call in lights.calls] == [100, 0, 100, 200]

    await asyncio.sleep(0.2)
    engine.handle_light_state("light.1", "on", "off")
    await _grey(engine, 100)
    assert len(lights.calls) == 4


async def test_light_back_from_a_power_cut_follows_again():
    engine, lights = await _session()
    await _grey(engine, 100)
    engine.handle_light_state("light.1", "on", "unavailable")
    engine.handle_light_state("light.1", "unavailable", "off")
    await _grey(engine, 200)
    assert [call["brightness"] for call in lights.calls] == [100, 200]


async def test_restore_of_the_last_session_switches_nothing_off_for_good():
    """A light that was off before is switched off again as the next session starts."""
    engine, lights = await _session()
    _with_names(engine)
    await _grey(engine, 100)
    await engine.async_restore_lights()
    await engine.async_snapshot_lights()
    engine.handle_light_state("light.1", "on", "off")
    await _grey(engine, 200)
    assert lights.calls[-1]["brightness"] == 200


async def test_light_left_alone_is_in_the_next_snapshot(monkeypatch):
    """The next session starts while the lights of the last are on their way back."""
    gate = asyncio.Event()

    async def slow(*_args, **_kwargs) -> None:
        await gate.wait()

    monkeypatch.setattr(_ent, "async_reproduce_state", slow)
    engine, _lights = await _session(2)
    _with_names(engine)
    for light in (1, 2):
        await _grey(engine, 100, light=light)
    engine.handle_light_state("light.1", "on", "off")
    ending = asyncio.create_task(engine.async_restore_lights())
    await asyncio.sleep(0.01)
    await engine.async_snapshot_lights()
    assert len(engine._saved_states) == 2
    gate.set()
    await ending
