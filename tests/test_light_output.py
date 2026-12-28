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

    async def __call__(self, _domain, service, data, blocking=True) -> None:
        self.calls.append({"service": service, **data})

    def to(self, light: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["entity_id"] == light]


async def _restore_nothing(*_args, **_kwargs) -> None:
    return None


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(_ent, "async_reproduce_state", _restore_nothing)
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
