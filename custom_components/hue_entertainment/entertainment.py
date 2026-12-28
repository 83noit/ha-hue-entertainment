"""Parse HueStream frames and dispatch colour updates to HA lights."""

from __future__ import annotations

import asyncio
import logging
import math
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.state import async_reproduce_state

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant, State

from .const import (
    BLACK_BELOW,
    BRIGHTNESS_TOLERANCE_16BIT,
    CIE_TOLERANCE,
    CLASSIC_DRAIN_IDLE,
    COLOR_SPACE_XY,
    COMMAND_TIMEOUT,
    DEFAULT_SETTLE_SECONDS,
    DEFAULT_YIELD_SECONDS,
    DRAIN_STOP_TIMEOUT,
    FRAME_GAP,
    HUESTREAM_CHANNEL_SIZE,
    HUESTREAM_HEADER,
    HUESTREAM_HEADER_SIZE,
    JUMP_BRIGHTNESS,
    JUMP_CIE,
    MIN_COMMAND_INTERVAL,
    RESTORE_TIMEOUT,
    RESTORE_TRANSITION,
    RETRY_MAX,
    RETRY_MIN,
    STATE_REPORT_DELAY,
)
from .history import EventHistory

# homeassistant.const, inlined so the module imports without HA
STATE_ON = "on"
STATE_OFF = "off"
STATE_UNAVAILABLE = "unavailable"

# V1 protocol sizes (not in const.py — only used here)
_V1_HEADER_SIZE = 16
_V1_CHANNEL_SIZE = 9

_LOGGER = logging.getLogger(__name__)


@dataclass
class ChannelColor:
    """Colour state for a single channel.

    Values are raw 16-bit unsigned integers (0-65535) for both RGB and XY modes.
    The interpretation depends on the frame's colorspace byte:
    - RGB: r/g/b are red/green/blue intensities.
    - XY:  r/g are CIE x/y (scaled: x = r / 65535), b is brightness.
    """

    channel_id: int
    r: int
    g: int
    b: int


@dataclass
class LightMapping:
    """Map a channel ID to an HA light entity."""

    channel_id: int
    entity_id: str
    # Tolerance tracking (last dispatched values)
    last_r: int = -1
    last_g: int = -1
    last_b: int = -1
    # Coalesce slot: freshest service_data waiting to be sent
    pending_data: dict[str, Any] | None = field(default=None, repr=False)
    dirty: bool = False
    # Timestamp of last successful send — used to derive dynamic transition
    last_sent: float = 0.0
    # The stream colour last sent, and since when a newer one has been waiting
    shown: dict[str, Any] | None = field(default=None, repr=False)
    waiting_since: float = 0.0
    # When the light may be sent its next command
    not_before: float = 0.0
    # Failed stream commands in a row, and when the next one may be sent
    failures: int = 0
    retry_at: float = 0.0
    # Classic mode (v1 REST): pending_data carries its own transition
    explicit_transition: bool = False
    # Logged once per unavailable spell so the drain loop doesn't spam
    unavailable_logged: bool = False
    # Likewise for a light that does not answer
    slow_logged: bool = False
    # Sent a command in this session: only then is there something to restore
    touched: bool = False
    # Switched off by somebody else during this session: left alone until it is
    # switched on again, and not restored
    switched_off: bool = False
    # A command is under way
    sending: bool = False
    # Until when an "off" (or, for a light switched off, an "on") may be our doing
    off_is_ours_until: float = 0.0
    on_is_ours_until: float = 0.0
    # Until when the last command that lights it may still reach it
    lands_until: float = 0.0
    # Reported on, while that could be our doing: looked at again afterwards
    seen_on: bool = False

    def forget_colour(self) -> None:
        """Take the light's colour as unknown, so that the next frame is sent.

        On a still picture every frame resembles the last one: a colour that
        never arrived would otherwise be missing until the picture changes.
        """
        self.last_r = self.last_g = self.last_b = -1
        self.last_sent = 0.0
        self.shown = None


def _parse_v2_channels(data: bytes) -> list[ChannelColor]:
    """Parse v2 channel data (7 bytes per channel after 52-byte header)."""
    channels = []
    offset = HUESTREAM_HEADER_SIZE
    while offset + HUESTREAM_CHANNEL_SIZE <= len(data):
        channel_id = data[offset]
        val1 = struct.unpack(">H", data[offset + 1 : offset + 3])[0]
        val2 = struct.unpack(">H", data[offset + 3 : offset + 5])[0]
        val3 = struct.unpack(">H", data[offset + 5 : offset + 7])[0]
        channels.append(ChannelColor(channel_id, val1, val2, val3))
        offset += HUESTREAM_CHANNEL_SIZE
    return channels


def _parse_v1_channels(data: bytes) -> list[ChannelColor]:
    """Parse v1 channel data (9 bytes per channel after 16-byte header)."""
    channels = []
    offset = _V1_HEADER_SIZE
    while offset + _V1_CHANNEL_SIZE <= len(data):
        # v1: 1 byte type, 2 bytes light ID, 2+2+2 bytes colour
        light_id = struct.unpack(">H", data[offset + 1 : offset + 3])[0]
        val1 = struct.unpack(">H", data[offset + 3 : offset + 5])[0]
        val2 = struct.unpack(">H", data[offset + 5 : offset + 7])[0]
        val3 = struct.unpack(">H", data[offset + 7 : offset + 9])[0]
        channels.append(ChannelColor(light_id, val1, val2, val3))
        offset += _V1_CHANNEL_SIZE
    return channels


def parse_huestream_frame(
    data: bytes,
) -> tuple[int, int, list[ChannelColor]] | None:
    """Parse a HueStream frame into (version, colorspace, channels).

    Returns None if the frame is invalid (bad magic, too short, unknown version).
    Pure function — no HA dependency.
    """
    if not data.startswith(HUESTREAM_HEADER):
        return None

    # Need at least 15 bytes to read version (byte 9) and colorspace (byte 14)
    if len(data) < 15:
        return None

    api_version = data[9]
    color_space = data[14]

    if api_version == 0x02:
        if len(data) < HUESTREAM_HEADER_SIZE:
            return None
        channels = _parse_v2_channels(data)
    elif api_version == 0x01:
        if len(data) < _V1_HEADER_SIZE + _V1_CHANNEL_SIZE:
            return None
        channels = _parse_v1_channels(data)
    else:
        _LOGGER.warning("Unknown HueStream API version: %d", api_version)
        return None

    return (api_version, color_space, channels)


