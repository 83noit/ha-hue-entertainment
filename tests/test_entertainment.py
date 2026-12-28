"""Tests for HueStream frame parsing and light dispatch."""

from __future__ import annotations

import asyncio
import logging
import struct
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# entertainment.py is loaded hermetically (no running HA) by the shared
# harness; the fakes for async_call_later / async_reproduce_state live on the
# loaded module, so test_integration.py's real Home Assistant is untouched.
from tests.engine_harness import EntertainmentEngine, LightMapping, scheduled_calls
from tests.engine_harness import const as _const
from tests.engine_harness import ent as _ent

ChannelColor = _ent.ChannelColor
parse_huestream_frame = _ent.parse_huestream_frame
_parse_v1_channels = _ent._parse_v1_channels
_parse_v2_channels = _ent._parse_v2_channels

COLOR_SPACE_RGB = _const.COLOR_SPACE_RGB
COLOR_SPACE_XY = _const.COLOR_SPACE_XY
HUESTREAM_HEADER_SIZE = _const.HUESTREAM_HEADER_SIZE
HUESTREAM_CHANNEL_SIZE = _const.HUESTREAM_CHANNEL_SIZE
BRIGHTNESS_TOLERANCE_16BIT = _const.BRIGHTNESS_TOLERANCE_16BIT
CIE_TOLERANCE = _const.CIE_TOLERANCE
RESTORE_TRANSITION = _const.RESTORE_TRANSITION


@pytest.fixture(autouse=True)
def _clear_scheduled_calls():
    scheduled_calls.clear()
    yield
    scheduled_calls.clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_UUID = b"a" * 36  # 36-byte placeholder UUID


def _v2_header(color_space: int = COLOR_SPACE_RGB, api_version: int = 0x02) -> bytes:
    """Build a 52-byte v2 HueStream header."""
    return (
        b"HueStream"  # 9 bytes  [0-8]
        + bytes([api_version])  # 1 byte   [9]  api_version
        + bytes([0x00])  # 1 byte   [10] minor version
        + bytes([0x00])  # 1 byte   [11] seq
        + bytes([0x00, 0x00])  # 2 bytes  [12-13] reserved
        + bytes([color_space])  # 1 byte   [14] color_space
        + bytes([0x00])  # 1 byte   [15] reserved
        + _UUID  # 36 bytes [16-51] config UUID
    )


def _v2_channel(channel_id: int, r: int, g: int, b: int) -> bytes:
    """Build a 7-byte v2 channel block."""
    return bytes([channel_id]) + struct.pack(">HHH", r, g, b)


def _v1_header(color_space: int = COLOR_SPACE_RGB) -> bytes:
    """Build a minimal 16-byte v1 header. Channels start at offset 16."""
    return (
        b"HueStream"  # 9 bytes  [0-8]
        + bytes([0x01])  # 1 byte   [9]  api_version = 1
        + bytes([0x00])  # 1 byte   [10] minor version
        + bytes([0x00])  # 1 byte   [11] seq
        + bytes([0x00, 0x00])  # 2 bytes  [12-13] reserved
        + bytes([color_space])  # 1 byte   [14] color_space
        + bytes([0x00])  # 1 byte   [15] reserved
    )  # 16 bytes total


def _v1_channel(light_id: int, r: int, g: int, b: int, type_byte: int = 0) -> bytes:
    """Build a 9-byte v1 channel block."""
    return bytes([type_byte]) + struct.pack(">HHHH", light_id, r, g, b)


class _FakeTask:
    """Minimal asyncio.Task stand-in for the drain loop."""

    def __init__(self) -> None:
        self._done = False

    def done(self) -> bool:
        return self._done

    def cancel(self) -> bool:
        self._done = True
        return True

    def __await__(self):
        if False:  # pragma: no cover — makes this a generator
            yield
        raise asyncio.CancelledError


def _make_engine(
    channels: int = 2, notify=None, first_id: int = 0
) -> tuple[EntertainmentEngine, MagicMock]:
    """Return an engine wired to a mock hass and N light mappings.

    ``first_id=1`` mirrors production, where v1 light ids are 1-based.
    """
    hass = MagicMock()

    def _fake_create_task(coro):
        # Close the coroutine so it never triggers "was never awaited"; return a
        # task-like object that runs until cancelled and can be awaited after.
        coro.close()
        return _FakeTask()

    hass.async_create_task = MagicMock(side_effect=_fake_create_task)
    mappings = [
        LightMapping(channel_id=i + first_id, entity_id=f"light.test_{i}") for i in range(channels)
    ]
    engine = EntertainmentEngine(hass, mappings, notify=notify)
    return engine, hass


# ---------------------------------------------------------------------------
# _parse_v2_channels
# ---------------------------------------------------------------------------


class TestParseV2Channels:
    def test_single_channel_rgb(self):
        frame = _v2_header() + _v2_channel(0, 0xFFFF, 0x8000, 0x0001)
        channels = _parse_v2_channels(frame)
        assert len(channels) == 1
        c = channels[0]
        assert c.channel_id == 0
        assert c.r == 0xFFFF
        assert c.g == 0x8000
        assert c.b == 0x0001

    def test_multiple_channels(self):
        frame = (
            _v2_header()
            + _v2_channel(0, 100, 200, 300)
            + _v2_channel(1, 400, 500, 600)
            + _v2_channel(2, 700, 800, 900)
        )
        channels = _parse_v2_channels(frame)
        assert len(channels) == 3
        assert channels[1].channel_id == 1
        assert channels[1].r == 400
        assert channels[2].b == 900

    def test_trailing_partial_bytes_ignored(self):
        # Append 3 extra bytes — not enough for a full channel (7 bytes needed)
        frame = _v2_header() + _v2_channel(0, 1, 2, 3) + b"\x00\x00\x00"
        channels = _parse_v2_channels(frame)
        assert len(channels) == 1

    def test_no_channels_when_only_header(self):
        frame = _v2_header()
        channels = _parse_v2_channels(frame)
        assert channels == []

    def test_xy_colorspace_parsing_identical_to_rgb(self):
        # Parsing is the same; colorspace only matters in _schedule_update
        frame = _v2_header(COLOR_SPACE_XY) + _v2_channel(0, 32767, 16383, 65535)
        channels = _parse_v2_channels(frame)
        assert len(channels) == 1
        assert channels[0].r == 32767
        assert channels[0].g == 16383
        assert channels[0].b == 65535


