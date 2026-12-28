"""A stream frame that reaches the engine outside a session must never be sent.

Frames are handed to the engine one event-loop turn after they are received,
so the TV's last frame can arrive after the session has ended and its slots
were reset. Left in a slot, it would be sent by the next classic-mode drain
loop, minutes or hours later. Hermetic, like test_teardown_races.py.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from tests.engine_harness import EntertainmentEngine, LightMapping, scheduled_calls
from tests.engine_harness import const as _const
from tests.engine_harness import ent as _ent

ChannelColor = _ent.ChannelColor
RED = (0xFFFF, 0, 0)
GREEN = (0, 0xFFFF, 0)


async def _restore_nothing(*_args, **_kwargs) -> None:
    return None


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(_ent, "async_reproduce_state", _restore_nothing)
    scheduled_calls.clear()
    yield
    scheduled_calls.clear()


def _engine() -> tuple[EntertainmentEngine, list[tuple[str, dict]]]:
    calls: list[tuple[str, dict]] = []

    async def call(_domain, service, data, blocking=True) -> None:
        calls.append((service, dict(data)))
        await asyncio.sleep(0)

    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    hass.services.async_call = call
    hass.states.get = MagicMock(return_value=MagicMock(state="on"))
    mappings = [
        LightMapping(channel_id=1, entity_id="light.a"),
        LightMapping(channel_id=2, entity_id="light.b"),
    ]
    return EntertainmentEngine(hass, mappings), calls


def _frame(engine: EntertainmentEngine, colour: tuple[int, int, int]) -> None:
    engine.handle_channels(
        [ChannelColor(1, *colour), ChannelColor(2, *colour)], _const.COLOR_SPACE_RGB
    )


async def _settle(turns: int = 20) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


def _entities(calls: list[tuple[str, dict]]) -> list[str]:
    return [data["entity_id"] for _service, data in calls]


async def test_frame_after_the_session_ended_is_not_sent_by_a_later_classic_loop():
    engine, calls = _engine()
    await engine.async_snapshot_lights()
    _frame(engine, RED)
    await _settle()
    await engine.async_restore_lights()
    during_session = len(calls)

    _frame(engine, GREEN)  # was still on its way when the session ended
    await _settle()
    assert calls[during_session:] == []

    # Much later the TV drives light.a alone, in classic mode
    engine.handle_light_command(1, {"on": True, "bri": 100})
    await _settle()

    after = calls[during_session:]
    assert _entities(after) == ["light.a"]  # light.b does not get the old stream colour
    assert "rgb_color" not in after[0][1]
    assert after[0][1]["brightness"] == 100
    await engine.async_shutdown()


async def test_frame_without_a_session_is_not_sent_by_a_running_classic_loop():
    engine, calls = _engine()
    engine.handle_light_command(1, {"on": True, "bri": 100})
    await _settle()
    assert _entities(calls) == ["light.a"]
    assert engine.status == "classic"

    _frame(engine, GREEN)  # wakes the classic loop
    await _settle()

    assert _entities(calls) == ["light.a"]
    await engine.async_shutdown()


async def test_stray_frame_does_not_replace_a_classic_command_waiting_to_be_sent():
    engine, calls = _engine()
    engine.handle_light_command(1, {"on": True, "bri": 100})  # queued, loop not yet run
    _frame(engine, GREEN)
    await _settle()

    assert _entities(calls) == ["light.a"]
    assert calls[0][1]["brightness"] == 100
    assert "rgb_color" not in calls[0][1]
    await engine.async_shutdown()


async def test_stray_frame_leaves_nothing_for_the_next_session():
    engine, calls = _engine()
    _frame(engine, GREEN)
    await engine.async_snapshot_lights()
    await _settle()
    assert calls == []  # the new session starts from its own frames

    _frame(engine, RED)
    await _settle()
    assert _entities(calls) == ["light.a", "light.b"]
    assert all(data["rgb_color"] == [255, 0, 0] for _service, data in calls)
    await engine.async_shutdown()


async def test_frames_of_a_session_are_sent_as_before_alongside_classic_commands(monkeypatch):
    monkeypatch.setattr(_ent, "MIN_COMMAND_INTERVAL", 0)
    engine, calls = _engine()
    await engine.async_snapshot_lights()
    _frame(engine, RED)
    await _settle()
    assert _entities(calls) == ["light.a", "light.b"]
    engine.handle_light_command(1, {"on": True, "bri": 100})
    await _settle()
    assert _entities(calls) == ["light.a", "light.b", "light.a"]
    await engine.async_shutdown()
