"""A drain loop whose cancellation got lost must stop by itself.

The end of a session cancels its drain loop. The cancellation lands in the
light service call the loop is waiting on, and a handler that swallows it
makes that call return normally: the loop would carry on, next to the next
session's loop, sending colours of a session that is over. Hermetic, like
test_teardown_races.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextvars import ContextVar
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.engine_harness import EntertainmentEngine, LightMapping, scheduled_calls
from tests.engine_harness import const as _const
from tests.engine_harness import ent as _ent

ChannelColor = _ent.ChannelColor
RED = (0xFFFF, 0, 0)
GREEN = (0, 0xFFFF, 0)
BLUE = (0, 0, 0xFFFF)


# The drain loop a light call comes from. Each call runs in a task of its own,
# which inherits the context of the loop that made it.
_drain_loop: ContextVar[asyncio.Task | None] = ContextVar("drain_loop", default=None)


async def _as_drain_loop(coro: Coroutine[Any, Any, None]) -> None:
    _drain_loop.set(asyncio.current_task())
    await coro


class Lights:
    """Stand-in for the light service: records who called, and can hold a call."""

    def __init__(self) -> None:
        self.calls: list[tuple[asyncio.Task | None, str, tuple[int, ...]]] = []
        # One (gate, cancellations to swallow) per call to hold, in call order
        self.holds: list[tuple[asyncio.Event, int]] = []

    def hold_next(self, swallow: int = 0) -> asyncio.Event:
        gate = asyncio.Event()
        self.holds.append((gate, swallow))
        return gate

    async def __call__(self, _domain, _service, data, blocking=True) -> None:
        self.calls.append((_drain_loop.get(), data["entity_id"], tuple(data["rgb_color"])))
        if not self.holds:
            return
        gate, swallow = self.holds.pop(0)
        while not gate.is_set():
            try:
                await gate.wait()
            except asyncio.CancelledError:
                # What a badly behaved handler does: the cancellation is gone.
                # Only so many times, so that a failing test can still end.
                if swallow <= 0:
                    raise
                swallow -= 1

    def by(self, task: asyncio.Task | None) -> list[tuple[str, tuple[int, ...]]]:
        return [(entity, colour) for who, entity, colour in self.calls if who is task]


def _engine() -> tuple[EntertainmentEngine, Lights]:
    lights = Lights()
    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(
        _as_drain_loop(coro)
    )
    hass.services.async_call = lights
    hass.states.get = MagicMock(return_value=MagicMock(state="on"))
    mappings = [
        LightMapping(channel_id=1, entity_id="light.a"),
        LightMapping(channel_id=2, entity_id="light.b"),
    ]
    return EntertainmentEngine(hass, mappings), lights


def _frame(engine: EntertainmentEngine, colour: tuple[int, int, int]) -> None:
    engine.handle_channels(
        [ChannelColor(1, *colour), ChannelColor(2, *colour)], _const.COLOR_SPACE_RGB
    )


def _rgb8(colour: tuple[int, int, int]) -> tuple[int, ...]:
    return tuple(c >> 8 for c in colour)


async def _settle(turns: int = 10) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def _fast_and_clean(monkeypatch):
    monkeypatch.setattr(_ent, "DRAIN_STOP_TIMEOUT", 0.05)
    monkeypatch.setattr(_ent, "MIN_COMMAND_INTERVAL", 0)
    monkeypatch.setattr(_ent, "async_reproduce_state", _restore_nothing)
    scheduled_calls.clear()
    yield
    scheduled_calls.clear()


async def _restore_nothing(*_args, **_kwargs) -> None:
    return None


async def _session_with_a_command_in_flight(
    engine: EntertainmentEngine, lights: Lights, swallow: int = 1
) -> tuple[asyncio.Task, asyncio.Event]:
    """Start a session and leave its drain loop inside the call for light.a.

    That call swallows the cancellation the end of the session sends it.
    """
    held = lights.hold_next(swallow)
    await engine.async_snapshot_lights()
    _frame(engine, RED)
    await _settle()
    old = engine._drain_task
    assert lights.by(old) == [("light.a", _rgb8(RED))]
    return old, held


async def test_superseded_loop_sends_nothing_after_a_swallowed_cancellation():
    engine, lights = _engine()
    old, held = await _session_with_a_command_in_flight(engine, lights)

    await asyncio.wait_for(engine.async_restore_lights(), 2)  # gives up on the old loop
    assert not old.done()  # its cancellation was swallowed

    # The next session: its loop is held inside light.a too, so light.b's
    # slot is still waiting when the old loop gets control back.
    new_held = lights.hold_next()
    await engine.async_snapshot_lights()
    new = engine._drain_task
    assert new is not old
    _frame(engine, GREEN)
    await _settle()
    assert lights.by(new) == [("light.a", _rgb8(GREEN))]

    held.set()  # the old loop's call returns, as if it had succeeded
    await asyncio.wait_for(old, 2)

    assert lights.by(old) == [("light.a", _rgb8(RED))]  # nothing after the one in flight
    assert not new.done()

    new_held.set()
    await _settle()
    assert lights.by(new) == [("light.a", _rgb8(GREEN)), ("light.b", _rgb8(GREEN))]

    await engine.async_shutdown()


async def test_next_sessions_loop_is_unaffected_by_the_old_one_stopping():
    engine, lights = _engine()
    old, held = await _session_with_a_command_in_flight(engine, lights)
    await asyncio.wait_for(engine.async_restore_lights(), 2)
    await engine.async_snapshot_lights()
    new = engine._drain_task
    await _settle()  # the new loop is asleep, waiting for a frame

    _frame(engine, GREEN)  # wakes it...
    held.set()  # ...in the same turn as the old loop gets control back
    await asyncio.wait_for(old, 2)
    await _settle()

    # The frame was not lost to the old loop (slots, wake event), and the
    # engine still knows its loop is running.
    assert lights.by(new) == [("light.a", _rgb8(GREEN)), ("light.b", _rgb8(GREEN))]
    assert engine._drain_task is new and not new.done()
    assert engine._drain_running is True
    assert engine.status == "streaming"

    _frame(engine, BLUE)
    await _settle()
    assert lights.by(new)[2:] == [("light.a", _rgb8(BLUE)), ("light.b", _rgb8(BLUE))]
    assert lights.by(old) == [("light.a", _rgb8(RED))]

    await engine.async_shutdown()
    assert new.done()


async def test_stopped_loop_without_a_successor_sends_nothing_more():
    """No new session: a classic command must not be picked up by the old loop."""
    engine, lights = _engine()
    old, held = await _session_with_a_command_in_flight(engine, lights)
    await asyncio.wait_for(engine.async_restore_lights(), 2)
    assert engine.status == "idle"

    classic_held = lights.hold_next()
    engine.handle_light_command(2, {"on": True, "bri": 200})
    classic = engine._drain_task
    assert classic is not None and classic is not old
    held.set()
    await asyncio.wait_for(old, 2)
    await _settle()

    assert len(lights.by(old)) == 1
    assert engine._drain_running is True and engine.status == "classic"
    classic_held.set()
    classic.cancel()
    await asyncio.gather(classic, return_exceptions=True)


async def test_call_that_never_returns_holds_only_itself():
    """The case that cannot be bounded: the loop stays parked in that one call."""
    engine, lights = _engine()
    old, held = await _session_with_a_command_in_flight(engine, lights)
    await asyncio.wait_for(engine.async_restore_lights(), 2)

    await engine.async_snapshot_lights()
    new = engine._drain_task
    _frame(engine, GREEN)
    await _settle()

    assert not old.done()
    assert lights.by(old) == [("light.a", _rgb8(RED))]
    assert lights.by(new) == [("light.a", _rgb8(GREEN)), ("light.b", _rgb8(GREEN))]

    await asyncio.wait_for(engine.async_shutdown(), 2)
    held.set()  # let the test's own loop close cleanly
    await asyncio.wait_for(old, 2)
    assert len(lights.by(old)) == 1


async def test_cancellation_that_gets_through_still_stops_the_loop_at_once():
    engine, lights = _engine()
    old, _held = await _session_with_a_command_in_flight(engine, lights, swallow=0)
    await asyncio.wait_for(engine.async_restore_lights(), 2)
    assert old.done()
    assert lights.by(old) == [("light.a", _rgb8(RED))]