# ---------------------------------------------------------------------------
# _parse_v1_channels
# ---------------------------------------------------------------------------


class TestParseV1Channels:
    def test_single_channel(self):
        frame = _v1_header() + _v1_channel(light_id=3, r=0x1111, g=0x2222, b=0x3333)
        channels = _parse_v1_channels(frame)
        assert len(channels) == 1
        c = channels[0]
        assert c.channel_id == 3  # light_id mapped to channel_id
        assert c.r == 0x1111
        assert c.g == 0x2222
        assert c.b == 0x3333

    def test_multiple_channels(self):
        frame = _v1_header() + _v1_channel(1, 10, 20, 30) + _v1_channel(2, 40, 50, 60)
        channels = _parse_v1_channels(frame)
        assert len(channels) == 2
        assert channels[0].channel_id == 1
        assert channels[1].channel_id == 2

    def test_trailing_partial_bytes_ignored(self):
        frame = _v1_header() + _v1_channel(0, 1, 2, 3) + b"\x00\x00\x00\x00"
        channels = _parse_v1_channels(frame)
        assert len(channels) == 1

    def test_type_byte_ignored_channel_id_is_light_id(self):
        """diyHue uses type byte 0=light, 1=gradient strip; our parser ignores it."""
        frame = _v1_header() + _v1_channel(light_id=5, r=10, g=20, b=30, type_byte=1)
        channels = _parse_v1_channels(frame)
        # channel_id comes from light_id regardless of type_byte
        assert channels[0].channel_id == 5

    def test_colorspace_byte_position_14(self):
        """diyHue confirms colorspace is at data[14] for both v1 and v2."""
        # Build v1 frame with XY colorspace at [14]
        frame = _v1_header(color_space=COLOR_SPACE_XY) + _v1_channel(0, 100, 200, 300)
        # Parser itself doesn't branch on colorspace — dispatch does
        channels = _parse_v1_channels(frame)
        assert len(channels) == 1
        assert channels[0].r == 100


# ---------------------------------------------------------------------------
# handle_frame dispatching
# ---------------------------------------------------------------------------


def _any_dirty(engine) -> bool:
    """Return True if any light mapping has a pending update."""
    return any(m.dirty for m in engine._mappings.values())


class TestHandleFrame:
    def test_rejects_wrong_magic(self):
        engine, hass = _make_engine()
        bad = b"NotHue" + b"\x00" * 60
        engine.handle_frame(bad)
        assert not _any_dirty(engine)

    def test_rejects_frame_too_short_to_read_version(self):
        engine, hass = _make_engine()
        short = b"HueStream" + b"\x00" * 5  # < 15 bytes
        engine.handle_frame(short)
        assert not _any_dirty(engine)

    def test_rejects_v2_frame_shorter_than_52(self):
        engine, hass = _make_engine()
        # version byte = 2 at [9], but total length < 52
        short = b"HueStream" + bytes([0x02]) + b"\x00" * 20
        engine.handle_frame(short)
        assert not _any_dirty(engine)

    def test_rejects_v1_frame_shorter_than_25(self):
        engine, hass = _make_engine()
        # version byte = 1 at [9], total length 16 (header only, no channels)
        short = _v1_header()
        engine.handle_frame(short)
        assert not _any_dirty(engine)

    def test_rejects_unknown_version(self):
        engine, hass = _make_engine()
        frame = _v2_header(api_version=0x05) + _v2_channel(0, 0xFFFF, 0, 0)
        engine.handle_frame(frame)
        assert not _any_dirty(engine)

    def test_dispatches_v2(self):
        engine, hass = _make_engine(channels=1)
        frame = _v2_header() + _v2_channel(0, 0xFFFF, 0, 0)
        engine.handle_frame(frame)
        assert engine._mappings[0].dirty is True
        assert engine._mappings[0].pending_data is not None

    def test_dispatches_v1(self):
        engine, hass = _make_engine(channels=1)
        # channel_id 0 mapped to light.test_0; proper 16-byte header + one channel
        frame = _v1_header() + _v1_channel(light_id=0, r=0xFFFF, g=0, b=0)
        engine.handle_frame(frame)
        assert engine._mappings[0].dirty is True
        assert engine._mappings[0].pending_data is not None


