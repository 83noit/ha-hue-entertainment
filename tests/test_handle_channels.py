"""EntertainmentEngine.handle_channels: the entry point every input feeds."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

from tests.engine_harness import EntertainmentEngine, LightMapping
from tests.engine_harness import const as _const
from tests.engine_harness import ent as _ent

ChannelColor = _ent.ChannelColor
COLOR_SPACE_RGB = _const.COLOR_SPACE_RGB
COLOR_SPACE_XY = _const.COLOR_SPACE_XY


def _engine(lights: int = 3) -> EntertainmentEngine:
    mappings = [LightMapping(channel_id=i + 1, entity_id=f"light.test_{i}") for i in range(lights)]
    return EntertainmentEngine(MagicMock(), mappings)


def _dirty(engine: EntertainmentEngine) -> set[str]:
    return {m.entity_id for m in engine._mappings.values() if m.dirty}


def test_channel_ids_are_light_ids():
    engine = _engine()
    engine.handle_channels([ChannelColor(3, 0xFFFF, 0, 0)], COLOR_SPACE_RGB)
    assert _dirty(engine) == {"light.test_2"}
    assert engine._mappings[3].pending_data == {
        "entity_id": "light.test_2",
        "rgb_color": [255, 0, 0],
        "brightness": 255,
    }


def test_unknown_channel_id_is_ignored():
    engine = _engine()
    engine.handle_channels([ChannelColor(0, 0xFFFF, 0, 0)], COLOR_SPACE_RGB)
    assert not _dirty(engine)
    assert engine.stats["session_frames_received"] == 1


def test_color_space_is_passed_through():
    engine = _engine(1)
    engine.handle_channels([ChannelColor(1, 0x8000, 0x4000, 0xFFFF)], COLOR_SPACE_XY)
    assert "xy_color" in engine._mappings[1].pending_data


def test_stamps_last_frame_time_and_counts():
    engine = _engine()
    before = time.monotonic()
    engine.handle_channels([ChannelColor(1, 0xFFFF, 0, 0)], COLOR_SPACE_RGB)
    engine.handle_channels([ChannelColor(1, 0, 0xFFFF, 0)], COLOR_SPACE_RGB)
    assert engine.last_frame_time >= before
    assert engine.stats["session_frames_received"] == 2


def test_suppressed_frame_counts_but_has_no_effect():
    engine = _engine()
    engine._paused_until = time.monotonic() + 30
    engine.handle_channels([ChannelColor(1, 0xFFFF, 0, 0)], COLOR_SPACE_RGB)
    assert not _dirty(engine)
    assert engine.stats["session_frames_received"] == 1
    assert engine.last_frame_time > 0


def test_last_frame_time_not_stamped_while_forcing_a_release():
    engine = _engine()
    engine._releasing = True
    engine._release_forcing = True
    engine.handle_channels([ChannelColor(1, 0xFFFF, 0, 0)], COLOR_SPACE_RGB)
    assert engine.last_frame_time == 0.0
    assert engine.stats["session_frames_received"] == 1
    assert not _dirty(engine)
