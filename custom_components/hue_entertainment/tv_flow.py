"""Flow steps for the JointSpace input, shared by the config and options flows.

``tv`` asks for the TV's address and checks it with the client the poller
uses; ``tv_pin`` pairs when the TV wants it; ``tv_position`` asks, light by
light, which part of the screen's border the light follows.
"""

from __future__ import annotations

import asyncio
from typing import Any

import voluptuous as vol
from homeassistant.data_entry_flow import FlowHandler
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import (
    CONF_LIGHTS,
    CONF_TV_HOST,
    CONF_TV_PASSWORD,
    CONF_TV_POSITIONS,
    CONF_TV_USERNAME,
    DOMAIN,
)
from .jointspace import (
    POSITION_AUTO,
    JointSpaceClient,
    TVAuthError,
    TVBadTopology,
    TVError,
    TVTimeout,
    parse_position,
)
from .light_test import async_blink

CONF_TV_PAIR_AGAIN = "tv_pair_again"
CONF_PIN = "pin"
CONF_POSITION = "position"

# Offered directions, as degrees clockwise from straight up. Any value from 0
# to below 360 is a valid stored position; these are the ones with a label.
DIRECTIONS = ("0", "45", "90", "135", "180", "225", "270", "315")


def tv_error(err: TVError) -> str:
    """Form error key for a failed request to the TV."""
    if isinstance(err, TVAuthError):
        return "invalid_auth"
    if isinstance(err, TVBadTopology):
        return "invalid_topology"
    if isinstance(err, TVTimeout):
        return "timeout"
    return "cannot_connect"