class TestChannelAddressing:
    """Production mappings are keyed by 1-based v1 light id; v2 channels are 0-based positions."""

    @staticmethod
    def _dirty_entities(engine) -> set[str]:
        return {m.entity_id for m in engine._mappings.values() if m.dirty}

    def test_v2_channel_zero_is_first_light(self):
        engine, _ = _make_engine(channels=3, first_id=1)
        engine.handle_frame(_v2_header() + _v2_channel(0, 0xFFFF, 0, 0))
        assert self._dirty_entities(engine) == {"light.test_0"}

    def test_v2_channels_follow_light_order(self):
        engine, _ = _make_engine(channels=3, first_id=1)
        engine.handle_frame(_v2_header() + _v2_channel(2, 0, 0xFFFF, 0))
        assert self._dirty_entities(engine) == {"light.test_2"}
        assert engine._mappings[3].pending_data["entity_id"] == "light.test_2"

    def test_v2_channel_beyond_lights_is_dropped(self):
        engine, _ = _make_engine(channels=2, first_id=1)
        engine.handle_frame(_v2_header() + _v2_channel(2, 0xFFFF, 0, 0))
        assert not _any_dirty(engine)

    def test_v1_light_id_is_one_based(self):
        engine, _ = _make_engine(channels=3, first_id=1)
        engine.handle_frame(_v1_header() + _v1_channel(light_id=1, r=0xFFFF, g=0, b=0))
        assert self._dirty_entities(engine) == {"light.test_0"}


# ---------------------------------------------------------------------------
# Throttling
# ---------------------------------------------------------------------------


class TestCoalescing:
    """Verify that newer frames overwrite stale slot data."""

    def _frame(self, r: int) -> bytes:
        return _v2_header() + _v2_channel(0, r, 0, 0)

    def test_first_frame_marks_dirty(self):
        engine, hass = _make_engine(channels=1)
        engine.handle_frame(self._frame(0xFFFF))
        assert engine._mappings[0].dirty is True

    def test_newer_frame_overwrites_slot(self):
        engine, hass = _make_engine(channels=1)
        engine.handle_frame(self._frame(0xFFFF))
        # Second frame with different value overwrites
        engine.handle_frame(self._frame(0x0000))
        data = engine._mappings[0].pending_data
        assert data is not None
        # The slot should hold the newest value (0x0000 >> 8 = 0)
        assert data["rgb_color"][0] == 0

    def test_tolerance_suppresses_tiny_change(self):
        engine, hass = _make_engine(channels=1)
        engine.handle_frame(self._frame(20000))
        engine._mappings[0].dirty = False
        # Tiny change within the tolerance
        engine.handle_frame(self._frame(20000 + BRIGHTNESS_TOLERANCE_16BIT - 1))
        assert engine._mappings[0].dirty is False

    def test_first_frame_is_sent_even_if_dark(self):
        engine, hass = _make_engine(channels=1)
        engine.handle_frame(self._frame(0))
        assert engine._mappings[0].dirty is True


# ---------------------------------------------------------------------------
# _schedule_update — RGB tolerance
# ---------------------------------------------------------------------------


class TestScheduleUpdateRGB:
    def _engine_with_last(self, last_r, last_g, last_b) -> tuple[EntertainmentEngine, MagicMock]:
        engine, hass = _make_engine(channels=1)
        engine._mappings[0].last_r = last_r
        engine._mappings[0].last_g = last_g
        engine._mappings[0].last_b = last_b
        return engine, hass

    def test_large_change_triggers_update(self):
        engine, hass = self._engine_with_last(0, 0, 0)
        channel = ChannelColor(channel_id=0, r=0xFFFF, g=0x8000, b=0x0000)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        assert engine._mappings[0].dirty is True

    def test_small_change_suppressed(self):
        engine, hass = self._engine_with_last(20000, 20000, 20000)
        # Change less than the tolerance (16 on the 0-255 scale) on all channels
        delta = BRIGHTNESS_TOLERANCE_16BIT - 1
        channel = ChannelColor(channel_id=0, r=20000 + delta, g=20000, b=20000)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        assert engine._mappings[0].dirty is False

    def test_one_channel_over_tolerance_triggers_update(self):
        engine, hass = self._engine_with_last(20000, 20000, 20000)
        channel = ChannelColor(channel_id=0, r=20000 + BRIGHTNESS_TOLERANCE_16BIT, g=20000, b=20000)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        assert engine._mappings[0].dirty is True

    def test_rgb_scaled_to_8bit(self):
        """16-bit values are right-shifted 8 bits for rgb_color."""
        engine, hass = self._engine_with_last(0, 0, 0)
        channel = ChannelColor(channel_id=0, r=0xFF00, g=0x8000, b=0x1000)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        # Verify mapping state was updated with the raw 16-bit values
        assert engine._mappings[0].last_r == 0xFF00
        assert engine._mappings[0].last_g == 0x8000
        assert engine._mappings[0].last_b == 0x1000

    def test_unknown_channel_silently_ignored(self):
        engine, hass = _make_engine(channels=1)
        channel = ChannelColor(channel_id=99, r=0xFFFF, g=0, b=0)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        assert not _any_dirty(engine)


# ---------------------------------------------------------------------------
# _schedule_update — XY colorspace
# ---------------------------------------------------------------------------


