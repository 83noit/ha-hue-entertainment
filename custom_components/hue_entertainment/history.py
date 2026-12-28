"""The last things that happened, for the diagnostics download."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime

HISTORY_SIZE = 64


class EventHistory:
    """The latest events, oldest first. In memory only.

    For changes of state (a session starts, the TV is lost), never for what
    happens with every frame: that would push everything else out. No
    addresses or credentials: people attach their diagnostics to bug reports.
    """

    def __init__(self) -> None:
        self._events: deque[tuple[datetime, str]] = deque(maxlen=HISTORY_SIZE)

    def add(self, event: str) -> None:
        self._events.append((datetime.now(UTC), event))

    def as_list(self) -> list[str]:
        return [f"{when.isoformat(timespec='seconds')} {event}" for when, event in self._events]