def _v1_state_to_service_data(body: dict[str, Any]) -> dict[str, Any]:
    """Translate a Hue v1 light state body into light.turn_on/turn_off data."""
    data: dict[str, Any] = {}
    if "transitiontime" in body:
        try:
            data["transition"] = max(int(body["transitiontime"]), 0) / 10
        except (TypeError, ValueError):
            pass
    if body.get("on") is False:
        data["_service"] = "turn_off"
        return data
    if "bri" in body:
        try:
            bri = int(body["bri"])
        except (TypeError, ValueError):
            bri = 254
        data["brightness"] = max(1, min(255, round(bri * 255 / 254)))
    xy = body.get("xy")
    if isinstance(xy, list) and len(xy) == 2:
        data["xy_color"] = [float(xy[0]), float(xy[1])]
    elif "hue" in body or "sat" in body:
        hue = float(body.get("hue", 0)) / 65535 * 360
        sat = float(body.get("sat", 254)) / 254 * 100
        data["hs_color"] = [round(hue, 2), round(sat, 2)]
    elif "ct" in body:
        try:
            mired = int(body["ct"])
            if mired > 0:
                data["color_temp_kelvin"] = round(1_000_000 / mired)
        except (TypeError, ValueError):
            pass
    if not data and body.get("on") is not True:
        return {}
    data["_service"] = "turn_on"
    return data


class FrameMailbox:
    """Single slot between the DTLS server's frame callback and the engine.

    The TV sends ~25 frames/s, and the DTLS server delivers each one to its
    callback on the event loop. Parsing every frame of a burst (after the
    loop was busy for a moment) would be wasted work: only the freshest
    matters. ``put`` keeps that one and schedules at most one delivery, so
    however many frames arrive in a row, one is parsed, a loop turn later.

    It does not keep callbacks from queueing up on a stalled loop: that
    happens before ``put`` is called. ``put`` must be called on the event
    loop, as dtls-psk calls its frame callback (from 0.2.0 it has no thread
    of its own).
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, handler: Callable[[bytes], None]) -> None:
        self._loop = loop
        self._handler = handler
        self._latest: bytes | None = None
        self._scheduled = False
        self.coalesced = 0  # frames superseded before the loop got to them

    def put(self, frame: bytes) -> None:
        """Store the freshest frame and schedule one delivery (on the event loop)."""
        if self._latest is not None:
            self.coalesced += 1
        self._latest = frame
        if self._scheduled:
            return
        self._scheduled = True
        self._loop.call_soon(self._deliver)

    def _deliver(self) -> None:
        frame, self._latest = self._latest, None
        self._scheduled = False
        if frame is not None:
            self._handler(frame)


def _is_redundant(black: bool, was_black: bool, similar: bool) -> bool:
    """Whether a colour need not be sent, given the last one.

    Black turns a light off, so the step to it always counts, however small:
    skipped, a light at the end of a fade would stay on, dimly, for the whole
    dark scene. The way back has to exceed the tolerance as any change does,
    which keeps a nearly black picture from switching lights on and off.
    """
    return was_black if black else similar


def _tolerance(level: int) -> int:
    """How much a colour may differ from the last one unnoticed (16-bit values).

    In the dark a small step is a visible one, so there it is a quarter of the
    light's level. A light that is off takes the full tolerance to come on.
    """
    if level < BLACK_BELOW * 257:
        return BRIGHTNESS_TOLERANCE_16BIT
    return min(BRIGHTNESS_TOLERANCE_16BIT, max(level // 4, 2 * 257))


def _is_jump(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Whether two stream colours are far apart: a cut, not a drift of the picture."""
    if abs(after["brightness"] - before["brightness"]) >= JUMP_BRIGHTNESS:
        return True
    for key, threshold in (("xy_color", JUMP_CIE), ("rgb_color", JUMP_BRIGHTNESS)):
        if key in before and key in after:
            return any(abs(a - b) >= threshold for a, b in zip(after[key], before[key]))
    return False


def _transition(mapping: LightMapping, data: dict[str, Any], now: float) -> float:
    """How long a light should take to fade to a stream colour, in seconds.

    The time since its last command, so that colours ramp instead of
    stepping. But after a still scene that time says nothing about how fast
    the picture changes now, and a cut would crawl: a colour far from the
    last one fades only for as long as it has been waiting to be sent. While
    the picture moves the two are about the same.
    """
    if mapping.last_sent <= 0:
        return 0  # first command: snap immediately
    interval = now - mapping.last_sent
    if mapping.shown is not None and _is_jump(mapping.shown, data):
        interval = min(interval, now - mapping.waiting_since)
    # Clamp to [0.1, 2.0]s — avoid 0 (snappy) or huge
    return min(max(round(interval, 1), 0.1), 2.0)


def _log_teardown_failure(task: asyncio.Task[None]) -> None:
    """Say so when a teardown failed: its caller may be gone (cancelled) by then."""
    if not task.cancelled() and (err := task.exception()) is not None:
        _LOGGER.error("Ending the entertainment session failed", exc_info=err)