class TestScheduleUpdateXY:
    def _engine_with_last(self, last_r, last_g, last_b) -> tuple[EntertainmentEngine, MagicMock]:
        engine, hass = _make_engine(channels=1)
        engine._mappings[0].last_r = last_r
        engine._mappings[0].last_g = last_g
        engine._mappings[0].last_b = last_b
        return engine, hass

    def test_large_xy_change_triggers_update(self):
        engine, hass = self._engine_with_last(0, 0, 0)
        # x = 0.5, y = 0.4 — large change from 0,0
        channel = ChannelColor(
            channel_id=0,
            r=round(0.5 * 65535),
            g=round(0.4 * 65535),
            b=32768,
        )
        engine._schedule_update(channel, COLOR_SPACE_XY)
        assert engine._mappings[0].dirty is True

    def test_small_xy_change_suppressed(self):
        # Set last values close to new values
        base_r = round(0.5 * 65535)
        base_g = round(0.4 * 65535)
        base_b = 32768
        engine, hass = self._engine_with_last(base_r, base_g, base_b)

        # Nudge x by less than CIE_TOLERANCE
        tiny = round(CIE_TOLERANCE * 0.5 * 65535)
        channel = ChannelColor(channel_id=0, r=base_r + tiny, g=base_g, b=base_b)
        engine._schedule_update(channel, COLOR_SPACE_XY)
        assert engine._mappings[0].dirty is False

    def test_brightness_change_alone_triggers_update(self):
        base_r = round(0.5 * 65535)
        base_g = round(0.4 * 65535)
        base_b = 0
        engine, hass = self._engine_with_last(base_r, base_g, base_b)
        # Large brightness jump
        channel = ChannelColor(channel_id=0, r=base_r, g=base_g, b=65535)
        engine._schedule_update(channel, COLOR_SPACE_XY)
        assert engine._mappings[0].dirty is True

    def test_small_brightness_change_alone_suppressed(self):
        # The Ambilight path: brightness wobbling by less than 16 of 255 is not
        # worth a Zigbee command (it used to be compared as 16 of 65535)
        base_r = round(0.5 * 65535)
        base_g = round(0.4 * 65535)
        engine, hass = self._engine_with_last(base_r, base_g, 32768)
        channel = ChannelColor(
            channel_id=0, r=base_r, g=base_g, b=32768 + BRIGHTNESS_TOLERANCE_16BIT - 1
        )
        engine._schedule_update(channel, COLOR_SPACE_XY)
        assert engine._mappings[0].dirty is False

    def test_brightness_scaled_to_255(self):
        engine, hass = self._engine_with_last(0, 0, 0)
        channel = ChannelColor(channel_id=0, r=0xFFFF, g=0x8000, b=65535)
        engine._schedule_update(channel, COLOR_SPACE_XY)
        # Mapping state stores raw 16-bit brightness
        assert engine._mappings[0].last_b == 65535

    def test_reset_stats_forgets_last_sent_values(self):
        """Session end must clear tolerance state so the next session's first frame is sent."""
        engine, _ = self._engine_with_last(17715, 18190, 6939)
        m = engine._mappings[0]
        m.last_sent = 123.0
        engine.reset_stats()
        assert (m.last_r, m.last_g, m.last_b) == (-1, -1, -1)
        assert m.last_sent == 0.0
        engine._schedule_update(ChannelColor(0, 17715, 18190, 6939), COLOR_SPACE_XY)
        assert m.dirty

    def test_fresh_mapping_always_triggers(self):
        engine, hass = _make_engine(channels=1)
        # last_r/g/b default to -1 → always a big change
        channel = ChannelColor(channel_id=0, r=1, g=1, b=1)
        engine._schedule_update(channel, COLOR_SPACE_XY)
        assert engine._mappings[0].dirty is True


# ---------------------------------------------------------------------------
# parse_huestream_frame (module-level pure function)
# ---------------------------------------------------------------------------


class TestParseHuestreamFrame:
    def test_valid_v1_frame(self):
        frame = _v1_header() + _v1_channel(light_id=0, r=0xFFFF, g=0x8000, b=0x0000)
        result = parse_huestream_frame(frame)
        assert result is not None
        version, colorspace, channels = result
        assert version == 1
        assert colorspace == COLOR_SPACE_RGB
        assert len(channels) == 1
        assert channels[0] == ChannelColor(channel_id=0, r=0xFFFF, g=0x8000, b=0x0000)

    def test_valid_v2_frame(self):
        frame = _v2_header() + _v2_channel(0, 100, 200, 300)
        result = parse_huestream_frame(frame)
        assert result is not None
        version, colorspace, channels = result
        assert version == 2
        assert colorspace == COLOR_SPACE_RGB
        assert len(channels) == 1
        assert channels[0] == ChannelColor(channel_id=0, r=100, g=200, b=300)

    def test_too_short_returns_none(self):
        assert parse_huestream_frame(b"HueStream") is None
        assert parse_huestream_frame(b"Hue") is None
        assert parse_huestream_frame(b"") is None

    def test_bad_magic_returns_none(self):
        frame = b"NotAHue!!" + b"\x00" * 50
        assert parse_huestream_frame(frame) is None

    def test_multi_channel_v1(self):
        frame = (
            _v1_header()
            + _v1_channel(1, 10, 20, 30)
            + _v1_channel(2, 40, 50, 60)
            + _v1_channel(3, 70, 80, 90)
        )
        result = parse_huestream_frame(frame)
        assert result is not None
        version, colorspace, channels = result
        assert version == 1
        assert len(channels) == 3
        assert channels[0].channel_id == 1
        assert channels[1].channel_id == 2
        assert channels[2].channel_id == 3
        assert channels[2].r == 70

    def test_v1_header_only_too_short(self):
        """v1 header alone (16 bytes) has no channels — rejected as too short."""
        frame = _v1_header()
        assert parse_huestream_frame(frame) is None

    def test_v2_header_only_returns_empty_channels(self):
        """v2 header alone (52 bytes) is valid — just no channels."""
        frame = _v2_header()
        result = parse_huestream_frame(frame)
        assert result is not None
        version, colorspace, channels = result
        assert version == 2
        assert channels == []

    def test_unknown_version_returns_none(self):
        frame = _v2_header(api_version=0x05) + _v2_channel(0, 0, 0, 0)
        assert parse_huestream_frame(frame) is None

    def test_xy_colorspace_reported(self):
        frame = _v1_header(color_space=COLOR_SPACE_XY) + _v1_channel(0, 100, 200, 300)
        result = parse_huestream_frame(frame)
        assert result is not None
        _, colorspace, _ = result
        assert colorspace == COLOR_SPACE_XY


