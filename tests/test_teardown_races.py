"""Session teardown racing with what can happen around it: a new session, a
second teardown, a release, a drain loop that won't stop.

Hermetic, like test_restore_cancellation.py. The light restore is a stand-in
that records what it was asked to restore and finishes when told to.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.engine_harness import EntertainmentEngine, LightMapping, scheduled_calls
from tests.engine_harness import const as _const
from tests.engine_harness import ent as _ent

ChannelColor = _ent.ChannelColor
BEFORE = MagicMock(state="on", name="the room before the session")
STREAM = MagicMock(state="on", name="a colour the stream left on the light")


def _engine(states: dict[str, MagicMock]) -> tuple[EntertainmentEngine, MagicMock]:
    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    hass.services.async_call = AsyncMock()
    hass.states.get = MagicMock(side_effect=lambda entity_id: states[entity_id])
    mappings = [LightMapping(channel_id=i + 1, entity_id=e) for i, e in enumerate(states)]
    return EntertainmentEngine(hass, mappings), hass


class Restores:
    """Stand-in for async_reproduce_state: one gate per call."""

    def __init__(self) -> None:
        self.targets: list[list] = []
        self.gates: list[asyncio.Event] = []
        self.completed: list[int] = []
        self.cancelled: list[int] = []

    async def __call__(self, _hass, states, **_kwargs) -> None:
        index = len(self.gates)
        gate = asyncio.Event()
        self.gates.append(gate)
        self.targets.append(list(states))
        try:
            await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(index)
            raise
        self.completed.append(index)

    async def started(self, count: int) -> None:
        while len(self.gates) < count:
            await asyncio.sleep(0)

    def finish_all(self) -> None:
        for gate in self.gates:
            gate.set()


@pytest.fixture
def restores(monkeypatch) -> Restores:
    fake = Restores()
    monkeypatch.setattr(_ent, "async_reproduce_state", fake)
    return fake


@pytest.fixture(autouse=True)
def _clear_scheduled_calls():
    scheduled_calls.clear()
    yield
    scheduled_calls.clear()


async def _settle(turns: int = 10) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


class TestSessionStartingWhileTheDrainLoopStops:
    """stop, then start before the old drain loop has unwound."""

    async def _stop_then_start(self, restores):
        states = {"light.a": BEFORE}
        engine, hass = _engine(states)
        await engine.async_snapshot_lights()
        await asyncio.sleep(0)  # the drain loop takes its first step
        old_drain = engine._drain_task
        stopping = asyncio.create_task(engine.async_restore_lights())
        await asyncio.sleep(0)  # the teardown now waits for the cancelled drain loop
        assert not old_drain.done()
        states["light.a"] = STREAM
        await engine.async_snapshot_lights()
        return engine, hass, old_drain, stopping

    async def test_new_session_takes_the_real_before_as_its_snapshot(self, restores):
        engine, _, _, stopping = await self._stop_then_start(restores)
        assert engine._saved_states == [BEFORE]
        restores.finish_all()
        await _settle()
        restores.finish_all()
        await stopping

    async def test_old_teardown_leaves_the_new_session_whole(self, restores):
        engine, hass, old_drain, stopping = await self._stop_then_start(restores)
        new_drain = engine._drain_task
        assert new_drain is not None and new_drain is not old_drain
        await restores.started(1)  # the old teardown has resumed and is restoring
        restores.finish_all()
        await stopping
        await _settle()

        assert old_drain.done()
        assert engine.is_active
        assert engine._drain_task is new_drain and not new_drain.done()
        assert engine._drain_running is True
        assert engine.status == "streaming"
        assert engine._saved_states == [BEFORE]

        # ...and it still drives the lights
        engine.handle_channels([ChannelColor(1, 0xFFFF, 0, 0)], _const.COLOR_SPACE_RGB)
        await _settle()
        assert hass.services.async_call.await_count == 1

        # ...and puts the room back at its own end
        ending = asyncio.create_task(engine.async_restore_lights())
        await restores.started(2)
        restores.finish_all()
        await ending
        assert restores.targets == [[BEFORE], [BEFORE]]
        assert engine._drain_running is False
        assert engine.status == "idle"

    async def test_new_session_keeps_its_own_frame_count(self, restores):
        engine, _, _, stopping = await self._stop_then_start(restores)
        engine.handle_channels([ChannelColor(1, 0xFFFF, 0, 0)], _const.COLOR_SPACE_RGB)
        await restores.started(1)
        restores.finish_all()
        await stopping
        assert engine.stats["session_frames_received"] == 1


async def test_classic_command_after_a_teardown_gets_a_fresh_drain_loop(restores):
    """The detached loop unwinding late must not mark the new one as stopped."""
    engine, hass = _engine({"light.a": BEFORE})
    await engine.async_snapshot_lights()
    await asyncio.sleep(0)
    old_drain = engine._drain_task
    stopping = asyncio.create_task(engine.async_restore_lights())
    await asyncio.sleep(0)
    engine.handle_light_command(1, {"on": True, "bri": 200})
    classic_drain = engine._drain_task
    assert classic_drain is not None and classic_drain is not old_drain
    restores.finish_all()
    await restores.started(1)
    restores.finish_all()
    await stopping
    await _settle()
    assert engine._drain_running is True and not classic_drain.done()
    assert engine.status == "classic"
    classic_drain.cancel()
    await asyncio.gather(classic_drain, return_exceptions=True)
