"""Session teardown racing with what can happen around it: a new session, a
second teardown, a release, a drain loop that won't stop.

Hermetic, like test_restore_cancellation.py. The light restore is a stand-in
that records what it was asked to restore and finishes when told to.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.engine_harness import (
    EntertainmentEngine,
    LightMapping,
    no_tasks_left_behind,  # noqa: F401  (fixture)
    scheduled_calls,
)
from tests.engine_harness import const as _const
from tests.engine_harness import ent as _ent

ChannelColor = _ent.ChannelColor
BEFORE = MagicMock(state="on", entity_id="light.a", name="the room before the session")
STREAM = MagicMock(state="on", entity_id="light.a", name="a colour the stream left on the light")


def _engine(states: dict[str, MagicMock]) -> tuple[EntertainmentEngine, MagicMock]:
    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    hass.services.async_call = AsyncMock()
    hass.states.get = MagicMock(side_effect=lambda entity_id: states[entity_id])
    mappings = [LightMapping(channel_id=i + 1, entity_id=e) for i, e in enumerate(states)]
    engine = EntertainmentEngine(hass, mappings)
    start = engine.async_snapshot_lights

    async def start_and_drive_the_lights() -> None:
        """Only what a session has sent a command is restored after it."""
        await start()
        for mapping in mappings:
            mapping.touched = True

    engine.async_snapshot_lights = start_and_drive_the_lights
    return engine, hass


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


pytestmark = pytest.mark.usefixtures("no_tasks_left_behind")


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


class TestDrainLoopThatWillNotStop:
    async def _stubborn_engine(self, monkeypatch):
        monkeypatch.setattr(_ent, "DRAIN_STOP_TIMEOUT", 0.05)
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()
        release = asyncio.Event()

        async def stubborn() -> None:
            while not release.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()

        engine._drain_task.cancel()
        engine._drain_task = asyncio.create_task(stubborn())
        await asyncio.sleep(0)
        return engine, engine._drain_task, release

    async def test_restore_goes_ahead_and_says_so(self, restores, monkeypatch, caplog):
        engine, zombie, release = await self._stubborn_engine(monkeypatch)
        with caplog.at_level(logging.ERROR):
            ending = asyncio.create_task(engine.async_restore_lights())
            await asyncio.wait_for(restores.started(1), 2)
            restores.finish_all()
            await asyncio.wait_for(ending, 2)
        assert restores.targets == [[BEFORE]]
        assert "did not stop" in caplog.text
        assert engine.status == "idle"
        release.set()
        await zombie

    async def test_next_session_is_not_held_up(self, restores, monkeypatch):
        engine, zombie, release = await self._stubborn_engine(monkeypatch)
        ending = asyncio.create_task(engine.async_restore_lights())
        await asyncio.sleep(0)
        await engine.async_snapshot_lights()  # while the old loop still refuses
        assert engine.is_active and engine._drain_task is not zombie
        await asyncio.wait_for(restores.started(1), 2)
        restores.finish_all()
        await asyncio.wait_for(ending, 2)
        assert engine._drain_running is True
        release.set()
        await zombie
        engine._drain_task.cancel()
        await asyncio.gather(engine._drain_task, return_exceptions=True)


class TestTeardownTaskItself:
    async def test_cancelled_while_waiting_for_the_drain_loop(self, restores):
        """Not the drain loop's cancellation: it gets through, and nothing is left half-set."""
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()
        await asyncio.sleep(0)
        caller = asyncio.create_task(engine.async_restore_lights())
        await asyncio.sleep(0)  # the teardown waits for the drain loop
        teardown = engine._teardown_task
        assert not teardown.done()

        teardown.cancel()
        await asyncio.gather(caller, return_exceptions=True)

        assert teardown.cancelled() and caller.cancelled()
        assert restores.targets == []  # never got as far as the restore
        assert engine._restoring is None  # no later session adopts a restore that isn't coming
        assert engine.status == "idle"
        assert engine._drain_task is None and engine._drain_running is False

        await engine.async_snapshot_lights()  # the engine still works
        assert engine._saved_states == [BEFORE]
        ending = asyncio.create_task(engine.async_restore_lights())
        await restores.started(1)
        restores.finish_all()
        await ending

    async def test_failure_is_logged_even_when_the_caller_is_gone(
        self, restores, monkeypatch, caplog
    ):
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()
        gate = asyncio.Event()

        async def failing(*_args) -> None:
            await gate.wait()
            raise RuntimeError("teardown broke")

        monkeypatch.setattr(engine, "_async_teardown", failing)
        caller = asyncio.create_task(engine.async_restore_lights())
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        with caplog.at_level(logging.ERROR):
            gate.set()
            await _settle()
        assert "Ending the entertainment session failed" in caplog.text
        assert "teardown broke" in caplog.text

    async def test_failure_still_reaches_a_caller_that_is_waiting(self, restores, monkeypatch):
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()

        async def failing(*_args) -> None:
            raise RuntimeError("teardown broke")

        monkeypatch.setattr(engine, "_async_teardown", failing)
        with pytest.raises(RuntimeError, match="teardown broke"):
            await engine.async_restore_lights()
        await _settle()