# ---------------------------------------------------------------------------
# Snapshot / restore lifecycle
# ---------------------------------------------------------------------------


def _make_async_engine(channels: int = 2, notify=None) -> tuple[EntertainmentEngine, MagicMock]:
    """Return an engine with a properly async-capable mock hass."""
    engine, hass = _make_engine(channels, notify=notify)  # same task-swallowing hass
    # states.get returns a fake State object for each entity
    hass.states = MagicMock()
    return engine, hass


class TestSnapshotRestore:
    def test_is_active_initially_false(self):
        engine, _ = _make_async_engine()
        assert engine.is_active is False

    @pytest.mark.asyncio
    async def test_snapshot_captures_light_states(self):
        engine, hass = _make_async_engine(channels=3)
        fake_states = [MagicMock(entity_id=f"light.test_{i}") for i in range(3)]
        hass.states.get.side_effect = lambda eid: next(
            (s for s in fake_states if s.entity_id == eid), None
        )
        await engine.async_snapshot_lights()
        assert engine.is_active is True
        assert engine._saved_states == fake_states

    @pytest.mark.asyncio
    async def test_snapshot_skips_unavailable_entities(self):
        engine, hass = _make_async_engine(channels=2)
        hass.states.get.side_effect = lambda eid: (
            MagicMock(entity_id=eid) if eid == "light.test_0" else None
        )
        await engine.async_snapshot_lights()
        assert len(engine._saved_states) == 1
        assert engine._saved_states[0].entity_id == "light.test_0"

    @pytest.mark.asyncio
    async def test_snapshot_sets_last_frame_time(self):
        engine, hass = _make_async_engine()
        hass.states.get.return_value = MagicMock()
        t = 12345.0
        with patch.object(_ent.time, "monotonic", return_value=t):
            await engine.async_snapshot_lights()
        assert engine.last_frame_time == t

    @pytest.mark.asyncio
    async def test_restore_calls_reproduce_state(self):
        engine, hass = _make_async_engine(channels=2)
        fake_states = [MagicMock(entity_id=f"light.test_{i}") for i in range(2)]
        hass.states.get.side_effect = lambda eid: next(
            (s for s in fake_states if s.entity_id == eid), None
        )
        await engine.async_snapshot_lights()
        for mapping in engine._mappings.values():
            mapping.touched = True  # only what was sent a command is restored

        reproduce_mock = AsyncMock()
        with patch.object(_ent, "async_reproduce_state", reproduce_mock):
            await engine.async_restore_lights()

        assert engine.is_active is False
        reproduce_mock.assert_called_once()
        call_args = reproduce_mock.call_args
        assert call_args[0][1] == fake_states
        assert call_args[1]["reproduce_options"]["transition"] == RESTORE_TRANSITION

    @pytest.mark.asyncio
    async def test_restore_failure_is_logged_not_raised(self, caplog):
        engine, hass = _make_async_engine(channels=1)
        hass.states.get.return_value = MagicMock()
        await engine.async_snapshot_lights()
        reproduce_mock = AsyncMock(side_effect=RuntimeError("ApplicationController is not running"))
        with patch.object(_ent, "async_reproduce_state", reproduce_mock):
            await engine.async_restore_lights()
        assert engine.is_active is False
        assert "Could not restore 1 lights" in caplog.text

    @pytest.mark.asyncio
    async def test_restore_is_idempotent(self):
        engine, hass = _make_async_engine(channels=1)
        hass.states.get.return_value = MagicMock()
        await engine.async_snapshot_lights()

        reproduce_mock = AsyncMock()
        with patch.object(_ent, "async_reproduce_state", reproduce_mock):
            await engine.async_restore_lights()
            await engine.async_restore_lights()  # second call — no-op

        reproduce_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_restore_when_never_snapshotted_is_noop(self):
        engine, hass = _make_async_engine()
        hass.states.get.return_value = MagicMock()
        reproduce_mock = AsyncMock()
        with patch.object(_ent, "async_reproduce_state", reproduce_mock):
            await engine.async_restore_lights()
        reproduce_mock.assert_not_called()

    def test_last_frame_time_updated_on_valid_frame(self):
        engine, hass = _make_async_engine(channels=1)
        t = 99999.0
        frame = _v2_header() + _v2_channel(0, 0xFFFF, 0, 0)
        with patch.object(_ent.time, "monotonic", return_value=t):
            engine.handle_frame(frame)
        assert engine.last_frame_time == t

    @pytest.mark.asyncio
    async def test_restore_notifies_before_reproduce_state_is_even_awaited(self):
        """The sensor must flip off the instant `_active` does, not after restore completes."""
        events: list[str] = []
        notify = MagicMock(side_effect=lambda: events.append(f"notify(active={engine.is_active})"))
        engine, hass = _make_async_engine(channels=1, notify=notify)
        hass.states.get.return_value = MagicMock()
        await engine.async_snapshot_lights()
        events.clear()

        async def slow_reproduce(*args, **kwargs):
            events.append("reproduce_started")
            await asyncio.sleep(0.05)
            events.append("reproduce_finished")

        with patch.object(_ent, "async_reproduce_state", slow_reproduce):
            await engine.async_restore_lights()

        # notify fired (with is_active already False) strictly before the restore ran.
        assert events == ["notify(active=False)", "reproduce_started", "reproduce_finished"]

    @pytest.mark.asyncio
    async def test_restore_notifies_even_when_reproduce_state_raises(self):
        notify = MagicMock()
        engine, hass = _make_async_engine(channels=1, notify=notify)
        hass.states.get.return_value = MagicMock()
        await engine.async_snapshot_lights()
        notify.reset_mock()

        reproduce_mock = AsyncMock(side_effect=RuntimeError("boom"))
        with patch.object(_ent, "async_reproduce_state", reproduce_mock):
            await engine.async_restore_lights()

        assert notify.called
        assert engine.is_active is False

    @pytest.mark.asyncio
    async def test_restore_times_out_and_notifies_when_reproduce_state_hangs(self, caplog):
        """A light that never answers must not hang teardown forever."""
        notify = MagicMock()
        engine, hass = _make_async_engine(channels=1, notify=notify)
        hass.states.get.return_value = MagicMock()
        await engine.async_snapshot_lights()
        notify.reset_mock()

        async def hangs_forever(*args, **kwargs):
            await asyncio.sleep(3600)

        with (
            patch.object(_ent, "RESTORE_TIMEOUT", 0.05),
            patch.object(_ent, "async_reproduce_state", hangs_forever),
        ):
            await asyncio.wait_for(engine.async_restore_lights(), timeout=1.0)

        assert notify.called
        assert engine.is_active is False
        assert "timed out" in caplog.text.lower()

    def test_last_frame_time_not_updated_on_invalid_frame(self):
        engine, _ = _make_async_engine()
        engine.last_frame_time = 0.0
        engine.handle_frame(b"garbage frame data")
        assert engine.last_frame_time == 0.0


