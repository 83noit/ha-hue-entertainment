"""Diagnostics support for Hue Entertainment Bridge."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from . import HueEntertainmentConfigEntry

TO_REDACT = {"clientkey", "initial_users", "tv_username", "tv_password"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HueEntertainmentConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry (no PSKs or full usernames)."""
    data = entry.runtime_data
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "bridge": {
            "bridge_id": data.bridge_id,
            "entertainment_active": data.api_server.entertainment_active,
            "entertainment_owner": _short(data.api_server.entertainment_owner),
            "paired_users": [
                {"username": _short(name), "devicetype": info.get("devicetype")}
                for name, info in data.user_store.users.items()
            ],
        },
        "engine": data.engine.stats,
        "dtls": {"frames_coalesced_in_mailbox": data.mailbox.coalesced},
        "jointspace": None if data.poller is None else data.poller.stats,
    }


def _short(username: str | None) -> str | None:
    return None if username is None else f"{username[:6]}…"