class TVFlowMixin(FlowHandler):
    """The ``tv`` → ``tv_pin`` → ``tv_position`` steps.

    The flow using it provides ``_tv_current`` (settings to start from; empty
    for a new entry) and ``_tv_finish`` (what to do with the result).
    """

    _tv_lights: list[str]
    _tv_edit_lights = False  # True where the ``tv`` step also selects the lights
    _tv_host = ""
    _tv_username: str | None = None
    _tv_password: str | None = None
    _tv_paired_host: str | None = None  # address paired with during this flow
    _tv_paired: tuple[str | None, str | None] = (None, None)
    _tv_client: JointSpaceClient | None = None
    _tv_pair_state: dict[str, Any] | None = None
    _tv_positions: dict[str, str]
    _tv_index = 0
    _tv_blink: asyncio.Task[None] | None = None

    def _tv_current(self) -> dict[str, Any]:
        return {}

    def _tv_finish(self, settings: dict[str, Any]) -> Any:
        raise NotImplementedError

    async def async_step_tv(self, user_input: dict[str, Any] | None = None) -> Any:
        """The TV's address; checked by asking the TV for its Ambilight layout."""
        current = self._tv_current()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_TV_HOST].strip()
            if self._tv_edit_lights:
                self._tv_lights = user_input[CONF_LIGHTS]
            # Credentials belong to an address: the one paired with in this
            # flow, or the entry's. Any other address has none, whatever was
            # typed in between.
            if host == self._tv_paired_host:
                self._tv_username, self._tv_password = self._tv_paired
            elif host == current.get(CONF_TV_HOST) and not user_input.get(CONF_TV_PAIR_AGAIN):
                self._tv_username = current.get(CONF_TV_USERNAME)
                self._tv_password = current.get(CONF_TV_PASSWORD)
            else:
                self._tv_username = self._tv_password = None
            self._tv_host = host
            client = JointSpaceClient(host, self._tv_username, self._tv_password)
            try:
                await client.system()
                if client.needs_pairing and self._tv_username is None:
                    self._tv_pair_state = await client.pair_request()
                    self._tv_client = client
                    return await self.async_step_tv_pin()
                await client.topology()
            except TVError as err:
                errors["base"] = tv_error(err)
            else:
                return await self._tv_first_position()
            finally:
                await client.close()
        return self._tv_form(errors, user_input)

    def _tv_form(self, errors: dict[str, str], user_input: dict[str, Any] | None = None) -> Any:
        current = self._tv_current()
        if user_input is None and self._tv_host:
            user_input = {CONF_TV_HOST: self._tv_host, CONF_LIGHTS: self._tv_lights}
        schema: dict[Any, Any] = {}
        if self._tv_edit_lights:
            lights = (user_input or current).get(CONF_LIGHTS, [])
            schema[vol.Required(CONF_LIGHTS, default=lights)] = EntitySelector(
                EntitySelectorConfig(domain="light", multiple=True)
            )
        host = (user_input or current).get(CONF_TV_HOST, "")
        schema[vol.Required(CONF_TV_HOST, default=host)] = TextSelector()
        if self._tv_edit_lights:
            schema[vol.Optional(CONF_TV_PAIR_AGAIN, default=False)] = BooleanSelector()
        return self.async_show_form(step_id="tv", data_schema=vol.Schema(schema), errors=errors)

    async def async_step_tv_pin(self, user_input: dict[str, Any] | None = None) -> Any:
        """The PIN the TV shows after a pairing request."""
        errors: dict[str, str] = {}
        client = self._tv_client
        assert client is not None and self._tv_pair_state is not None
        if user_input is not None:
            try:
                try:
                    self._tv_username, self._tv_password = await client.pair_grant(
                        self._tv_pair_state, user_input[CONF_PIN].strip()
                    )
                except TVTimeout as err:
                    errors["base"] = tv_error(err)
                except TVError:
                    # Wrong or expired PIN: the TV shows a new one on request
                    errors["base"] = "invalid_auth"
                    self._tv_pair_state = await client.pair_request()
                else:
                    # Paired. A failure from here on is not about the PIN.
                    self._tv_paired_host = self._tv_host
                    self._tv_paired = (self._tv_username, self._tv_password)
                    try:
                        await client.topology()
                    except TVError as err:
                        return self._tv_form({"base": tv_error(err)})
                    return await self._tv_first_position()
            except TVError as err:
                errors["base"] = tv_error(err)
            finally:
                await client.close()
        return self.async_show_form(
            step_id="tv_pin",
            data_schema=vol.Schema({vol.Required(CONF_PIN): TextSelector()}),
            errors=errors,
        )

    async def _tv_first_position(self) -> Any:
        stored = self._tv_current().get(CONF_TV_POSITIONS) or {}
        self._tv_positions = {
            entity_id: _stored(stored.get(entity_id)) for entity_id in self._tv_lights
        }
        self._tv_index = 0
        return await self.async_step_tv_position()

    async def async_step_tv_position(self, user_input: dict[str, Any] | None = None) -> Any:
        """One light per form: the part of the screen's border it follows.

        The light blinks as its form opens, to show which one it is.
        """
        if self._tv_blink is not None:
            # Let it end: the next step may be a session, which would take a
            # light in the middle of blinking for how it was before.
            await asyncio.wait({self._tv_blink})
            self._tv_blink = None
        if user_input is not None:
            self._tv_positions[self._tv_lights[self._tv_index]] = user_input[CONF_POSITION]
            self._tv_index += 1
        if self._tv_index >= len(self._tv_lights):
            return self._tv_finish(
                {
                    CONF_LIGHTS: self._tv_lights,
                    CONF_TV_HOST: self._tv_host,
                    CONF_TV_USERNAME: self._tv_username,
                    CONF_TV_PASSWORD: self._tv_password,
                    CONF_TV_POSITIONS: self._tv_positions,
                }
            )
        entity_id = self._tv_lights[self._tv_index]
        position = self._tv_positions[entity_id]
        options = [POSITION_AUTO, *DIRECTIONS]
        if position not in options:
            options.append(position)  # a finer angle set outside this form
        state = self.hass.states.get(entity_id)
        if all(
            other.runtime_data.engine.status == "idle"
            for other in self.hass.config_entries.async_loaded_entries(DOMAIN)
        ):
            self._tv_blink = self.hass.async_create_background_task(
                async_blink(self.hass, entity_id), name=f"{DOMAIN}_blink"
            )
        return self.async_show_form(
            step_id="tv_position",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_POSITION, default=position): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            translation_key="tv_position",
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            description_placeholders={
                "light": state.name if state else entity_id,
                "number": str(self._tv_index + 1),
                "count": str(len(self._tv_lights)),
            },
        )


def _stored(value: Any) -> str:
    """A stored position as the form shows it: ``auto`` or the degrees as text."""
    degrees = parse_position(value)
    if degrees is None:
        return POSITION_AUTO
    return str(int(degrees)) if degrees.is_integer() else str(degrees)