# ---------------------------------------------------------------------------
# Service data — RGB mode
# ---------------------------------------------------------------------------


class TestServiceDataRGB:
    """Verify the actual service_data values written to mapping.pending_data in RGB mode."""

    def test_rgb_color_values(self):
        engine, hass = _make_engine(channels=1)
        channel = ChannelColor(channel_id=0, r=0xFF00, g=0x8000, b=0x1000)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        data = engine._mappings[0].pending_data
        assert data is not None
        assert data["rgb_color"] == [0xFF, 0x80, 0x10]

    def test_rgb_brightness_from_peak(self):
        engine, hass = _make_engine(channels=1)
        channel = ChannelColor(channel_id=0, r=0xFF00, g=0x8000, b=0x1000)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        data = engine._mappings[0].pending_data
        assert data["brightness"] == 0xFF

    def test_rgb_black_turns_the_light_off(self):
        # Brightness 0, which light.turn_on takes as "off": the same as XY black
        engine, hass = _make_engine(channels=1)
        channel = ChannelColor(channel_id=0, r=0x0000, g=0x0000, b=0x00FF)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        data = engine._mappings[0].pending_data
        assert data["brightness"] == 0

    def test_rgb_no_transition_in_slot(self):
        """Transition is set by the drain loop, not _schedule_update."""
        engine, hass = _make_engine(channels=1)
        channel = ChannelColor(channel_id=0, r=0xFF00, g=0x8000, b=0x1000)
        engine._schedule_update(channel, COLOR_SPACE_RGB)
        data = engine._mappings[0].pending_data
        assert "transition" not in data


# ---------------------------------------------------------------------------
# Service data — XY mode
# ---------------------------------------------------------------------------


class TestServiceDataXY:
    """Verify the actual service_data values written to mapping.pending_data in XY mode."""

    def test_xy_color_values(self):
        engine, hass = _make_engine(channels=1)
        # r=32768 → x ≈ 0.5, g=26214 → y ≈ 0.4, b=65535 → full brightness
        channel = ChannelColor(channel_id=0, r=32768, g=26214, b=65535)
        engine._schedule_update(channel, COLOR_SPACE_XY)
        data = engine._mappings[0].pending_data
        assert data is not None
        assert abs(data["xy_color"][0] - 0.5) < 0.001
        assert abs(data["xy_color"][1] - 0.4) < 0.001
        assert data["brightness"] == 255

    def test_xy_brightness_zero_maps_to_zero(self):
        engine, hass = _make_engine(channels=1)
        channel = ChannelColor(channel_id=0, r=32768, g=26214, b=0)
        engine._schedule_update(channel, COLOR_SPACE_XY)
        data = engine._mappings[0].pending_data
        assert data["brightness"] == 0

    def test_xy_no_transition_in_slot(self):
        """Transition is set by the drain loop, not _schedule_update."""
        engine, hass = _make_engine(channels=1)
        channel = ChannelColor(channel_id=0, r=32768, g=26214, b=65535)
        engine._schedule_update(channel, COLOR_SPACE_XY)
        data = engine._mappings[0].pending_data
        assert "transition" not in data


# ---------------------------------------------------------------------------
# reset_stats
# ---------------------------------------------------------------------------


class TestResetStats:
    """Test reset_stats() directly."""

    def test_resets_counters(self):
        engine, _ = _make_engine(channels=1)
        engine._total_frames_received = 42
        engine._total_commands_sent = 17
        engine.reset_stats()
        assert engine._total_frames_received == 0
        assert engine._total_commands_sent == 0

    def test_resets_first_frame_logged(self):
        engine, _ = _make_engine(channels=1)
        engine._first_frame_logged = True
        engine.reset_stats()
        assert engine._first_frame_logged is False


# ---------------------------------------------------------------------------
# FrameMailbox — single-slot coalescing of frames on the event loop
# ---------------------------------------------------------------------------

FrameMailbox = _ent.FrameMailbox
_v1_state_to_service_data = _ent._v1_state_to_service_data


