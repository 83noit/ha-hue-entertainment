"""JointSpace poller against the fake TV: sessions, release, pause, errors.

Hermetic (no Home Assistant): the engine side is a small stand-in recording
what the poller asks of it. Timings are shrunk so the tests run on real time.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest

from tests import fake_tv
from tests.engine_harness import jointspace as js

BLACK = (0, 0, 0)
RED = (200, 0, 0)
LIGHTS = ["light.left", "light.top", "light.right"]
POSITIONS = {"light.left": "270", "light.right": "90"}  # light.top: auto


class FakeBridge:
    """Stands in for the engine and the session closures of the integration."""

    def __init__(self) -> None:
        self.active = False
        self.suppressed = False
        self.started = 0
        self.stopped = 0
        self.frames: list[list] = []

    async def start(self) -> None:
        self.active = True
        self.started += 1

    async def stop(self) -> None:
        self.active = False
        self.stopped += 1

    def handle_channels(self, channels, color_space) -> None:
        assert color_space == 0
        self.frames.append(channels)


async def _until(condition, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


def _poller(tv, bridge, positions, password=None):
    client = js.JointSpaceClient("127.0.0.1", tv.username, password or tv.password)
    return js.JointSpacePoller(
        client,
        LIGHTS,
        positions,
        handle_channels=bridge.handle_channels,
        start_session=bridge.start,
        stop_session=bridge.stop,
        is_active=lambda: bridge.active,
        is_suppressed=lambda: bridge.suppressed,
    )


@pytest.fixture
async def tv(monkeypatch):
    haphilipsjs = pytest.importorskip("haphilipsjs")
    fake = fake_tv.FakeTV()
    fake.paired()
    port = await fake.start()
    monkeypatch.setattr(haphilipsjs, "HTTP_PORT", port)
    monkeypatch.setattr(haphilipsjs, "HTTPS_PORT", fake_tv.closed_port())
    monkeypatch.setattr(js, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(js, "BACKOFF_MIN", 0.02)
    monkeypatch.setattr(js, "BACKOFF_MAX", 0.08)
    monkeypatch.setattr(js, "BLACK_TIMEOUT", 0.25)
    monkeypatch.setattr(js, "SILENCE_TIMEOUT", 0.25)
    yield fake
    await fake.stop()


@pytest.fixture
def bridge() -> FakeBridge:
    return FakeBridge()


@pytest.fixture
async def poller(tv, bridge):
    p = _poller(tv, bridge, POSITIONS)
    task = asyncio.create_task(p.run())
    yield p
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _show(tv, rgb) -> None:
    tv.measured = fake_tv.measured(rgb)


async def _polls(tv, more: int) -> None:
    """Wait for `more` further colour polls."""
    target = tv.count("ambilight/measured") + more
    await _until(lambda: tv.count("ambilight/measured") >= target)


class TestSessions:
    async def test_colours_start_a_session_and_reach_every_light(self, tv, bridge, poller):
        _show(tv, RED)
        await _until(lambda: bridge.frames)
        assert bridge.started == 1
        assert [(c.channel_id, c.r, c.g, c.b) for c in bridge.frames[0]] == [
            (1, 200 * 257, 0, 0),
            (2, 200 * 257, 0, 0),
            (3, 200 * 257, 0, 0),
        ]
        # two samples were needed before the session began
        assert tv.count("ambilight/measured") >= 2

    async def test_each_light_follows_its_own_pixels(self, tv, bridge, poller):
        tv.measured = fake_tv.measured(BLACK)
        for i in range(4):
            tv.measured["layer1"]["left"][str(i)] = {"r": 0, "g": 250, "b": 0}
            tv.measured["layer1"]["right"][str(i)] = {"r": 0, "g": 0, "b": 250}
        await _until(lambda: bridge.frames)
        colours = {c.channel_id: (c.r >> 8, c.g >> 8, c.b >> 8) for c in bridge.frames[0]}
        assert colours == {1: (0, 250, 0), 2: (0, 0, 0), 3: (0, 0, 250)}

    async def test_one_request_at_a_time(self, tv, bridge, poller):
        _show(tv, RED)
        await _polls(tv, 20)
        assert tv.max_in_flight == 1

    async def test_black_screen_starts_nothing(self, tv, bridge, poller):
        _show(tv, BLACK)
        await _polls(tv, 10)
        assert bridge.started == 0
        assert bridge.frames == []

    async def test_too_few_coloured_samples_start_nothing(self, tv, bridge, poller, monkeypatch):
        monkeypatch.setattr(js, "START_SAMPLES", 10**6)
        _show(tv, RED)
        await _polls(tv, 5)
        assert bridge.started == 0

    async def test_unchanged_colours_are_fed_as_empty_frames(self, tv, bridge, poller):
        """Every sample reaches the engine (liveness), with only what changed."""
        _show(tv, RED)
        await _until(lambda: len(bridge.frames) >= 5)
        assert bridge.frames[1:5] == [[], [], [], []]

    async def test_black_in_a_session_is_fed_then_ends_it(self, tv, bridge, poller):
        _show(tv, RED)
        await _until(lambda: bridge.frames)
        _show(tv, BLACK)
        await _until(lambda: any(c.r == 0 for frame in bridge.frames for c in frame))
        assert bridge.active  # a dark scene doesn't end the session at once
        await _until(lambda: bridge.stopped == 1)
        assert not bridge.active
        await _polls(tv, 10)  # still black: nothing restarts
        assert bridge.started == 1
        _show(tv, RED)
        await _until(lambda: bridge.started == 2)

    async def test_session_ended_by_the_bridge_can_start_again(self, tv, bridge, poller):
        _show(tv, RED)
        await _until(lambda: bridge.started == 1)
        bridge.active = False  # the frame watchdog tore it down
        await _until(lambda: bridge.started == 2)


class TestRelease:
    async def test_release_disarms_until_black_long_enough(self, tv, bridge, poller):
        _show(tv, RED)
        await _until(lambda: bridge.started == 1)
        poller.release()
        frames = len(bridge.frames)
        bridge.active = False  # the engine's forced teardown
        await _polls(tv, 15)
        assert bridge.started == 1  # live colours don't bring the session back
        assert len(bridge.frames) <= frames + 1
        assert poller.armed is False

        _show(tv, BLACK)
        await _until(lambda: poller.armed)
        assert bridge.started == 1
        _show(tv, RED)
        await _until(lambda: bridge.started == 2)

    async def test_short_black_does_not_rearm(self, tv, bridge, poller, monkeypatch):
        monkeypatch.setattr(js, "BLACK_TIMEOUT", 60.0)
        _show(tv, RED)
        await _until(lambda: bridge.started == 1)
        poller.release()
        bridge.active = False
        _show(tv, BLACK)
        await _polls(tv, 10)
        _show(tv, RED)
        await _polls(tv, 10)
        assert poller.armed is False
        assert bridge.started == 1

    async def test_release_rearms_after_the_tv_went_away(self, tv, bridge, poller):
        _show(tv, RED)
        await _until(lambda: bridge.started == 1)
        poller.release()
        bridge.active = False
        tv.status["ambilight/measured"] = 503
        tv.status["ambilight/topology"] = 503
        await _until(lambda: poller.armed)
        assert bridge.started == 1
        tv.status.clear()
        await _until(lambda: bridge.started == 2)

    async def test_release_while_idle_also_disarms(self, tv, bridge, poller):
        _show(tv, BLACK)
        await _polls(tv, 2)
        poller.release()
        _show(tv, RED)
        await _polls(tv, 10)
        assert bridge.started == 0


class TestPause:
    async def test_polling_and_feeding_continue_while_paused(self, tv, bridge, poller):
        _show(tv, RED)
        await _until(lambda: bridge.frames)
        bridge.suppressed = True
        frames = len(bridge.frames)
        await _until(lambda: len(bridge.frames) >= frames + 5)
        assert bridge.stopped == 0

    async def test_every_light_gets_its_colour_again_after_a_pause(self, tv, bridge, poller):
        """The engine dropped what it was fed meanwhile, so nothing counts as sent."""
        _show(tv, RED)
        await _until(lambda: bridge.frames)
        bridge.suppressed = True
        _show(tv, (0, 200, 0))
        await _until(lambda: any(c.g for frame in bridge.frames for c in frame))
        await _polls(tv, 3)
        frames = len(bridge.frames)
        bridge.suppressed = False
        await _until(lambda: len(bridge.frames) >= frames + 3)
        after = [f for f in bridge.frames[frames - 1 :] if f]
        assert len(after) == 1
        assert [(c.channel_id, c.g >> 8) for c in after[0]] == [(1, 200), (2, 200), (3, 200)]


class TestErrors:
    async def test_errors_back_off_and_recover(self, tv, bridge, poller):
        _show(tv, RED)
        await _until(lambda: bridge.started == 1)
        topologies = tv.count("ambilight/topology")
        tv.status["ambilight/measured"] = 503
        tv.status["ambilight/topology"] = 503
        await _until(lambda: poller.stats["consecutive_failures"] >= 4)
        requests = len(tv.requests)
        await asyncio.sleep(0.2)
        # 0.2 s at the 0.08 s ceiling: a handful of attempts, not twenty polls
        assert len(tv.requests) - requests <= 4
        assert tv.max_in_flight == 1
        assert poller.stats["connected"] is False
        assert "error status" in poller.stats["last_error"]

        tv.status.clear()
        frames = len(bridge.frames)
        await _until(lambda: len(bridge.frames) > frames)
        assert poller.stats["connected"] is True
        assert poller.stats["consecutive_failures"] == 0
        assert tv.count("ambilight/topology") > topologies  # read again on reconnect

    async def test_stalled_tv(self, tv, bridge, poller, monkeypatch):
        _show(tv, RED)
        await _until(lambda: bridge.started == 1)
        monkeypatch.setattr(js, "REQUEST_TIMEOUT", 0.05)
        tv.delay["ambilight/measured"] = 0.15
        await _until(lambda: poller.stats["consecutive_failures"] >= 1)
        assert "TVTimeout" in poller.stats["last_error"]
        tv.delay.clear()
        frames = len(bridge.frames)
        await _until(lambda: len(bridge.frames) > frames)

    async def test_tv_absent_at_start(self, tv, bridge, monkeypatch):
        import haphilipsjs

        port = haphilipsjs.HTTP_PORT
        monkeypatch.setattr(haphilipsjs, "HTTP_PORT", fake_tv.closed_port())
        p = _poller(tv, bridge, {})
        task = asyncio.create_task(p.run())
        try:
            await _until(lambda: p.stats["consecutive_failures"] >= 2)
            assert p.stats["topology"] is None
            monkeypatch.setattr(haphilipsjs, "HTTP_PORT", port)
            _show(tv, RED)
            await _until(lambda: bridge.started == 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_refused_credentials_are_reported_once(self, tv, bridge, caplog):
        p = _poller(tv, bridge, {}, password="wrong")
        with caplog.at_level(logging.INFO):
            task = asyncio.create_task(p.run())
            try:
                await _until(lambda: p.stats["consecutive_failures"] >= 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "pair again" in errors[0].getMessage()


class TestLogsAndStats:
    async def test_all_zero_colours_report_processed_once(self, tv, bridge, poller, caplog):
        with caplog.at_level(logging.INFO):
            _show(tv, BLACK)
            tv.processed = fake_tv.measured((9, 9, 9))
            await _polls(tv, 10)
        lines = [r.getMessage() for r in caplog.records if "all zero" in r.getMessage()]
        assert len(lines) == 1
        assert "ambilight/processed is not all zero" in lines[0]
        assert tv.count("ambilight/processed") == 1

    async def test_first_contact_is_logged(self, tv, bridge, poller, caplog):
        with caplog.at_level(logging.DEBUG):
            _show(tv, RED)
            await _until(lambda: bridge.started == 1)
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "answers on http :1925" in text
        assert "Ambilight topology: {'layers': 1, 'left': 4, 'top': 6, 'right': 4" in text
        assert "First Ambilight sample" in text
        assert "light.left (position 270) follows pixels left:1, left:2" in text
        assert "light.top (position auto) follows pixels top:1, top:2, top:3, top:4" in text
        assert "starting a session" in text

    async def test_stats(self, tv, bridge, poller):
        _show(tv, RED)
        await _until(lambda: bridge.started == 1)
        stats = poller.stats
        assert stats["armed"] is True
        assert stats["connected"] is True
        assert stats["transport"] == "http"
        assert stats["sessions_started"] == 1
        assert stats["topology"] == {"layers": 1, "left": 4, "top": 6, "right": 4, "bottom": 0}
        assert stats["light_pixels"] == {
            "light.left": ["left:1", "left:2"],
            "light.top": ["top:1", "top:2", "top:3", "top:4"],
            "light.right": ["right:1", "right:2"],
        }
        assert stats["last_latency_ms"] is not None


class TestStopping:
    async def test_cancel_swallowed_by_a_session_callback_still_stops_the_poller(self, tv, bridge):
        """A guard: should a session callback ever swallow a cancellation meant for
        the poller, the poller ends all the same."""
        inside = asyncio.Event()

        async def stop_swallowing_cancellation() -> None:
            inside.set()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.2)
            await bridge.stop()

        p = _poller(tv, bridge, POSITIONS)
        p._stop_session = stop_swallowing_cancellation
        _show(tv, RED)
        task = asyncio.create_task(p.run())
        await _until(lambda: bridge.started == 1)
        _show(tv, BLACK)
        await inside.wait()
        task.cancel()
        async with asyncio.timeout(2):
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        polls = tv.count("ambilight/measured")
        await asyncio.sleep(0.05)
        assert tv.count("ambilight/measured") == polls


class TestUnexpectedErrors:
    """Whatever goes wrong, the poll task keeps running and says so once."""

    async def _run(self, tv, bridge, client=None):
        p = _poller(tv, bridge, POSITIONS)
        if client is not None:
            p._client = client
        return p, asyncio.create_task(p.run())

    async def _stop(self, task) -> None:
        assert not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()

    async def test_system_without_features_then_polls_normally(self, tv, bridge):
        tv.pairing = False
        tv.system = {"name": "Odd TV", "featuring": None}
        _show(tv, RED)
        p, task = await self._run(tv, bridge)
        await _until(lambda: bridge.started == 1)
        await self._stop(task)

    async def test_undecodable_system_field_is_a_failed_poll(self, tv, bridge):
        tv.system = {"name": "Odd TV", "serialnumber_encrypted": "not base64 at all"}
        p, task = await self._run(tv, bridge)
        await _until(lambda: p.stats["consecutive_failures"] >= 3)
        assert "TVBadResponse: unexpected" in p.stats["last_error"]
        tv.system = None
        _show(tv, RED)
        await _until(lambda: bridge.started == 1)
        await self._stop(task)

    async def test_malformed_address_is_a_failed_poll(self, tv, bridge):
        client = js.JointSpaceClient("[::1", tv.username, tv.password)
        p, task = await self._run(tv, bridge, client)
        await _until(lambda: p.stats["consecutive_failures"] >= 3)
        assert p.stats["connected"] is False
        await self._stop(task)

    async def test_error_outside_the_client_is_logged_once_and_survived(self, tv, bridge, caplog):
        calls = 0

        def broken(channels, color_space) -> None:
            nonlocal calls
            calls += 1
            if calls <= 3:
                raise RuntimeError("boom")
            bridge.handle_channels(channels, color_space)

        p = _poller(tv, bridge, POSITIONS)
        p._handle_channels = broken
        _show(tv, RED)
        with caplog.at_level(logging.INFO):
            task = asyncio.create_task(p.run())
            await _until(lambda: bridge.frames)
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].exc_info and "boom" in str(errors[0].exc_info[1])
        assert p.stats["failed_polls"] == 3
        assert "RuntimeError: boom" in p.stats["last_error"]
        await self._stop(task)

    async def test_cancellation_is_not_swallowed(self, tv, bridge):
        tv.delay["ambilight/measured"] = 0.5
        _show(tv, RED)
        p, task = await self._run(tv, bridge)
        await _until(lambda: tv.count("ambilight/measured") >= 1)
        await self._stop(task)


class TestQuietLogs:
    async def test_topology_is_logged_again_only_when_it_changes(self, tv, bridge, poller, caplog):
        def topology_lines() -> int:
            return sum("Ambilight topology" in r.getMessage() for r in caplog.records)

        async def reconnect() -> None:
            count = tv.count("ambilight/topology")
            tv.status["ambilight/measured"] = 503
            await _until(lambda: poller.stats["consecutive_failures"] >= 1)
            tv.status.clear()
            await _until(lambda: tv.count("ambilight/topology") > count)
            await _until(lambda: poller.stats["connected"])

        with caplog.at_level(logging.INFO):
            _show(tv, RED)
            await _until(lambda: bridge.started == 1)
            assert topology_lines() == 1
            await reconnect()
            await reconnect()
            assert topology_lines() == 1
            tv.topology = {"layers": 1, "left": 2, "top": 6, "right": 2, "bottom": 0}
            tv.measured = fake_tv.measured(RED, tv.topology)
            await reconnect()
            assert topology_lines() == 2

    async def test_samples_are_not_described_unless_debug_logging_is_on(
        self, tv, bridge, poller, caplog, monkeypatch
    ):
        described = 0
        describe = js._describe

        def counting(pixels):
            nonlocal described
            described += 1
            return describe(pixels)

        monkeypatch.setattr(js, "_describe", counting)
        with caplog.at_level(logging.INFO, logger=js._LOGGER.name):
            _show(tv, RED)
            await _polls(tv, 10)
        assert described <= 1  # the first sample, logged at INFO
