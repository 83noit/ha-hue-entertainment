"""Ways to see on the lights themselves whether they are set up right.

``picture_channels``: a still picture with a colour for every position, for the
"Test lights" button. All the lights at once, so that it doesn't take a fast
radio to follow. ``async_blink``: which light is this?
"""

from __future__ import annotations

import asyncio
import colorsys
import logging
from typing import TYPE_CHECKING, Any

from .entertainment import ChannelColor
from .jointspace import RGB, SIDES, Topology, light_colors, resolve_lights, to_channels

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

TEST_SECONDS = 10
TEST_FRAME_INTERVAL = 1.0  # well within the frame watchdog's patience

# White below: with these, the mixtures in the corners differ from the sides
# and from each other.
SIDE_COLOURS: dict[str, RGB] = {
    "left": (255, 0, 0),
    "top": (0, 255, 0),
    "right": (0, 0, 255),
    "bottom": (255, 255, 255),
}
_SCREEN = Topology(left=8, top=8, right=8, bottom=8)

BLINK_INTERVAL = 0.5
BLINK_TIMEOUT = 8.0
BLINK_RESTORE_TIMEOUT = 4.0


def picture_channels(count: int, positions: list[Any] | None) -> list[ChannelColor]:
    """The colour each of the lights should show.

    With positions around the screen (JointSpace): that of their side. Without
    (bridge, where the TV's own menu places them): from red for the first
    light to blue for the last, which tells them apart in the order the bridge
    announces them in.
    """
    colours: list[RGB | None]
    if positions is not None:
        picture = {
            (side, index): SIDE_COLOURS[side]
            for side in SIDES
            for index in range(_SCREEN.count(side))
        }
        colours = light_colors(picture, resolve_lights(_SCREEN, positions))
    else:
        colours = []
        for index in range(count):
            hue = 2 / 3 * index / max(count - 1, 1)
            r, g, b = colorsys.hsv_to_rgb(hue, 1, 1)
            colours.append((round(r * 255), round(g * 255), round(b * 255)))
    return to_channels(colours)


async def async_blink(hass: HomeAssistant, entity_id: str) -> None:
    """Switch a light off and on twice (or on and off), then put it back. Best effort."""
    # Here, not at the top: the rest of the module does without Home Assistant
    from homeassistant.helpers.state import async_reproduce_state  # noqa: PLC0415

    before = hass.states.get(entity_id)
    if before is None or before.state not in ("on", "off"):
        return
    services = ["turn_off", "turn_on"] if before.state == "on" else ["turn_on", "turn_off"]

    async def switch(service: str) -> None:
        await hass.services.async_call("light", service, {"entity_id": entity_id}, blocking=True)

    complete = False
    try:
        async with asyncio.timeout(BLINK_TIMEOUT):
            for service in services * 2:
                await switch(service)
                await asyncio.sleep(BLINK_INTERVAL)
        complete = True
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Could not blink %s", entity_id, exc_info=True)
    finally:
        try:
            async with asyncio.timeout(BLINK_RESTORE_TIMEOUT):
                if not complete:
                    # Whatever its reported state: that may not be the real one now
                    await switch(services[1])
                await async_reproduce_state(hass, [before])
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not put %s back", entity_id, exc_info=True)