class TestFrameMailbox:
    def test_freshest_frame_wins_and_only_one_callback_is_scheduled(self):
        loop = MagicMock()
        handled = []
        box = FrameMailbox(loop, handled.append)
        box.put(b"one")
        box.put(b"two")
        box.put(b"three")
        assert loop.call_soon.call_count == 1
        assert box.coalesced == 2
        # Simulate the loop running the scheduled callback
        loop.call_soon.call_args[0][0]()
        assert handled == [b"three"]
        # Slot is free again: next frame schedules a new callback
        box.put(b"four")
        assert loop.call_soon.call_count == 2

    @pytest.mark.asyncio
    async def test_delivers_on_a_real_loop(self):
        loop = asyncio.get_running_loop()
        got = asyncio.Event()
        frames = []

        def handler(f):
            frames.append(f)
            got.set()

        box = FrameMailbox(loop, handler)
        box.put(b"one")
        box.put(b"two")
        assert frames == []  # delivered a loop turn later, not inside put
        await asyncio.wait_for(got.wait(), 1)
        assert frames == [b"two"]


# ---------------------------------------------------------------------------
# Classic mode — v1 PUT /lights/{id}/state → service data
# ---------------------------------------------------------------------------


class TestV1StateTranslation:
    def test_xy_bri_transition(self):
        d = _v1_state_to_service_data({"xy": [0.3, 0.4], "bri": 127, "transitiontime": 4})
        assert d["_service"] == "turn_on"
        assert d["xy_color"] == [0.3, 0.4]
        assert d["brightness"] == round(127 * 255 / 254)
        assert d["transition"] == 0.4

    def test_off(self):
        d = _v1_state_to_service_data({"on": False, "transitiontime": 10})
        assert d == {"_service": "turn_off", "transition": 1.0}

    def test_hue_sat_and_ct(self):
        assert _v1_state_to_service_data({"hue": 32768, "sat": 254})["hs_color"] == [180.0, 100.0]
        assert _v1_state_to_service_data({"ct": 250})["color_temp_kelvin"] == 4000

    def test_on_only_is_a_bare_turn_on(self):
        assert _v1_state_to_service_data({"on": True}) == {"_service": "turn_on"}

    def test_empty_or_unknown_keys_are_ignored(self):
        assert _v1_state_to_service_data({}) == {}
        assert _v1_state_to_service_data({"alert": "select"}) == {}


class TestHandleLightCommand:
    def test_merges_successive_puts_for_one_light(self):
        engine, hass = _make_engine(channels=3)
        engine.handle_light_command(1, {"xy": [0.3, 0.4], "transitiontime": 4})
        engine.handle_light_command(1, {"bri": 254, "transitiontime": 4})
        m = engine._mappings[1]
        assert m.dirty and m.explicit_transition
        assert m.pending_data["entity_id"] == "light.test_1"
        assert m.pending_data["xy_color"] == [0.3, 0.4]
        assert m.pending_data["brightness"] == 255
        hass.async_create_task.assert_called_once()  # drain loop started

    def test_off_discards_queued_colour(self):
        engine, _ = _make_engine(channels=2)
        engine.handle_light_command(1, {"xy": [0.3, 0.4]})
        engine.handle_light_command(1, {"on": False})
        assert engine._mappings[1].pending_data == {
            "_service": "turn_off",
            "entity_id": "light.test_1",
        }

    def test_colour_after_queued_off_is_ignored_but_on_supersedes(self):
        engine, _ = _make_engine(channels=2)
        engine.handle_light_command(1, {"on": False})
        engine.handle_light_command(1, {"xy": [0.3, 0.4]})  # TV splits fields into PUTs
        assert engine._mappings[1].pending_data["_service"] == "turn_off"
        assert "xy_color" not in engine._mappings[1].pending_data
        engine.handle_light_command(1, {"on": True, "bri": 254})
        assert engine._mappings[1].pending_data == {
            "_service": "turn_on",
            "brightness": 255,
            "entity_id": "light.test_1",
        }

    def test_classic_put_replaces_a_stream_mode_slot(self):
        engine, _ = _make_engine(channels=1)
        engine._schedule_update(ChannelColor(0, 30000, 30000, 60000), COLOR_SPACE_XY)
        engine.handle_light_command(0, {"bri": 254})
        assert "xy_color" not in engine._mappings[0].pending_data
        assert engine._mappings[0].explicit_transition

    def test_unknown_light_ignored(self):
        engine, hass = _make_engine(channels=1)
        engine.handle_light_command(9, {"on": True})
        hass.async_create_task.assert_not_called()


# ---------------------------------------------------------------------------
# Drain loop — really runs on the event loop
# ---------------------------------------------------------------------------


def _make_live_engine(channels: int = 2, states: dict | None = None, notify=None):
    """Engine on a real loop; hass.services.async_call is an AsyncMock."""
    hass = MagicMock()
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    hass.services.async_call = AsyncMock()
    states = states or {}

    def get_state(entity_id):
        st = MagicMock()
        st.state = states.get(entity_id, "on")
        return st

    hass.states.get = get_state
    mappings = [LightMapping(channel_id=i, entity_id=f"light.test_{i}") for i in range(channels)]
    return EntertainmentEngine(hass, mappings, notify=notify), hass