class TestOverlappingTeardowns:
    """stop, start while the restore is on its way, stop again."""

    async def _two_teardowns(self, restores):
        states = {"light.a": BEFORE}
        engine, _ = _engine(states)
        await engine.async_snapshot_lights()
        await asyncio.sleep(0)
        first = asyncio.create_task(engine.async_restore_lights())
        await restores.started(1)
        states["light.a"] = STREAM
        await engine.async_snapshot_lights()  # adopts the restore in flight as its "before"
        assert engine._saved_states == [BEFORE]
        await asyncio.sleep(0)
        second = asyncio.create_task(engine.async_restore_lights())
        await restores.started(2)
        return engine, states, first, second

    async def test_the_newer_restore_replaces_the_older_one(self, restores):
        engine, _, first, second = await self._two_teardowns(restores)
        await first  # gave way
        assert restores.cancelled == [0]
        assert not second.done()
        assert restores.targets == [[BEFORE], [BEFORE]]
        restores.finish_all()
        await second
        assert restores.completed == [1]

    async def test_restore_target_stays_until_the_restore_in_flight_lands(self, restores):
        engine, states, first, second = await self._two_teardowns(restores)
        await first
        # The older teardown is over; the lights are still on their way back.
        assert engine._restoring == [BEFORE]
        states["light.a"] = STREAM
        await engine.async_snapshot_lights()
        assert engine._saved_states == [BEFORE]  # not the stream's colours
        restores.finish_all()
        await second
        assert engine._restoring is None
        third = asyncio.create_task(engine.async_restore_lights())
        await restores.started(3)
        restores.finish_all()
        await third
        assert restores.targets[-1] == [BEFORE]
        assert engine._restoring is None


class TestReleaseWhileRestoring:
    """release(): the caller's sweep is the truth, also against a restore already begun."""

    async def test_release_calls_off_the_restore_in_flight(self, restores):
        states = {"light.a": BEFORE}
        engine, _ = _engine(states)
        await engine.async_snapshot_lights()
        await asyncio.sleep(0)
        ending = asyncio.create_task(engine.async_restore_lights())
        await restores.started(1)

        await engine.async_release(5, 0)

        await ending
        assert restores.cancelled == [0] and restores.completed == []
        assert engine._restoring is None

    async def test_session_after_the_release_snapshots_what_the_sweep_left(self, restores):
        states = {"light.a": BEFORE}
        engine, _ = _engine(states)
        await engine.async_snapshot_lights()
        await asyncio.sleep(0)
        ending = asyncio.create_task(engine.async_restore_lights())
        await restores.started(1)
        await engine.async_release(5, 0)
        swept = MagicMock(state="off")
        states["light.a"] = swept
        await engine.async_snapshot_lights()
        assert engine._saved_states == [swept]
        await ending
        last = asyncio.create_task(engine.async_restore_lights())
        await restores.started(2)
        restores.finish_all()
        await last
        assert restores.targets[-1] == [swept]

    async def test_release_before_the_restore_has_begun_prevents_it(self, restores):
        """The teardown is still waiting for the drain loop when the release comes."""
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()
        await asyncio.sleep(0)
        ending = asyncio.create_task(engine.async_restore_lights())
        await asyncio.sleep(0)
        assert engine._restoring == [BEFORE]
        await engine.async_release(5, 0)
        await ending
        await _settle()
        assert restores.targets == []
        assert engine._restoring is None

    async def test_release_with_nothing_restoring_is_as_before(self, restores):
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()
        await engine.async_release(5, 0)
        assert engine._saved_states is None
        assert engine.status == "releasing"
        await engine.async_restore_lights()
        assert restores.targets == []


