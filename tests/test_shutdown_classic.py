"""async_shutdown() must stop a drain loop that runs without a session.

In classic mode (the TV drives the lights over REST) the drain loop runs with
no stream session. Unload and Home Assistant stopping go through
async_shutdown(): nothing may be sent once it has returned.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from tests.engine_harness import EntertainmentEngine, LightMapping, scheduled_calls
from tests.engine_harness import ent as _ent


async def _restore_nothing(*_args, **_kwargs) -> None:
    return None


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(_ent, "DRAIN_STOP_TIMEOUT", 0.05)
    monkeypatch.setattr(_ent, "async_reproduce_state", _restore_nothing)
    scheduled_calls.clear()
    yield
    scheduled_calls.clear()


def _engine(notify=None) -> tuple[EntertainmentEngine, list[str], asyncio.Event]:
    """An engine whose light calls each take a loop turn, or wait for the gate."""
    calls: list[str] = []
    gate = asyncio.Event()
    gate.set()

    async def call(_domain, _service, data, blocking=True) -> None:
        calls.append(data["entity_id"])
        await asyncio.sleep(0)
        await gate.wait()

    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    hass.services.async_call = call
    hass.states.get = MagicMock(return_value=MagicMock(state="on"))
    mappings = [
        LightMapping(channel_id=1, entity_id="light.a"),
        LightMapping(channel_id=2, entity_id="light.b"),
    ]
    return EntertainmentEngine(hass, mappings, notify), calls, gate


async def _settle(turns: int = 20) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


async def test_shutdown_stops_a_classic_loop_before_it_sends_anything():
    engine, calls, _gate = _engine()
    engine.handle_light_command(1, {"on": True, "bri": 100})
    engine.handle_light_command(2, {"on": True, "bri": 100})
    loop_task = engine._drain_task

    await engine.async_shutdown()

    assert loop_task.done()
    assert engine._drain_task is None and engine._drain_running is False
    assert engine.status == "idle"
    sent = list(calls)
    await _settle()
    assert calls == sent == []  # nothing after shutdown returned


async def test_shutdown_stops_a_classic_loop_in_the_middle_of_its_round():
    engine, calls, gate = _engine()
    gate.clear()
    engine.handle_light_command(1, {"on": True, "bri": 100})
    engine.handle_light_command(2, {"on": True, "bri": 100})
    await _settle()
    assert calls == ["light.a"]  # in flight, light.b still queued
    loop_task = engine._drain_task

    await asyncio.wait_for(engine.async_shutdown(), 2)

    assert loop_task.done()
    gate.set()
    await _settle()
    assert calls == ["light.a"]


async def test_shutdown_tells_listeners_the_classic_loop_is_gone():
    seen: list[str] = []
    engine, _calls, _gate = _engine(notify=lambda: seen.append(engine.status))
    engine.handle_light_command(1, {"on": True, "bri": 100})
    assert seen[-1] == "classic"

    await engine.async_shutdown()

    assert seen[-1] == "idle"


async def test_shutdown_with_a_classic_loop_that_swallows_its_cancellation_is_bounded():
    engine, calls, _gate = _engine()
    held = asyncio.Event()

    async def stubborn(_domain, _service, data, blocking=True) -> None:
        calls.append(data["entity_id"])
        swallow = 1
        while not held.is_set():
            try:
                await held.wait()
            except asyncio.CancelledError:
                if swallow <= 0:
                    raise
                swallow -= 1

    engine._hass.services.async_call = stubborn
    engine.handle_light_command(1, {"on": True, "bri": 100})
    engine.handle_light_command(2, {"on": True, "bri": 100})
    await _settle()
    loop_task = engine._drain_task

    await asyncio.wait_for(engine.async_shutdown(), 2)  # gives up on the loop

    assert not loop_task.done()
    held.set()
    await asyncio.wait_for(loop_task, 2)
    assert calls == ["light.a"]  # the one in flight, nothing after it


async def test_shutdown_with_nothing_running_is_a_no_op():
    seen: list[str] = []
    engine, calls, _gate = _engine(notify=lambda: seen.append("changed"))
    await engine.async_shutdown()
    assert calls == [] and seen == []


async def test_shutdown_still_ends_a_session_and_restores(monkeypatch):
    restored: list[list] = []

    async def restore(_hass, states, **_kwargs) -> None:
        restored.append(list(states))

    monkeypatch.setattr(_ent, "async_reproduce_state", restore)
    engine, _calls, _gate = _engine()
    await engine.async_snapshot_lights()
    loop_task = engine._drain_task
    await engine.async_shutdown()
    assert len(restored) == 1
    assert loop_task.done() and engine.status == "idle"
