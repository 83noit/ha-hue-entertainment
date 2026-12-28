"""Diagnostics support for Hue Entertainment Bridge."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_BIND_IP, CONF_TV_HOST, CONF_TV_PASSWORD, CONF_TV_USERNAME

if TYPE_CHECKING:
    from . import HueEntertainmentConfigEntry

TO_REDACT = {
    "clientkey",
    "initial_users",
    CONF_TV_USERNAME,
    CONF_TV_PASSWORD,
    CONF_TV_HOST,
    CONF_BIND_IP,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HueEntertainmentConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry (no PSKs, full usernames or addresses)."""
    data = entry.runtime_data
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "bridge": {
            "bridge_id": data.bridge_id,
            "ssdp": data.ssdp is not None and data.ssdp.is_running,
            "entertainment_active": data.api_server.entertainment_active,
            "entertainment_owner": _short(data.api_server.entertainment_owner),
            "paired_users": [
                {"username": _short(name), "devicetype": info.get("devicetype")}
                for name, info in data.user_store.users.items()
            ],
        },
        "engine": data.engine.stats,
        "dtls": {"frames_coalesced_in_mailbox": data.mailbox.coalesced},
        "jointspace": None if data.poller is None else _without_host(entry, data.poller.stats),
        "events": data.history.as_list(),
    }


def _without_host(entry: HueEntertainmentConfigEntry, stats: dict[str, Any]) -> dict[str, Any]:
    """The poller's stats with the TV's address taken out of the last error's text."""
    error = stats["last_error"]
    for host in {source.get(CONF_TV_HOST) for source in (entry.data, entry.options)}:
        if error and host:
            error = error.replace(host, REDACTED)
    return {**stats, "last_error": error}


def _short(username: str | None) -> str | None:
    return None if username is None else f"{username[:6]}…"