class TestShutdown:
    """async_shutdown(): what unload and Home Assistant stopping call."""

    async def test_waits_for_every_teardown_not_only_the_latest(self, restores, monkeypatch):
        """stop, start, stop: the first teardown is still held up by its drain loop."""
        monkeypatch.setattr(_ent, "DRAIN_STOP_TIMEOUT", 0.2)
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()
        release = asyncio.Event()

        async def stubborn() -> None:
            while not release.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()

        engine._drain_task.cancel()
        zombie = engine._drain_task = asyncio.create_task(stubborn())
        await asyncio.sleep(0)
        first = asyncio.create_task(engine.async_restore_lights())
        await asyncio.sleep(0)
        await engine.async_snapshot_lights()
        await asyncio.sleep(0)
        second = asyncio.create_task(engine.async_restore_lights())
        await restores.started(1)
        restores.finish_all()
        await second
        older = [task for task in engine._teardowns if not task.done()]
        assert len(older) == 1 and not first.done()  # the first teardown is still going

        await asyncio.wait_for(engine.async_shutdown(), 2)

        assert first.done() and not engine._teardowns
        release.set()
        await zombie

    async def test_ends_a_running_session_and_waits_for_its_restore(self, restores):
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()
        shutdown = asyncio.create_task(engine.async_shutdown())
        await restores.started(1)
        await _settle()
        assert not shutdown.done()
        restores.finish_all()
        await shutdown
        assert restores.completed == [0]
        assert engine.status == "idle"

    async def test_drops_a_pause_pending_on_an_idle_engine(self, restores):
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_pause(30)
        (timer,) = scheduled_calls
        assert engine.status == "paused"
        await engine.async_shutdown()
        assert timer.cancelled
        assert engine.status == "idle"

    async def test_drops_a_release_pending_on_an_idle_engine(self, restores):
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_release(30, 0)
        (timer,) = scheduled_calls
        assert engine.status == "releasing"
        await engine.async_shutdown()
        assert timer.cancelled
        assert engine.status == "idle"

    async def test_drops_a_pause_pending_in_classic_mode(self, restores):
        engine, _ = _engine({"light.a": BEFORE})
        engine.handle_light_command(1, {"on": True, "bri": 200})
        await engine.async_pause(30)
        (timer,) = scheduled_calls
        drain = engine._drain_task
        await engine.async_shutdown()
        assert timer.cancelled
        assert drain.done() and engine._drain_task is None  # the classic loop went with it

    async def test_does_not_raise_when_a_teardown_failed(self, restores, monkeypatch, caplog):
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()

        async def failing(*_args) -> None:
            await asyncio.sleep(0)
            raise RuntimeError("teardown broke")

        monkeypatch.setattr(engine, "_async_teardown", failing)
        with caplog.at_level(logging.ERROR):
            await engine.async_shutdown()
            await _settle()
        assert "teardown broke" in caplog.text

    async def test_does_not_raise_when_an_earlier_teardown_failed(
        self, restores, monkeypatch, caplog
    ):
        engine, _ = _engine({"light.a": BEFORE})
        await engine.async_snapshot_lights()
        gate = asyncio.Event()

        async def failing(*_args) -> None:
            await gate.wait()
            raise RuntimeError("teardown broke")

        monkeypatch.setattr(engine, "_async_teardown", failing)
        caller = asyncio.create_task(engine.async_restore_lights())
        await asyncio.sleep(0)
        shutdown = asyncio.create_task(engine.async_shutdown())
        await asyncio.sleep(0)
        gate.set()
        await shutdown  # does not raise
        with pytest.raises(RuntimeError):
            await caller
