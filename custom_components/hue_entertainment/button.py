"""Button: show a test picture on the lights."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .binary_sensor import bridge_device_info

if TYPE_CHECKING:
    from . import HueEntertainmentConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HueEntertainmentConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the light test button."""
    async_add_entities([HueEntertainmentTestButton(entry)])


class HueEntertainmentTestButton(ButtonEntity):
    """Shows for a few seconds which colour each light follows where."""

    _attr_has_entity_name = True
    _attr_translation_key = "test_lights"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: HueEntertainmentConfigEntry) -> None:
        self._start = entry.runtime_data.start_light_test
        self._attr_unique_id = f"{entry.entry_id}_test_lights"
        self._attr_device_info = bridge_device_info(entry.runtime_data)

    async def async_press(self) -> None:
        self._start()