class EntertainmentEngine:
    """Process HueStream frames and update HA lights.

    Frames arrive on the event loop at ~25fps.  The engine applies
    tolerance-based dedup and writes the freshest colour into a per-light slot.
    A background drain loop sends one Zigbee command at a time (round-robin,
    adaptive rate) so the radio is never overloaded.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        light_mappings: list[LightMapping],
        notify: Callable[[], None] | None = None,
        history: EventHistory | None = None,
    ) -> None:
        self._hass = hass
        self._history = history or EventHistory()
        # v1 frames and classic-mode PUTs address lights by their v1 light id
        # (``LightMapping.channel_id``, 1-based in production). v2 frames carry
        # the index into the entertainment configuration's channel list,
        # which follows the order of the selected lights — hence two lookups.
        self._mappings = {m.channel_id: m for m in light_mappings}
        self._channel_order = list(light_mappings)
        # Fired on every state transition (session start/stop, drain
        # start/stop, pause/resume/release) — the single source of truth
        # the binary_sensor/status sensor listen to. Never delayed behind
        # anything that can hang (e.g. the light restore) — see
        # async_restore_lights.
        self._notify = notify or (lambda: None)
        self._total_frames_received = 0
        self._total_commands_sent = 0
        self._window_received = 0
        self._window_commands = 0
        self._fps_time = time.monotonic()
        self._first_frame_logged = False
        self.last_frame_time: float = 0.0
        self._active: bool = False
        self._saved_states: list[State] | None = None
        # Target of a restore still on its way over the radio. A session that
        # starts meanwhile (an app's stop-then-start) adopts it instead of
        # snapshotting half-restored stream colours.
        self._restoring: list[State] | None = None
        # The restore step of the latest teardown: what marks it as the
        # latest, and the task doing it — see _async_teardown.
        self._restore_token: object | None = None
        self._restore_task: asyncio.Task[None] | None = None
        # Teardowns still running (async_shutdown waits for them all), and
        # the latest of them — see async_restore_lights.
        self._teardowns: set[asyncio.Task[None]] = set()
        self._teardown_task: asyncio.Task[None] | None = None
        # Set by async_shutdown(): from then on no input is taken (frames,
        # classic commands, a session start). Home Assistant shuts this
        # engine down before it stops the servers, so the TV may go on
        # streaming for a moment, and must not undo the restore.
        self._closed: bool = False
        self._drain_task: asyncio.Task | None = None
        # True for as long as the drain loop is doing work — set synchronously
        # when the task is created, cleared in the loop's own `finally` (which
        # runs on every exit path, not just the clean one). Task.done() is
        # NOT used for this: it only flips after the coroutine has fully
        # unwound, which is too late — a command arriving in that window
        # would find done()==False and be silently dropped with no new task
        # started. See _ensure_drain_task / _drain_loop.
        self._drain_running: bool = False
        # What marks a drain loop as the engine's current one. Each loop is
        # started with a token of its own and checks at every turn that it
        # still holds the current one; the end of a session clears it. A loop
        # whose cancellation was swallowed on the way (by a light service
        # handler) finds out that way and stops — see
        # _drain_until_idle_or_cancelled.
        self._drain_token: object | None = None
        self._wake = asyncio.Event()  # set whenever a slot becomes dirty

        # --- pause() / release() state — see README "Pause, resume, release"
        # for the full caller-facing contract these fields implement.
        self._paused_until: float | None = None  # monotonic deadline; None = not paused
        self._pause_cancel: Callable[[], None] | None = None
        self._releasing: bool = False
        # True once the release grace period has elapsed without the TV
        # voluntarily disconnecting — from this point handle_frame stops
        # feeding last_frame_time, so the *existing* FRAME_TIMEOUT watchdog
        # detects "silence" and tears the session down through the normal
        # path. No separate forced-teardown mechanism needed.
        self._release_forcing: bool = False
        self._release_cancel: Callable[[], None] | None = None

    def _log_fps(self, now: float) -> None:
        """Log FPS stats if the 5-second window has elapsed, then reset counters."""
        if now - self._fps_time < 5.0:
            return
        elapsed = now - self._fps_time
        rx_fps = self._window_received / elapsed
        cmd_fps = self._window_commands / elapsed
        dirty = sum(1 for m in self._mappings.values() if m.dirty)
        _LOGGER.debug(
            "Entertainment: %.1f fps in, %.1f cmd/s, dirty=%d",
            rx_fps,
            cmd_fps,
            dirty,
        )
        self._window_received = 0
        self._window_commands = 0
        self._fps_time = now

    def handle_frame(self, data: bytes) -> None:
        """Parse a HueStream frame and update per-light colour slots.

        Every valid frame overwrites the per-light slots with the freshest
        colour.  There is no throttle here — the adaptive drain loop controls
        how fast commands actually reach the Zigbee radio.
        """
        if self._closed:
            return
        parsed = parse_huestream_frame(data)
        if parsed is None:
            return

        api_version, color_space, channels = parsed

        if self._active and not self._first_frame_logged:
            # Only a session's own frames: a late or stray one in between
            # would claim the line (it is reset when a session starts)
            self._first_frame_logged = True
            cs = "XY" if color_space == COLOR_SPACE_XY else "RGB"
            ch = ", ".join(f"ch{c.channel_id}=({c.r},{c.g},{c.b})" for c in channels)
            _LOGGER.info(
                "First HueStream frame: v%d %s [%s] (%d bytes)",
                api_version,
                cs,
                ch,
                len(data),
            )

        if api_version == 0x02:
            channels = self._v2_channels_to_light_ids(channels)

        self.handle_channels(channels, color_space)

    def handle_channels(self, channels: list[ChannelColor], color_space: int) -> None:
        """Take one frame of colours from any input and update the light slots.

        ``channels`` are keyed by the mapping's ``channel_id`` (the 1-based
        light id), whatever the input's own addressing is.
        """
        if self._closed:
            return
        now = time.monotonic()
        if not self._release_forcing:
            # Update last_frame_time on every valid frame so the watchdog can
            # detect silence. Once forcing a release, this deliberately stops:
            # pretending the frames went silent is what makes the *existing*
            # watchdog tear the session down for us — see async_release().
            if self._active and (gap := now - self.last_frame_time) >= FRAME_GAP:
                self._history.add(f"no colours for {gap:.1f} s")
            self.last_frame_time = now

        self._total_frames_received += 1
        self._window_received += 1

        self._log_fps(now)

        if self._suppressed:
            # Paused or releasing: the frame still counts toward the session
            # totals above (an honest count of what the input sent), but its
            # effect on the lights is dropped.
            return

        # Write freshest colour into per-light slots (drain loop sends them)
        for channel in channels:
            self._schedule_update(channel, color_space)

    def _v2_channels_to_light_ids(self, channels: list[ChannelColor]) -> list[ChannelColor]:
        """Re-key v2 channels (0-based positions) by the mapped light id.

        Channels beyond the selected lights are dropped.
        """
        order = self._channel_order
        return [
            ChannelColor(order[c.channel_id].channel_id, c.r, c.g, c.b)
            for c in channels
            if c.channel_id < len(order)
        ]

    @property
    def release_forcing(self) -> bool:
        """True once a release's grace period expired without the TV complying."""
        return self._release_forcing

    @property
    def stats(self) -> dict[str, Any]:
        """Counters for diagnostics."""
        return {
            "active": self._active,
            "status": self.status,
            "status_attributes": self.status_attributes,
            "lights": [m.entity_id for m in self._mappings.values()],
            "session_frames_received": self._total_frames_received,
            "session_commands_sent": self._total_commands_sent,
            "seconds_since_last_frame": (
                round(time.monotonic() - self.last_frame_time, 1) if self.last_frame_time else None
            ),
            "switched_off_lights": [m.entity_id for m in self._mappings.values() if m.switched_off],
            "unavailable_lights": [
                m.entity_id for m in self._mappings.values() if m.unavailable_logged
            ],
        }

    @property
    def is_active(self) -> bool:
        """True while a DTLS entertainment stream is in progress."""
        return self._active

    @property
    def _is_paused(self) -> bool:
        """Wall-clock derived, not a raw flag flipped by a timer callback.

        A pause can never outlive its own deadline even if the scheduled
        expiry callback is somehow lost — the exact "stuck forever, no
        signal" shape this integration's other bugs had. The callback exists
        only to fire `_notify()` promptly; correctness doesn't depend on it.
        """
        return self._paused_until is not None and time.monotonic() < self._paused_until

    @property
    def _suppressed(self) -> bool:
        """True while paused or releasing — frame/command effects are dropped."""
        return self._is_paused or self._releasing

    @property
    def is_driving_lights(self) -> bool:
        """True while the bridge is actually writing to these lights right now.

        Broader than `is_active`: also true during classic-mode (plain REST,
        no DTLS stream) sessions. False while paused or releasing, even if
        the underlying session/traffic technically continues — the whole
        point of pausing or releasing is "don't count on the bridge right
        now," so callers deciding whether to treat these lights as claimed
        should see False. See `status` for *why* it's false.
        """
        return not self._suppressed and (self._active or self._drain_running)

    @property
    def status(self) -> str:
        """One of: idle, streaming, classic, paused, releasing.

        Single source of truth for the status sensor, derived from the more
        primitive fields below rather than tracked as its own variable — so
        it can never drift out of sync with what those fields actually say.
        Precedence: paused/releasing (a suppression request) always displays
        over whatever activity happens to be live underneath it; the
        underlying activity is still visible via `status_attributes`.
        """
        if self._releasing:
            return "releasing"
        if self._is_paused:
            return "paused"
        if self._active:
            return "streaming"
        if self._drain_running:
            return "classic"
        return "idle"

    @property
    def status_attributes(self) -> dict[str, Any]:
        """Diagnostic detail behind `status` — how long, and underneath what."""
        attrs: dict[str, Any] = {}
        if self._is_paused and self._paused_until is not None:
            attrs["paused_remaining_seconds"] = round(self._paused_until - time.monotonic(), 1)
        if self._releasing:
            attrs["release_forcing"] = self._release_forcing
        if self._releasing or self._is_paused:
            attrs["underlying_activity"] = (
                "streaming" if self._active else ("classic" if self._drain_running else "idle")
            )
        return attrs

    def reset_stats(self) -> None:
        """Log session totals and reset counters (call when streaming stops)."""
        if self._total_frames_received > 0:
            _LOGGER.info(
                "Entertainment session: %d frames received, %d commands sent to lights",
                self._total_frames_received,
                self._total_commands_sent,
            )
        self._reset_counters()
        self._reset_mappings()

    def _reset_counters(self) -> None:
        """Zero the session totals and the 5-second rate window."""
        self._total_frames_received = 0
        self._total_commands_sent = 0
        self._window_received = 0
        self._window_commands = 0
        self._fps_time = time.monotonic()
        self._first_frame_logged = False

    def _reset_mappings(self) -> None:
        """Forget per-light send state so the next session starts from scratch.

        Without this, the first frames of a new session are suppressed by the
        tolerance check whenever they resemble the last frames of the previous
        one (e.g. the TV's home screen), and the lights stay in their restored
        state until the picture changes enough.
        """
        for m in self._mappings.values():
            m.dirty = False
            m.pending_data = None
            m.forget_colour()
            m.failures = 0
            m.retry_at = m.not_before = 0.0

    def _ensure_drain_task(self) -> None:
        if not self._drain_running:
            # The token first: the task may start running as it is created.
            token = self._drain_token = object()
            self._drain_task = self._hass.async_create_task(self._drain_loop(token))
            self._drain_running = True
            self._notify()

    def forget_colours(self) -> None:
        """Somebody else sends the colours from here on: the next are sent, whatever they are."""
        for mapping in self._mappings.values():
            mapping.forget_colour()

    async def async_snapshot_lights(self) -> None:
        """Snapshot current light states so they can be restored after entertainment."""
        if self._closed:
            _LOGGER.debug("Session start ignored: the engine has been shut down")
            return
        if self._releasing:
            # A new session starting while we were waiting for the old one to
            # end (or force it) IS that resolution — the TV showing up again
            # is exactly what release() was waiting for. Resolve it and fall
            # through to a normal, fresh snapshot rather than treating this
            # as "already active" below (there is nothing stale left to keep:
            # release() already discarded the old restore target).
            self._cancel_release()
        elif self._active:
            # A second stream.active=true mid-session (TV re-toggle) must not
            # overwrite the pre-entertainment snapshot with streaming colours.
            _LOGGER.debug("Entertainment already active; keeping existing snapshot")
            return
        if self._restoring is not None:
            # The previous session's restore hasn't landed yet: the lights
            # still show stream colours, so its target is the real "before".
            before = {state.entity_id: state for state in self._restoring}
            _LOGGER.debug("Restore in flight; reusing its target as the snapshot")
        else:
            before = {}
        states = []
        for mapping in self._mappings.values():
            # A light on its way back must be restored even if this session
            # never sends it anything.
            mapping.touched = mapping.entity_id in before
            mapping.switched_off = mapping.sending = mapping.seen_on = False
            state = before.get(mapping.entity_id) or self._hass.states.get(mapping.entity_id)
            if state is not None:
                states.append(state)
        self._saved_states = states
        self._reset_mappings()
        # The session's totals start here: the drain loop also counts classic
        # commands, and those sent before the session are not part of it.
        self._reset_counters()
        self._active = True
        self.last_frame_time = time.monotonic()
        self._notify()
        self._ensure_drain_task()
        self._history.add("session started")
        _LOGGER.info("Snapshotted %d light states for restore", len(states))

    async def async_restore_lights(self, reason: str = "stopped") -> None:
        """Restore lights to their pre-entertainment state (idempotent).

        Flips `_active` and notifies listeners *before* attempting the
        restore itself — a light that never answers the restore call must
        not leave the sensor reporting stale "active" state. The restore is
        bounded by RESTORE_TIMEOUT for the same reason.

        Also the one place every teardown path converges: the TV's own clean
        disconnect, the frame watchdog (silence — genuine, or manufactured by
        an in-progress release), and unload/shutdown all end up here. Any
        pending release is resolved here too, whichever end-trigger fired.
        """
        if not self._active:
            # Nothing to end. If another path is still restoring the lights,
            # that is its business: a TV's stop request or a closed stream
            # must not be kept waiting for it. Unload and shutdown, which do
            # need the lights back, use async_shutdown().
            return
        self._active = False
        self._history.add(
            f"session ended ({reason}): {self._total_frames_received} frames, "
            f"{self._total_commands_sent} commands"
        )
        self._cancel_release()
        # Everything that belongs to the session that is ending is taken off
        # the engine here, before the first wait. A new session may start
        # while the old drain loop is still winding down: it must find no
        # drain loop (and start its own), no leftover snapshot, and the
        # restore target already in `_restoring`, so that its own "before" is
        # the real one and not the stream's colours.
        # A light switched off by somebody else that a command under way may
        # switch on again is still owed our "off".
        relit = [
            m.entity_id
            for m in self._mappings.values()
            if m.switched_off and (m.sending or m.dirty)
        ]
        drain = self._detach_drain_loop()
        # Only what this session changed and nobody has taken over since
        others = {m.entity_id for m in self._mappings.values() if m.switched_off or not m.touched}
        saved = [state for state in self._saved_states or () if state.entity_id not in others]
        for mapping in self._mappings.values():
            mapping.switched_off = False
        self._saved_states = None
        token = None
        if saved:
            # One restore at a time, the latest teardown's: an earlier one
            # still on its way (the session it followed was short) gives way.
            self._restoring = saved
            token = self._restore_token = object()
        self.reset_stats()
        self._notify()
        # The rest runs as its own task, started here and now, and shielded:
        # whoever is waiting for it may be cancelled — a watchdog stopped by
        # an unload, an input being shut down — without the teardown stopping
        # half-way and the lights staying as the stream left them. Once begun
        # it always runs to its (bounded) end.
        self._teardown_task = asyncio.Task(
            self._async_teardown(drain, relit, saved, token),
            loop=asyncio.get_running_loop(),
            eager_start=True,
        )
        self._teardowns.add(self._teardown_task)
        self._teardown_task.add_done_callback(self._teardowns.discard)
        self._teardown_task.add_done_callback(_log_teardown_failure)
        await asyncio.shield(self._teardown_task)

    def _detach_drain_loop(self) -> asyncio.Task[None] | None:
        """Take the drain loop off the engine and tell it to stop.

        Returns the task if it is still running, for the caller to wait for
        (within bounds: _async_drain_stopped).
        """
        drain = self._drain_task
        if drain is not None and not drain.done():
            drain.cancel()
        else:
            drain = None
        self._drain_task = None
        self._drain_token = None  # tells that loop to stop, should the cancel get lost
        self._drain_running = False
        # Its commands end without a word (see _send_command)
        latest = time.monotonic() + DRAIN_STOP_TIMEOUT + STATE_REPORT_DELAY
        for mapping in self._mappings.values():
            mapping.sending = False
            mapping.off_is_ours_until = min(mapping.off_is_ours_until, latest)
        return drain

    async def async_shutdown(self) -> None:
        """End everything for good: unload and Home Assistant stopping.

        Unlike a session's end, this returns only once the lights are back:
        it waits for every teardown still running, not just one it started
        itself. It also drops a pending pause or release, whose timers would
        otherwise outlive the engine. A teardown that failed has said so in
        the log; it does not make this raise.

        It is final: once called, frames, classic commands and session
        starts are ignored, so that an input still running cannot drive the
        lights again. Calling it a second time is harmless and waits for
        whatever the first call left running.
        """
        self._closed = True
        self._cancel_pause()
        self._cancel_release()
        drain = None
        if not self._active:
            # No session does not mean no drain loop: in classic mode (the TV
            # driving the lights over REST) one runs without a session, and
            # the end of a session is the only other place that stops it.
            # What is still queued is dropped with it: nothing is sent once
            # this returns, bar a command already in flight whose handler
            # ignores cancellation.
            was_running = self._drain_running
            drain = self._detach_drain_loop()
            self._reset_mappings()
            if was_running:
                self._notify()
        try:
            await self.async_restore_lights("unloaded, or Home Assistant stopping")
        except Exception:  # noqa: BLE001 — logged by the teardown itself
            _LOGGER.debug("Teardown failed during shutdown", exc_info=True)
        while pending := {task for task in self._teardowns if not task.done()}:
            await asyncio.wait(pending)
        if drain is not None:
            await self._async_drain_stopped(drain)

    async def _async_teardown(
        self,
        drain: asyncio.Task[None] | None,
        relit: list[str],
        saved: list[State] | None,
        token: object,
    ) -> None:
        """End of a session: wait for its drain loop to stop, then put the lights back."""
        if drain is not None:
            try:
                await self._async_drain_stopped(drain)
            except asyncio.CancelledError:
                # This task's own cancellation (the drain loop's is dealt
                # with in there): the restore is not going to happen.
                if self._restore_token is token:
                    self._call_off_restore()
                raise
        if relit and not self._active:
            await self._async_switch_off(relit)
        if not saved or self._restore_token is not token:
            # Nothing to put back; or a later teardown has taken this restore
            # over; or release() called it off.
            return
        previous = self._restore_task
        if previous is not None and not previous.done():
            previous.cancel()
        # Its own task, so that release() can call off just this step.
        restore = self._restore_task = asyncio.get_running_loop().create_task(
            self._async_restore(saved)
        )
        try:
            await restore
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            _LOGGER.debug("Light restore called off (lights released, or a newer restore)")
        finally:
            if self._restore_task is restore:
                self._restore_task = None
            if self._restore_token is token:
                # Still the current restore: it has landed (or given up)
                self._restore_token = None
                self._restoring = None

    async def _async_switch_off(self, entity_ids: list[str]) -> None:
        """Switch lights off, best effort and within COMMAND_TIMEOUT."""
        self._expect_off(COMMAND_TIMEOUT)
        try:
            await asyncio.wait_for(
                self._hass.services.async_call(
                    "light", "turn_off", {"entity_id": entity_ids}, blocking=True
                ),
                timeout=COMMAND_TIMEOUT,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not switch off %s", entity_ids, exc_info=True)

    async def _async_restore(self, saved: list[State]) -> None:
        """Put the lights back, best effort and within RESTORE_TIMEOUT."""
        self._expect_off(RESTORE_TIMEOUT)
        try:
            await asyncio.wait_for(
                async_reproduce_state(
                    self._hass,
                    saved,
                    reproduce_options={"transition": RESTORE_TRANSITION},
                ),
                timeout=RESTORE_TIMEOUT,
            )
        except TimeoutError:
            self._history.add("restoring the lights timed out")
            _LOGGER.warning(
                "Restoring %d lights timed out after %.1fs", len(saved), RESTORE_TIMEOUT
            )
            return
        except Exception as err:  # noqa: BLE001 — best effort (e.g. ZHA already down at shutdown)
            _LOGGER.warning("Could not restore %d lights: %s", len(saved), err)
            return
        finally:
            self._expect_off(RESTORE_TRANSITION)
        _LOGGER.info("Restored %d lights to pre-entertainment state", len(saved))

    def _expect_off(self, seconds: float) -> None:
        """A light that goes off within this time (and its report's delay) does so for us."""
        until = time.monotonic() + seconds + STATE_REPORT_DELAY
        for mapping in self._mappings.values():
            mapping.off_is_ours_until = max(mapping.off_is_ours_until, until)

    def _call_off_restore(self) -> None:
        """Forget the restore target and stop a restore on its way."""
        self._restore_token = None
        self._restoring = None
        if self._restore_task is not None and not self._restore_task.done():
            self._restore_task.cancel()

    async def _async_drain_stopped(self, drain: asyncio.Task[None]) -> None:
        """Wait, within bounds, for a cancelled drain loop to have stopped."""
        if not asyncio.isfuture(drain):
            # Not a real task (the hermetic tests' stand-in): await it as is.
            try:
                await drain
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            return
        # asyncio.wait, not a bare await under a timeout: cancelling a task
        # that awaits another only cancels that other one again, so a loop
        # that swallows its cancellation would hold the waiter for good —
        # and with it every later teardown, unload and shutdown included.
        done, _ = await asyncio.wait({drain}, timeout=DRAIN_STOP_TIMEOUT)
        if not done:
            # It no longer holds the drain token, so it sends nothing more:
            # what it is stuck in is the one command it had in flight.
            _LOGGER.error(
                "The light command loop did not stop within %.0f s; "
                "restoring the lights without waiting for it",
                DRAIN_STOP_TIMEOUT,
            )
        elif not drain.cancelled() and (err := drain.exception()) is not None:
            _LOGGER.error("The light command loop ended with an error", exc_info=err)

    async def async_pause(self, seconds: float) -> None:
        """Suppress frame/command effects for `seconds`, then resume automatically.

        A courtesy gap for radio contention — unlike release(), no intent
        about these lights has changed, so nothing about the session (if any)
        is touched: last_frame_time keeps advancing normally, and no restore
        target is discarded. Never blocks a session from starting — a DTLS
        handshake or classic command still completes normally while paused;
        only the resulting light effect is dropped (see `handle_frame` /
        `handle_light_command`).

        Contract: a `release()` already in progress wins — pausing on top of
        it would let its later auto-expiry silently cancel the release, so
        this is a no-op while releasing. Calling pause() again while already
        paused resets the timer to a fresh `seconds` from now (last call
        wins), regardless of how much time was left on the previous one.

        Flushes any command already queued (dirty/pending on a mapping) but
        not yet sent. The gate in handle_frame/handle_light_command only
        blocks *new* commands from being queued while suppressed — it never
        touched what was already sitting in the pipe. Against a live ~25fps
        stream something is queued almost continuously, so without this a
        pause/release would routinely be undone within a couple hundred
        milliseconds by a command that was queued a moment before suppression
        began: found live 2026-08-28, a released light relit ~770ms after
        being swept off while the TV kept streaming. One narrower gap
        remains and is NOT fixed by this: a command already past this point
        and being sent by the drain loop (mid-await on the Zigbee service
        call) cannot be recalled — a byte already on the wire stays sent.
        _reset_mappings() also clears tolerance tracking, which is correct
        here too: the first command after suppression ends should snap to
        the live colour immediately, not fade from a timestamp that's now
        seconds stale.
        """
        if self._releasing:
            _LOGGER.debug("pause() ignored: a release is already in progress")
            return
        self._cancel_pause()
        self._reset_mappings()
        resolved = seconds if seconds > 0 else DEFAULT_YIELD_SECONDS
        self._history.add(f"paused for {resolved:g} s")
        self._paused_until = time.monotonic() + resolved
        self._notify()
        self._pause_cancel = async_call_later(self._hass, resolved, self._on_pause_expired)

    async def async_resume(self) -> None:
        """Cancel an in-progress pause early. No-op if not paused, or if releasing.

        Releasing has no caller-triggered counterpart — see async_release().
        """
        if self._releasing or self._paused_until is None:
            return
        self._cancel_pause()
        self._notify()

    async def async_release(
        self, seconds: float, settle_seconds: float = DEFAULT_SETTLE_SECONDS
    ) -> None:
        """Stop driving these lights until a new session genuinely begins.

        Unlike pause, this discards the pending restore target immediately:
        whatever the caller's sweep left the lights doing is now correct,
        and there is nothing to restore back to. Frame/command effects are
        dropped immediately too.

        `seconds` is a polite grace period, paired with the API-visible
        `stream.active` flag the caller flips separately (see the `release`
        service in __init__.py) — a compliant TV notices and disconnects on
        its own within it, producing a clean, ordinary teardown through
        async_restore_lights. If it doesn't, this sets ``release_forcing``
        (and stops feeding last_frame_time) once the grace period elapses,
        and the *existing* frame watchdog forces the same teardown on its
        next check — no separate forced-disconnect mechanism needed. Either
        way, this integration never leaves you waiting on the TV forever:
        worst case is `seconds` + the watchdog's check interval.

        Without a DTLS session (classic mode, or nothing at all) there is no
        watchdog to lean on, so the grace timer resolves the release itself
        when it expires: classic commands are dropped for `seconds`, then
        the next one drives the lights again.

        Contract: supersedes an in-progress pause (an intent change always
        wins over a courtesy gap). Calling release() again while already
        releasing restarts the grace period — safe for a caller unsure
        whether an earlier call landed.

        Flushes any command already queued but not yet sent — see
        async_pause's docstring for why this is needed (a live stream keeps
        something queued almost continuously) and the one narrower gap it
        doesn't close (a command already mid-send when release() is called).
        For release specifically this is what makes the whole point of the
        service actually hold: without it, whatever the caller's sweep just
        set could be undone within a fraction of a second by a stale queued
        command, even though the intent (see above) already discarded the
        restore target and is not coming back.

        `settle_seconds` (default 0, off) is a second and unrelated wait: not
        a background timer like `seconds`, but a real `asyncio.sleep` this
        call blocks on before returning to the caller. It exists for the one
        gap the queued-command flush above cannot close — a command already
        mid-send (past the flush point, mid-await in the drain loop) when
        release() was called. That byte is already on the wire and cannot be
        recalled; `settle_seconds` simply gives it wall-clock time to land on
        the mesh before the caller's own sweep (e.g. light.turn_off) starts
        contending for the same radio. Runs after all of the above — flush,
        releasing flag, grace timer — are already in effect, so a concurrent
        caller reading engine state during the wait sees "releasing", not
        "active".
        """
        self._cancel_pause()
        self._reset_mappings()
        resolved = seconds if seconds > 0 else DEFAULT_YIELD_SECONDS
        self._history.add("released")
        self._saved_states = None  # nothing to restore — the caller's new state IS correct
        # ...and that holds for a restore the previous session's end has
        # already begun: left alone it would land after the caller's sweep
        # and relight the room, and the next session would take its target
        # for the lights' real "before".
        self._call_off_restore()
        self._releasing = True
        self._release_forcing = False
        self._notify()
        if self._release_cancel is not None:
            self._release_cancel()
        self._release_cancel = async_call_later(
            self._hass, resolved, self._on_release_grace_expired
        )
        if settle_seconds > 0:
            await asyncio.sleep(settle_seconds)

    def _cancel_pause(self) -> None:
        self._paused_until = None
        if self._pause_cancel is not None:
            self._pause_cancel()
            self._pause_cancel = None

    def _cancel_release(self) -> None:
        was_releasing = self._releasing
        self._releasing = False
        self._release_forcing = False
        if self._release_cancel is not None:
            self._release_cancel()
            self._release_cancel = None
        if was_releasing:
            self._notify()

    @callback
    def _on_pause_expired(self, _now: datetime) -> None:
        self._paused_until = None
        self._pause_cancel = None
        self._notify()

    @callback
    def _on_release_grace_expired(self, _now: datetime) -> None:
        self._release_cancel = None
        if not self._releasing:
            return  # already resolved (TV reconnected, or restore already ran)
        if not self._active:
            # Classic mode or idle: there is no DTLS session for the watchdog
            # to tear down, so nothing else would ever resolve this release.
            # The grace period is the whole guarantee here — commands were
            # dropped for its duration; the next one drives the lights again.
            self._cancel_release()
            return
        self._release_forcing = True
        self._notify()

    async def _drain_loop(self, token: object) -> None:
        """Adaptive round-robin: send the freshest colour per light, one at a time.

        Sends one blocking service call, waits for ZHA to complete (within
        limits), then moves to the next dirty light.  This naturally adapts to the Zigbee radio's
        throughput — no timer to tune.  Lights always get the most recent colour.
        For lights whose service call returns before the light has the command
        there is only the floor of MIN_COMMAND_INTERVAL.
        """
        mappings = list(self._mappings.values())
        idle_since: float | None = None
        try:
            await self._drain_until_idle_or_cancelled(mappings, idle_since, token)
        finally:
            # Runs on every exit — the clean idle-timeout return, a
            # cancellation, or any other exception escaping the loop below.
            # Without this, an exception other than CancelledError would
            # leave _drain_running stuck True forever: no task, nothing to
            # cancel it, and _ensure_drain_task's guard would then refuse to
            # ever start a fresh one for a later classic command.
            # Only while this is still the engine's drain loop, though: a
            # loop detached by a session teardown may unwind after the next
            # session has started its own.
            if self._drain_task is None or self._drain_task is asyncio.current_task():
                self._drain_running = False
            self._notify()

    async def _drain_until_idle_or_cancelled(
        self, mappings: list[LightMapping], idle_since: float | None, token: object
    ) -> None:
        """Run the loop until idle (classic mode), cancelled or superseded.

        One command at a time, but a light that takes longer than
        COMMAND_TIMEOUT to answer does not hold up the others: its call goes
        on by itself, and the light gets nothing more until it is over.

        Cancellation is how a session's end stops this loop, and it passes it
        on to the calls under way. Before the loop touches anything shared
        (the wake event, a light's slot) and after every wait, it also checks
        that it still holds the engine's drain token, and returns if not: the
        slots and the wake event are by then the next loop's.

        What this cannot bound: a service call that swallows the cancellation
        and then never returns. The loop stays parked waiting for that call
        (the teardown stops waiting for it after DRAIN_STOP_TIMEOUT and says
        so); it sends nothing more, and ends if the call ever returns.
        """
        in_flight: dict[int, asyncio.Task[None]] = {}
        try:
            while True:
                if self._drain_token is not token:
                    return
                self._wake.clear()
                sent_any = False
                next_due: float | None = None  # earliest end of a light's delay
                for mapping in mappings:
                    if not mapping.dirty:
                        continue
                    if mapping.channel_id in in_flight:
                        if not in_flight[mapping.channel_id].done():
                            continue  # keeps its slot; the end of the call wakes the loop
                        del in_flight[mapping.channel_id]
                    due = mapping.not_before
                    if not mapping.explicit_transition:
                        due = max(due, mapping.retry_at)
                    if time.monotonic() < due:
                        # Keeps its slot, where newer colours replace this one
                        next_due = due if next_due is None else min(next_due, due)
                        continue
                    # Grab and clear the slot atomically (single-threaded event loop)
                    data = mapping.pending_data
                    explicit = mapping.explicit_transition
                    mapping.dirty = False
                    mapping.pending_data = None
                    mapping.explicit_transition = False
                    if data is None:
                        continue
                    if not explicit and not self._active:
                        # A stream colour with no session to belong to: a
                        # frame that was still on its way when the session
                        # ended (frames reach the engine a loop turn after
                        # they are received), or one sent without a session.
                        # Only classic commands are sent outside a session;
                        # this one is dropped, not kept for later.
                        continue
                    if not self._light_available(mapping):
                        mapping.forget_colour()
                        continue
                    sent_any = mapping.touched = mapping.sending = True
                    self._total_commands_sent += 1
                    self._window_commands += 1
                    now = time.monotonic()
                    service = data.pop("_service", "turn_on")
                    if not explicit:
                        data["transition"] = _transition(mapping, data, now)
                        mapping.shown = data
                    else:
                        mapping.shown = None
                    mapping.last_sent = now
                    mapping.not_before = now + MIN_COMMAND_INTERVAL
                    call = in_flight[mapping.channel_id] = asyncio.create_task(
                        self._send_command(mapping, service, data, explicit, token)
                    )
                    await asyncio.wait({call}, timeout=COMMAND_TIMEOUT)
                    if self._drain_token is not token:
                        _LOGGER.debug("Superseded light command loop stopping")
                        return
                    if not call.done() and not mapping.slow_logged:
                        mapping.slow_logged = True
                        self._history.add(f"{mapping.entity_id} does not answer")
                        _LOGGER.warning(
                            "%s has not answered a command for %g s; "
                            "going on with the other lights until it does",
                            mapping.entity_id,
                            COMMAND_TIMEOUT,
                        )
                if sent_any:
                    idle_since = None
                    continue
                now = time.monotonic()
                if next_due is not None or any(not call.done() for call in in_flight.values()):
                    idle_since = None  # a colour is waiting, or a light has yet to answer
                elif not self._active:
                    # Classic mode (no stream): exit once nothing has been
                    # queued for a while; the next command restarts the loop.
                    if idle_since is None:
                        idle_since = now
                    elif now - idle_since > CLASSIC_DRAIN_IDLE:
                        return
                # Nothing to send now — sleep until new data is slotted (or a
                # light's delay is over, or the idle check is due)
                pause = CLASSIC_DRAIN_IDLE
                if next_due is not None:
                    pause = min(pause, max(next_due - now, 0))
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=pause)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            return
        finally:
            # No command outlives its loop: it could land after the restore.
            unfinished = {call for call in in_flight.values() if not call.done()}
            for call in unfinished:
                call.cancel()
            if unfinished:
                await asyncio.wait(unfinished)

    async def _send_command(
        self,
        mapping: LightMapping,
        service: str,
        data: dict[str, Any],
        explicit: bool,
        token: object,
    ) -> None:
        """Send one command, wait for the light to have taken it, note how it went."""
        sent = False
        turns_off = service == "turn_off" or data.get("brightness", 255) < BLACK_BELOW
        fade = float(data.get("transition") or 0)
        if turns_off:
            # For as long as it may take; from its end on, set again below
            mapping.off_is_ours_until = math.inf
        if mapping.switched_off:
            mapping.on_is_ours_until = math.inf
        try:
            await self._hass.services.async_call("light", service, data, blocking=True)
            sent = True
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Failed to update %s", mapping.entity_id, exc_info=True)
        finally:
            if self._drain_token is token:  # else the light is the next loop's
                now = time.monotonic()
                mapping.sending = False
                if turns_off:
                    mapping.off_is_ours_until = now + fade + STATE_REPORT_DELAY
                else:
                    mapping.lands_until = now + STATE_REPORT_DELAY
                if mapping.switched_off:
                    mapping.on_is_ours_until = now + STATE_REPORT_DELAY
                    if not turns_off:
                        # It was on its way when the light was switched off,
                        # and has just switched it on again
                        self._queue_off(mapping)
                if sent:
                    if mapping.failures or mapping.slow_logged:
                        self._history.add(f"{mapping.entity_id} takes commands again")
                    mapping.failures = 0
                    mapping.slow_logged = False
                elif not explicit:
                    # Again with the next frame, but not at 25 fps
                    mapping.forget_colour()
                    delay = min(RETRY_MIN * 2 ** min(mapping.failures, 10), RETRY_MAX)
                    if not mapping.failures:
                        self._history.add(f"{mapping.entity_id} failed to take a command")
                    mapping.failures += 1
                    mapping.retry_at = time.monotonic() + delay
                self._wake.set()

    def _queue_off(self, mapping: LightMapping) -> None:
        mapping.pending_data = {"entity_id": mapping.entity_id, "_service": "turn_off"}
        mapping.explicit_transition = mapping.dirty = True
        self._wake.set()

    def _light_available(self, mapping: LightMapping) -> bool:
        """Skip lights HA reports as unavailable (a blocking call would stall the loop)."""
        state = self._hass.states.get(mapping.entity_id)
        if state is not None and state.state == STATE_UNAVAILABLE:
            if not mapping.unavailable_logged:
                _LOGGER.warning("%s is unavailable; skipping until it returns", mapping.entity_id)
                self._history.add(f"{mapping.entity_id} is unavailable")
                mapping.unavailable_logged = True
            return False
        if mapping.unavailable_logged:
            _LOGGER.info("%s is available again", mapping.entity_id)
            self._history.add(f"{mapping.entity_id} is available again")
            mapping.unavailable_logged = False
        return True

    @callback
    def handle_light_state(self, entity_id: str, old: str | None, new: str | None) -> None:
        """A light's state changed: notice when somebody else switches it off or on.

        During a session, a light switched off by hand, by a remote or by an
        automation is left alone until it is switched on again.

        Who did it can't be read from the event: Home Assistant attributes
        what a light reports within 5 s of a command to that command, and a
        session sends them all the time. So it goes by what was sent: an
        "off" is somebody else's unless one of ours is under way or recent.

        A colour sent just before may still switch the light on again, so it
        gets an "off" of our own after it. An "on" meanwhile may be that
        colour's; a light still on afterwards was switched on by somebody.

        From "on" only: a light that was unavailable has lost its power, and
        nobody switched it off here.
        """
        if not self._active or self._releasing:
            return
        now = time.monotonic()
        for mapping in self._mappings.values():
            if mapping.entity_id != entity_id:
                continue
            if old == STATE_UNAVAILABLE:
                mapping.forget_colour()  # back from a power cut in whatever colour
            if new != STATE_ON and mapping.switched_off:
                mapping.seen_on = False
            elif new == STATE_OFF and old == STATE_ON:
                if now < mapping.off_is_ours_until:
                    continue
                mapping.switched_off = True
                mapping.dirty = False
                mapping.pending_data = None
                # What is under way will switch it on: see _send_command
                mapping.on_is_ours_until = math.inf if mapping.sending else mapping.lands_until
                if not mapping.sending and now < mapping.lands_until:
                    self._queue_off(mapping)
                _LOGGER.info("%s was switched off; leaving it alone", entity_id)
                self._history.add(f"{entity_id} switched off by somebody else")
            elif new == STATE_ON and mapping.switched_off:
                mapping.seen_on = True
                self._left_alone(mapping)

    def _left_alone(self, mapping: LightMapping) -> bool:
        """Whether a light is switched off by somebody else, and not on again."""
        if not mapping.switched_off:
            return False
        if not mapping.seen_on or time.monotonic() < mapping.on_is_ours_until:
            return True
        mapping.switched_off = mapping.seen_on = False
        mapping.forget_colour()
        _LOGGER.info("%s was switched on; it follows again", mapping.entity_id)
        self._history.add(f"{mapping.entity_id} switched on again")
        return False

    def handle_light_command(self, light_id: int, body: dict[str, Any]) -> None:
        """Apply a v1 ``PUT /lights/{id}/state`` body (TV classic mode).

        Successive PUTs for one light are merged into its slot (the TV sends
        ``xy`` and ``bri`` as separate requests) and drained at Zigbee pace.
        No snapshot/restore: like a real bridge, the lights just follow.
        """
        if self._closed:
            return
        if self._suppressed:
            # Paused or releasing: drop it, don't queue it. Classic mode is a
            # continuous stream of updates like DTLS frames are — the TV will
            # send another one on its next paint tick once suppression ends,
            # so there's nothing worth buffering.
            return
        mapping = self._mappings.get(light_id)
        if mapping is None or self._left_alone(mapping):
            return
        data = _v1_state_to_service_data(body)
        if not data:
            return
        pending = (
            mapping.pending_data
            if mapping.dirty and mapping.pending_data and mapping.explicit_transition
            else {}  # nothing queued, or a stream-mode slot: start fresh
        )
        if data.get("_service") == "turn_off":
            pending = {}  # anything queued before an "off" is moot
        elif pending.get("_service") == "turn_off":
            if body.get("on") is not True:
                return  # colour tweaks while the light is being turned off are moot
            pending = {}  # explicit on: supersedes the queued off
        pending.update(data)
        pending["entity_id"] = mapping.entity_id
        mapping.pending_data = pending
        mapping.explicit_transition = True
        mapping.dirty = True
        self._wake.set()
        self._ensure_drain_task()

    def _schedule_update(self, channel: ChannelColor, color_space: int) -> None:
        """Write the freshest colour into a light's slot if it changed enough.

        Does not set ``transition`` — the drain loop sets it dynamically based
        on the measured interval between commands to each light.
        """
        mapping = self._mappings.get(channel.channel_id)
        if not mapping or self._left_alone(mapping):
            return
        if not self._active and mapping.dirty and mapping.explicit_transition:
            # No session, and a classic command is waiting in this slot: a
            # stray frame must not take its place (see the drain loop, which
            # sends no stream colour outside a session).
            return

        # Nothing sent to this light yet in this session: always send
        first = mapping.last_r < 0

        if color_space == COLOR_SPACE_XY:
            # Convert 16-bit values to CIE xy + brightness
            x = channel.r / 65535.0
            y = channel.g / 65535.0
            bri = channel.b

            # Scale brightness to 0-255
            brightness = round(bri / 65535 * 255)
            if brightness < BLACK_BELOW:
                brightness = 0
            was_black = round(mapping.last_b / 65535 * 255) < BLACK_BELOW

            # Check tolerance
            last_x = mapping.last_r / 65535.0 if mapping.last_r >= 0 else -1
            last_y = mapping.last_g / 65535.0 if mapping.last_g >= 0 else -1
            similar = (
                abs(x - last_x) < CIE_TOLERANCE
                and abs(y - last_y) < CIE_TOLERANCE
                and abs(bri - mapping.last_b) < _tolerance(mapping.last_b)
            )
            if not first and _is_redundant(brightness == 0, was_black, similar):
                return

            mapping.last_r = channel.r
            mapping.last_g = channel.g
            mapping.last_b = channel.b

            service_data = {
                "entity_id": mapping.entity_id,
                "xy_color": [x, y],
                "brightness": brightness,
            }
        else:
            # RGB mode
            r = channel.r
            g = channel.g
            b = channel.b

            # Scale 16-bit to 8-bit; derive brightness from peak channel. Black
            # gives 0, and light.turn_on with brightness 0 turns the light off,
            # as an XY frame with no brightness does.
            brightness = max(r, g, b) >> 8
            if brightness < BLACK_BELOW:
                brightness = 0
            last_level = max(mapping.last_r, mapping.last_g, mapping.last_b)
            was_black = last_level >> 8 < BLACK_BELOW
            tolerance = _tolerance(last_level)

            similar = (
                abs(r - mapping.last_r) < tolerance
                and abs(g - mapping.last_g) < tolerance
                and abs(b - mapping.last_b) < tolerance
            )
            if not first and _is_redundant(brightness == 0, was_black, similar):
                return

            mapping.last_r = r
            mapping.last_g = g
            mapping.last_b = b

            service_data = {
                "entity_id": mapping.entity_id,
                "rgb_color": [r >> 8, g >> 8, b >> 8],
                "brightness": brightness,
            }

        # Write into the slot — drain loop picks up the freshest value
        if not mapping.dirty:
            mapping.waiting_since = time.monotonic()
        mapping.pending_data = service_data
        mapping.dirty = True
        self._wake.set()