class TestDrainLoop:
    @pytest.mark.asyncio
    async def test_classic_commands_are_sent_and_loop_exits_when_idle(self):
        engine, hass = _make_live_engine()
        with patch.object(_ent, "CLASSIC_DRAIN_IDLE", 0.05):
            engine.handle_light_command(0, {"xy": [0.3, 0.4], "bri": 254, "transitiontime": 4})
            engine.handle_light_command(1, {"on": False})
            await asyncio.sleep(0.2)
        calls = hass.services.async_call.await_args_list
        assert [c.args[1] for c in calls] == ["turn_on", "turn_off"]
        assert calls[0].args[2] == {
            "entity_id": "light.test_0",
            "xy_color": [0.3, 0.4],
            "brightness": 255,
            "transition": 0.4,
        }
        assert engine._drain_task.done()

    @pytest.mark.asyncio
    async def test_unavailable_light_is_skipped_and_logged_once(self, caplog):
        engine, hass = _make_live_engine(states={"light.test_0": "unavailable"})
        with patch.object(_ent, "CLASSIC_DRAIN_IDLE", 0.05):
            engine.handle_light_command(0, {"on": True})
            engine.handle_light_command(1, {"on": True})
            await asyncio.sleep(0.1)
            engine.handle_light_command(0, {"bri": 10})
            await asyncio.sleep(0.15)
        entities = [c.args[2]["entity_id"] for c in hass.services.async_call.await_args_list]
        assert entities == ["light.test_1"]
        assert caplog.text.count("light.test_0 is unavailable") == 1

    @pytest.mark.asyncio
    async def test_classic_commands_before_a_session_are_not_counted_in_it(self, caplog):
        engine, hass = _make_live_engine(channels=1)
        engine.handle_light_command(0, {"on": True})
        await asyncio.sleep(0.05)
        assert hass.services.async_call.await_count == 1  # a classic command, counted
        await engine.async_snapshot_lights()
        assert engine.stats["session_commands_sent"] == 0
        engine.handle_frame(_v2_header() + _v2_channel(0, 1000, 2000, 3000))
        await asyncio.sleep(0.05)
        assert engine.stats["session_frames_received"] == 1
        assert engine.stats["session_commands_sent"] == 1
        caplog.set_level(logging.INFO)
        await engine.async_restore_lights()
        assert "1 frames received, 1 commands sent to lights" in caplog.text

    @pytest.mark.asyncio
    async def test_first_frame_is_logged_for_the_session_not_a_stray_one(self, caplog):
        engine, _hass = _make_live_engine(channels=1)
        caplog.set_level(logging.INFO)
        frame = _v2_header() + _v2_channel(0, 1000, 2000, 3000)
        engine.handle_frame(frame)  # stray: no session
        assert "First HueStream frame" not in caplog.text
        await engine.async_snapshot_lights()
        engine.handle_frame(frame)
        engine.handle_frame(frame)
        assert caplog.text.count("First HueStream frame") == 1
        await engine.async_restore_lights()
        engine.handle_frame(frame)  # late, after the session
        await engine.async_snapshot_lights()
        engine.handle_frame(frame)
        assert caplog.text.count("First HueStream frame") == 2
        await engine.async_restore_lights()

    @pytest.mark.asyncio
    async def test_stream_frames_get_dynamic_transition(self):
        engine, hass = _make_live_engine(channels=1)
        await engine.async_snapshot_lights()
        engine._schedule_update(ChannelColor(0, 30000, 30000, 60000), COLOR_SPACE_XY)
        await asyncio.sleep(0.05)
        first = hass.services.async_call.await_args_list[0].args[2]
        assert first["transition"] == 0  # first command snaps
        await engine.async_restore_lights()

    @pytest.mark.asyncio
    async def test_snapshot_is_not_retaken_while_active(self):
        engine, hass = _make_live_engine(channels=1)
        await engine.async_snapshot_lights()
        saved = engine._saved_states
        await engine.async_snapshot_lights()
        assert engine._saved_states is saved
        await engine.async_restore_lights()


# ---------------------------------------------------------------------------
# is_driving_lights — what the binary sensor reports
# ---------------------------------------------------------------------------


class TestIsDrivingLights:
    def test_false_when_idle(self):
        engine, _ = _make_engine()
        assert engine.is_driving_lights is False

    @pytest.mark.asyncio
    async def test_true_while_dtls_stream_active(self):
        engine, hass = _make_live_engine(channels=1)
        await engine.async_snapshot_lights()
        assert engine.is_driving_lights is True
        await engine.async_restore_lights()
        assert engine.is_driving_lights is False

    @pytest.mark.asyncio
    async def test_true_during_classic_command_and_false_after_idle_timeout(self):
        notify = MagicMock()
        engine, hass = _make_live_engine(notify=notify)
        with patch.object(_ent, "CLASSIC_DRAIN_IDLE", 0.05):
            engine.handle_light_command(0, {"on": True})
            assert engine.is_driving_lights is True
            assert engine.is_active is False  # classic mode never touches the DTLS flag
            await asyncio.sleep(0.2)
        assert engine.is_driving_lights is False
        # Notified both when the drain loop started and when it went idle.
        assert notify.call_count >= 2

    @pytest.mark.asyncio
    async def test_classic_command_notifies_immediately(self):
        notify = MagicMock()
        engine, hass = _make_live_engine(notify=notify)
        with patch.object(_ent, "CLASSIC_DRAIN_IDLE", 0.05):
            engine.handle_light_command(0, {"on": True})
            assert notify.called  # fired synchronously, not after the command was sent
            await asyncio.sleep(0.2)

    @pytest.mark.asyncio
    async def test_restore_clears_drain_running_even_if_the_task_never_ran(self):
        """A task cancelled before its first step never executes its body, so
        the drain loop's own `finally` can't reset `_drain_running` — restore
        must do it itself, or classic mode is dead until the next reload."""
        engine, _ = _make_live_engine(channels=1)
        await engine.async_snapshot_lights()  # creates the drain task, not yet started
        await engine.async_restore_lights()  # cancels it before the loop ever ran
        assert engine._drain_running is False
        assert engine.status == "idle"
        engine.handle_light_command(0, {"on": True})
        assert engine.is_driving_lights is True  # a fresh drain task was started
        engine._drain_task.cancel()
