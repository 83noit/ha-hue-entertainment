"""Ending a session when whoever asked for it is cancelled on the way.

`async_restore_lights` used to take a cancellation of its caller for the one
it had just sent its own drain task, and carry on as if nothing had happened:
the caller was never cancelled. And a caller cancelled a moment later, during
the restore itself, left the lights as the stream had them.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.engine_harness import EntertainmentEngine, LightMapping
from tests.engine_harness import ent as _ent


def _engine() -> EntertainmentEngine:
    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    hass.services.async_call = AsyncMock()
    hass.states.get = MagicMock(return_value=MagicMock(state="on"))
    mappings = [LightMapping(channel_id=i + 1, entity_id=f"light.test_{i}") for i in range(2)]
    return EntertainmentEngine(hass, mappings)


class Restore:
    """Stand-in for async_reproduce_state that waits until told to finish."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.finish = asyncio.Event()
        self.started = 0
        self.completed = 0

    async def __call__(self, *_args, **_kwargs) -> None:
        self.started += 1
        self.entered.set()
        await self.finish.wait()
        self.completed += 1


@pytest.fixture
def restore(monkeypatch) -> Restore:
    fake = Restore()
    monkeypatch.setattr(_ent, "async_reproduce_state", fake)
    return fake


async def _cancelled(task: asyncio.Task) -> bool:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return task.cancelled()


async def test_normal_teardown_is_unchanged(restore):
    engine = _engine()
    await engine.async_snapshot_lights()
    drain = engine._drain_task
    restore.finish.set()
    await engine.async_restore_lights()
    assert drain.done()
    assert engine._drain_task is None
    assert engine._drain_running is False
    assert engine.is_active is False
    assert (restore.started, restore.completed) == (1, 1)
    assert engine._restoring is None


async def test_caller_cancelled_while_the_drain_task_is_stopping_is_cancelled(restore):
    engine = _engine()
    await engine.async_snapshot_lights()
    drain = engine._drain_task
    caller = asyncio.create_task(engine.async_restore_lights())
    # One turn: the caller is now waiting, and the teardown with it, for the
    # drain task that was just cancelled.
    await asyncio.sleep(0)
    assert not drain.done()
    assert restore.started == 0

    assert await _cancelled(caller)

    # The teardown itself was not interrupted: the lights are put back.
    assert engine.is_active is False
    await restore.entered.wait()
    restore.finish.set()
    await engine.async_shutdown()  # waits for the teardown in flight
    assert (restore.started, restore.completed) == (1, 1)
    assert engine._drain_task is None
    assert engine._drain_running is False


async def test_caller_cancelled_during_the_restore_is_cancelled_and_lights_still_restored(restore):
    engine = _engine()
    await engine.async_snapshot_lights()
    caller = asyncio.create_task(engine.async_restore_lights())
    await restore.entered.wait()

    assert await _cancelled(caller)
    assert restore.completed == 0  # still on its way, not abandoned

    restore.finish.set()
    await engine.async_shutdown()
    assert (restore.started, restore.completed) == (1, 1)
    assert engine._restoring is None


async def test_shutdown_waits_for_the_restore_in_flight(restore):
    """What unload and shutdown rely on: "restored" means the restore has landed."""
    engine = _engine()
    await engine.async_snapshot_lights()
    first = asyncio.create_task(engine.async_restore_lights())
    await restore.entered.wait()
    shutdown = asyncio.create_task(engine.async_shutdown())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not shutdown.done()
    restore.finish.set()
    await asyncio.gather(first, shutdown)
    assert restore.started == 1


async def test_another_stop_does_not_wait_for_the_restore_in_flight(restore):
    """A TV's stop request, a closed stream: nothing to end, so nothing to wait for."""
    engine = _engine()
    await engine.async_snapshot_lights()
    first = asyncio.create_task(engine.async_restore_lights())
    await restore.entered.wait()
    await asyncio.wait_for(engine.async_restore_lights(), 0.5)
    assert restore.completed == 0
    restore.finish.set()
    await first


async def test_cancelled_shutdown_does_not_interrupt_the_restore(restore):
    engine = _engine()
    await engine.async_snapshot_lights()
    first = asyncio.create_task(engine.async_restore_lights())
    await restore.entered.wait()
    shutdown = asyncio.create_task(engine.async_shutdown())
    await asyncio.sleep(0)
    assert await _cancelled(shutdown)
    restore.finish.set()
    await first
    assert restore.completed == 1


async def test_restore_when_idle_returns_at_once(restore):
    engine = _engine()
    await engine.async_restore_lights()
    assert restore.started == 0
    # and again after a finished teardown
    await engine.async_snapshot_lights()
    restore.finish.set()
    await engine.async_restore_lights()
    await engine.async_restore_lights()
    assert restore.started == 1
