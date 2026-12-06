"""Ambilight colours read from a Philips TV's JointSpace API (experimental).

For TVs that lost the "Ambilight+Hue" menu and so can't stream to the emulated
bridge: Home Assistant asks the TV for its measured Ambilight edge colours and
feeds them to the same engine the HueStream input feeds.

Untested on a real TV. Nothing here was measured: every protocol fact the code
relies on comes from third-party code and documentation. Those facts, with a
number the comments below refer to:

* [1] The API is JSON over HTTP, at ``https://<tv>:1926/6/...`` on Android and
  Titan OS sets and ``http://<tv>:1925/...`` on older ones. ``GET system``
  answers without credentials; its ``featuring.systemfeatures`` says whether
  the TV wants pairing (``pairing_type``) and HTTPS (``secured_transport``).
* [2] Pairing: the client asks (``pair/request``), the TV shows a PIN, the
  client confirms it (``pair/grant``). That yields a device id and a key,
  which are from then on the user name and password of HTTP Digest
  authentication on every request.
* [3] The TV's certificate is self-signed; clients don't verify it.
* [4] ``GET ambilight/topology`` gives the number of pixels on each side
  (``left``, ``top``, ``right``, ``bottom``; a side may have none, and a
  count may come as a string). ``GET ambilight/measured`` gives the colours
  sampled from the picture, before the TV's own Ambilight processing, as
  layer > side > pixel index > ``r``/``g``/``b`` (0-255). Pixels are numbered
  clockwise as seen by the viewer, from 0 on each side. ``ambilight/processed``
  has the same shape and holds the colours after processing.
* [5] Polling: one request at a time, backing off on errors; a TV asked too
  fast may stop answering. A TV in standby may not answer at all.

Sources: the ``ha-philipsjs`` library (https://github.com/danielperna84/ha-philipsjs:
ports, ``system``, pairing, Digest authentication, no certificate check); the
original JointSpace API documentation
(https://jointspace.sourceforge.net/projectdata/documentation/jasonApi/1/doc/API.html:
the ambilight resources, their shape and the pixel order); and the unofficial
reference for API version 6 in the pylips project
(https://github.com/eslavnov/pylips/tree/master/docs).

The first part of this module is pure (no I/O, no Home Assistant): topology,
geometry, per-light colours; it loads without the library. The client below it
talks to the TV through ``ha-philipsjs``, the library Home Assistant's own
Philips TV integration uses. The poller at the end turns samples into
entertainment sessions.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .const import COLOR_SPACE_RGB, FRAME_TIMEOUT
from .entertainment import ChannelColor

# Imported here, when the module itself is loaded (off the event loop in Home
# Assistant), not at first use. Only the client needs it: without the library
# the rest of the module still loads.
try:
    import haphilipsjs
    import httpx
except ImportError:
    haphilipsjs = None  # type: ignore[assignment]

_LOGGER = logging.getLogger(__name__)

API_VERSION = 6
REQUEST_TIMEOUT = 3.0  # seconds per request to the TV
SYSTEM_TIMEOUT = 10.0  # GET system may try both ports

# Polling [5]. Fixed on purpose: the lights take a few commands per second in
# total, and a TV asked too fast may stop answering altogether.
POLL_INTERVAL = 0.25  # seconds between polls (4 Hz), one request in flight
BACKOFF_MIN = 1.0  # seconds to wait after a failed poll, doubling up to...
BACKOFF_MAX = 30.0
START_SAMPLES = 2  # consecutive non-black samples that start a session
BLACK_TIMEOUT = 60.0  # seconds of black that end a session (Ambilight off, standby)
SILENCE_TIMEOUT = FRAME_TIMEOUT  # seconds without an answer; the engine's watchdog acts on it

SIDES = ("top", "right", "bottom", "left")  # clockwise, from the top-left corner
MAX_PIXELS_PER_SIDE = 512  # sanity bound on a reported topology

POSITION_AUTO = "auto"
# Half-width of the stretch of border averaged for one light, in side lengths
# (the border is 4 long). The eight directions offered in the flow are 0.5
# apart, so neighbouring directions don't share pixels.
WINDOW_HALF_WIDTH = 0.25

# A sample counts as black when no channel of any pixel reaches this (of 255).
BLACK_THRESHOLD = 8
# A light gets a new colour only when a channel moved at least this far (of
# 255) from the last colour sent. Measured values flicker by a few steps on a
# still picture, and the engine's own tolerance is far below one 8-bit step.
DEADBAND = 8

type Pixel = tuple[str, int]  # (side, index on that side)
type RGB = tuple[int, int, int]


# ---------------------------------------------------------------------------
# Pure core
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Topology:
    """Pixel count per side of the screen."""

    left: int
    top: int
    right: int
    bottom: int
    layers: int = 1

    def count(self, side: str) -> int:
        return int(getattr(self, side))

    def as_dict(self) -> dict[str, int]:
        return {
            "layers": self.layers,
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
        }


def _count(value: Any) -> int:
    """A pixel count that may arrive as an int or a numeric string."""
    if isinstance(value, bool):
        raise ValueError(f"not a count: {value!r}")
    if isinstance(value, str):
        value = int(value.strip())
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or not 0 <= value <= MAX_PIXELS_PER_SIDE:
        raise ValueError(f"not a count: {value!r}")
    return value


def parse_topology(payload: Any) -> Topology:
    """Validate an ``ambilight/topology`` response. Raises ValueError."""
    if not isinstance(payload, dict):
        raise ValueError("topology is not an object")
    counts = {side: _count(payload.get(side, 0)) for side in SIDES}
    if not any(counts.values()):
        raise ValueError("topology has no pixels")
    try:
        layers = _count(payload.get("layers", 1))
    except ValueError:
        layers = 1
    return Topology(layers=max(layers, 1), **counts)


def pixel_point(side: str, index: int, count: int) -> float:
    """Where a pixel sits on the border, as a distance in side lengths.

    The border is walked clockwise from the top-left corner: top 0-1 (left to
    right), right 1-2 (top to bottom), bottom 2-3 (right to left), left 3-4
    (bottom to top). That is also the order the TV numbers its pixels in.
    """
    return SIDES.index(side) + (index + 0.5) / count


def bearing_point(degrees: float) -> float:
    """Border point for a direction seen from the screen's centre.

    0 is straight up, clockwise. The screen is treated as a square, so the
    diagonals land exactly on its corners (45 is the top-right corner).
    """
    angle = math.radians(degrees % 360)
    dx, dy = math.sin(angle), math.cos(angle)
    scale = max(abs(dx), abs(dy))
    x, y = dx / scale, dy / scale
    if dy >= abs(dx):
        point = (x + 1) / 2
    elif dx >= abs(dy):
        point = 1 + (1 - y) / 2
    elif -dy >= abs(dx):
        point = 2 + (1 - x) / 2
    else:
        point = 3 + (y + 1) / 2
    return point % 4


def auto_point(index: int, count: int) -> float:
    """Lights without a direction share the top edge, left to right."""
    return (index + 0.5) / count


def parse_position(value: Any) -> float | None:
    """A stored light position: degrees (0 to below 360), or None for auto."""
    if value is None or isinstance(value, bool):
        return None
    try:
        degrees = float(value)
    except (TypeError, ValueError):
        return None
    if not 0 <= degrees < 360:
        return None
    return degrees


def _distance(a: float, b: float) -> float:
    d = abs(a - b) % 4
    return min(d, 4 - d)


def pixels_near(topology: Topology, point: float) -> tuple[Pixel, ...]:
    """The pixels within the window around a border point.

    When the window holds none (few pixels, or a side without any), the
    nearest pixels are used instead, so a light is never left without colour.
    """
    distances = [
        (_distance(pixel_point(side, i, n), point), (side, i))
        for side in SIDES
        if (n := topology.count(side))
        for i in range(n)
    ]
    limit = max(WINDOW_HALF_WIDTH, min(d for d, _ in distances))
    return tuple(pixel for d, pixel in distances if d <= limit + 1e-9)


def resolve_lights(topology: Topology, positions: list[Any]) -> list[tuple[Pixel, ...]]:
    """The pixels feeding each light, given the lights' stored positions in order.

    Lights without a direction share the top edge among themselves, in order:
    lights that have one take no place there.
    """
    degrees = [parse_position(value) for value in positions]
    auto_count = degrees.count(None)
    auto_seen = 0
    resolved = []
    for value in degrees:
        if value is None:
            point = auto_point(auto_seen, auto_count)
            auto_seen += 1
        else:
            point = bearing_point(value)
        resolved.append(pixels_near(topology, point))
    return resolved


def _channel(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"not a colour value: {value!r}")
    return min(max(int(value), 0), 255)


def parse_measured(payload: Any, topology: Topology) -> dict[Pixel, RGB]:
    """Colours of the layer nearest the screen. Raises ValueError if none is usable.

    Pixels the topology doesn't know and malformed entries are skipped.
    """
    if not isinstance(payload, dict):
        raise ValueError("colours are not an object")
    layer = payload.get("layer1")
    if not isinstance(layer, dict):
        layers = sorted(k for k, v in payload.items() if isinstance(v, dict))
        if not layers:
            raise ValueError("colours have no layer")
        layer = payload[layers[0]]
    pixels: dict[Pixel, RGB] = {}
    for side in SIDES:
        entries = layer.get(side)
        if not isinstance(entries, dict):
            continue
        for key, colour in entries.items():
            try:
                index = int(key)
                rgb = (_channel(colour["r"]), _channel(colour["g"]), _channel(colour["b"]))
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= index < topology.count(side):
                pixels[(side, index)] = rgb
    if not pixels:
        raise ValueError("colours have no usable pixel")
    return pixels


def is_black(pixels: dict[Pixel, RGB]) -> bool:
    return all(max(rgb) < BLACK_THRESHOLD for rgb in pixels.values())


def light_colors(pixels: dict[Pixel, RGB], resolved: list[tuple[Pixel, ...]]) -> list[RGB | None]:
    """Mean colour of each light's pixels; None when the sample has none of them."""
    colors: list[RGB | None] = []
    for wanted in resolved:
        found = [pixels[p] for p in wanted if p in pixels]
        if not found:
            colors.append(None)
            continue
        colors.append(
            (
                round(sum(c[0] for c in found) / len(found)),
                round(sum(c[1] for c in found) / len(found)),
                round(sum(c[2] for c in found) / len(found)),
            )
        )
    return colors


class Deadband:
    """Turns per-light colours into engine channels, dropping insignificant changes."""

    def __init__(self) -> None:
        self._sent: dict[int, RGB] = {}

    def reset(self) -> None:
        """Forget what was sent, so every light gets its next colour."""
        self._sent.clear()

    def filter(self, colors: list[RGB | None]) -> list[ChannelColor]:
        """Channels (1-based light ids, 16-bit RGB) for the lights that changed enough."""
        channels = []
        for index, rgb in enumerate(colors):
            if rgb is None:
                continue
            last = self._sent.get(index)
            if last is not None and all(abs(a - b) < DEADBAND for a, b in zip(rgb, last)):
                continue
            self._sent[index] = rgb
            channels.append(ChannelColor(index + 1, rgb[0] * 257, rgb[1] * 257, rgb[2] * 257))
        return channels


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class TVError(Exception):
    """The TV gave no usable answer."""


class TVUnreachable(TVError):
    """No connection, or no answer in time."""


class TVTimeout(TVUnreachable):
    """No answer in time."""


class TVAuthError(TVError):
    """The TV refused the credentials or the PIN."""


class TVBadResponse(TVError):
    """The TV answered with an error status or an unusable body."""


class TVBadTopology(TVBadResponse):
    """The TV's Ambilight layout is unusable (no pixels, or not an Ambilight TV)."""


PAIRING_APP_ID = "ha_hue_entertainment"
PAIRING_APP_NAME = "Hue Entertainment Bridge"
PAIRING_DEVICE_NAME = "Home Assistant"


def _system_features(system: Any) -> dict[str, Any]:
    """``featuring.systemfeatures`` of a system description, however malformed."""
    featuring = system.get("featuring") if isinstance(system, dict) else None
    features = featuring.get("systemfeatures") if isinstance(featuring, dict) else None
    return features if isinstance(features, dict) else {}


def _usable_system(system: dict[str, Any]) -> dict[str, Any]:
    """A system description the library accepts: it expects objects where a TV may send null."""
    system = dict(system)
    if not isinstance(system.get("featuring"), dict):
        system.pop("featuring", None)
    elif not isinstance(system["featuring"].get("systemfeatures"), dict):
        system["featuring"] = {
            k: v for k, v in system["featuring"].items() if k != "systemfeatures"
        }
    return system


class JointSpaceClient:
    """The few JointSpace requests this input needs, one at a time.

    ``ha-philipsjs`` owns the HTTP session, Digest auth and the TV's JSON
    quirks. Its own read timeout is 20 s, so every call here gets a shorter
    one. From 3.3.0 it also stops asking an endpoint that once answered 403 or
    404 until told otherwise; the underlying object is therefore replaced
    after any failed read, so one stray 404 can't silence polling for good.
    """

    def __init__(
        self,
        host: str,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        self._host = host
        self._username = username
        self._password = password
        self._secured: bool | None = None  # None until GET system has said
        self._system: dict[str, Any] | None = None
        self._tv: Any = None

    @property
    def secured(self) -> bool | None:
        """True when talking HTTPS on :1926, False for HTTP on :1925."""
        return self._secured

    @property
    def needs_pairing(self) -> bool:
        return _system_features(self._system).get("pairing_type") == "digest_auth_pairing"

    @property
    def credentials(self) -> tuple[str | None, str | None]:
        return self._username, self._password

    def _new_tv(self, secured: bool) -> Any:
        if haphilipsjs is None:
            raise TVError("the ha-philipsjs library is not installed")
        system = self._system
        if not secured and _system_features(system).get("secured_transport") in ("true", True):
            # The library picks HTTPS whenever the system description asks for
            # it, whatever it is told. Asked for plain HTTP, hide that wish.
            system = {
                **system,  # type: ignore[dict-item]
                "featuring": {
                    **system["featuring"],  # type: ignore[index]
                    "systemfeatures": {
                        **_system_features(system),
                        "secured_transport": "false",
                    },
                },
            }
        return haphilipsjs.PhilipsTV(
            self._host,
            API_VERSION,
            secured_transport=secured,
            username=self._username,
            password=self._password,
            system=system,
        )

    async def _drop_tv(self) -> None:
        tv, self._tv = self._tv, None
        if tv is not None:
            try:
                await tv.aclose()
            except Exception:  # noqa: BLE001 — closing a broken session must not raise
                _LOGGER.debug("Closing the TV session failed", exc_info=True)

    async def close(self) -> None:
        await self._drop_tv()

    async def _call(
        self, method: str, *args: Any, timeout: float | None = None, secured: bool | None = None
    ) -> Any:
        """Run one library call, mapping every failure to a TVError."""
        if timeout is None:
            timeout = REQUEST_TIMEOUT
        if secured is None:
            secured = bool(self._secured)
        try:
            if self._tv is None:
                self._tv = self._new_tv(secured)
            async with asyncio.timeout(timeout):
                return await getattr(self._tv, method)(*args)
        except TVError:
            raise
        except TimeoutError as err:
            await self._drop_tv()
            raise TVTimeout(f"no answer within {timeout:g} s") from err
        except (haphilipsjs.AutenticationFailure, haphilipsjs.PairingFailure) as err:
            raise TVAuthError(str(err) or type(err).__name__) from err
        except haphilipsjs.NoneJsonData as err:
            await self._drop_tv()
            raise TVBadResponse("not JSON") from err
        except (haphilipsjs.GeneralFailure, httpx.HTTPError) as err:
            # The library's pairing calls let httpx errors through as they are
            await self._drop_tv()
            raise TVUnreachable(str(err) or type(err).__name__) from err
        except Exception as err:  # noqa: BLE001
            # A malformed address, or an answer the library trips over. None
            # of it may escape as anything but a TVError: the poller and the
            # flows only know those.
            await self._drop_tv()
            raise TVBadResponse(f"unexpected {type(err).__name__}: {err}") from err

    async def system(self) -> dict[str, Any]:
        """Find the TV (HTTPS first, then HTTP) and read its system description."""
        last: TVError = TVUnreachable("no answer")
        for secured in (True, False):
            await self._drop_tv()
            try:
                system = await self._call("getSystem", timeout=SYSTEM_TIMEOUT, secured=secured)
            except TVError as err:
                last = err
                continue
            if not isinstance(system, dict) or not system:
                last = TVBadResponse("system: error status or unusable body")
                continue
            decoded = getattr(self._tv, "system", None)
            self._system = _usable_system(decoded if isinstance(decoded, dict) else system)
            self._secured = _system_features(self._system).get("secured_transport") in (
                "true",
                True,
            )
            await self._drop_tv()
            return self._system
        await self._drop_tv()
        raise last

    def use_http(self) -> None:
        """Talk plain HTTP on :1925 whatever the TV advertises (manual testing)."""
        self._secured = False

    async def _read(self, method: str, what: str) -> Any:
        payload = await self._call(method)
        if not payload:
            await self._drop_tv()
            raise TVBadResponse(f"{what}: error status or empty body")
        return payload

    async def topology(self) -> Topology:
        try:
            payload = await self._read("getAmbilightTopology", "ambilight/topology")
            return parse_topology(payload)
        except TVBadResponse as err:
            raise TVBadTopology(str(err)) from err
        except ValueError as err:
            raise TVBadTopology(f"ambilight/topology: {err}") from err

    async def colours(self, source: str = "measured") -> Any:
        """Raw ``ambilight/measured`` (or ``processed``) response."""
        method = "getAmbilightProcessed" if source == "processed" else "getAmbilightMeasured"
        return await self._read(method, f"ambilight/{source}")

    async def measured(self, topology: Topology) -> dict[Pixel, RGB]:
        payload = await self.colours()
        try:
            return parse_measured(payload, topology)
        except ValueError as err:
            raise TVBadResponse(f"ambilight/measured: {err}") from err

    async def pair_request(self) -> dict[str, Any]:
        """Ask the TV to show a PIN. Returns the state ``pair_grant`` needs."""
        try:
            state: dict[str, Any] = await self._call(
                "pairRequest",
                PAIRING_APP_ID,
                PAIRING_APP_NAME,
                PAIRING_DEVICE_NAME,
                "Android",
                "native",
                timeout=SYSTEM_TIMEOUT,
            )
        except (KeyError, ValueError) as err:
            await self._drop_tv()
            raise TVBadResponse(f"pair/request: {err!r}") from err
        return state

    async def pair_grant(self, state: dict[str, Any], pin: str) -> tuple[str, str]:
        """Finish pairing with the PIN shown on the TV; keeps the credentials."""
        try:
            username, password = await self._call("pairGrant", state, pin, timeout=SYSTEM_TIMEOUT)
        except (KeyError, ValueError) as err:
            await self._drop_tv()
            raise TVBadResponse(f"pair/grant: {err!r}") from err
        self._username, self._password = username, password
        await self._drop_tv()
        return username, password


# ---------------------------------------------------------------------------
# Poller
# ---------------------------------------------------------------------------


def _is_zero(pixels: dict[Pixel, RGB]) -> bool:
    return not any(any(rgb) for rgb in pixels.values())


def _describe(pixels: dict[Pixel, RGB]) -> str:
    return " ".join(
        f"{side}=[{','.join('%d/%d/%d' % pixels[p] for p in sorted(pixels) if p[0] == side)}]"
        for side in SIDES
    )


class JointSpacePoller:
    """Polls the TV's Ambilight colours and drives entertainment sessions with them.

    A session starts on START_SAMPLES non-black samples in a row. While it
    runs every sample is fed to the engine, black ones too. It ends after
    BLACK_TIMEOUT of black (ended here) or SILENCE_TIMEOUT without an answer
    (ended by the engine's frame watchdog, which this input feeds like any
    other).

    Nobody can tell a polled TV that the lights were released, so ``release``
    disarms the poller instead: it keeps polling but starts nothing until one
    of those two end conditions has been seen. Arming is not persisted.
    """

    def __init__(
        self,
        client: JointSpaceClient,
        entity_ids: list[str],
        positions: dict[str, Any],
        *,
        handle_channels: Callable[[list[ChannelColor], int], None],
        start_session: Callable[[], Awaitable[None]],
        stop_session: Callable[[], Awaitable[None]],
        is_active: Callable[[], bool],
        is_suppressed: Callable[[], bool],
    ) -> None:
        self._client = client
        self._entity_ids = list(entity_ids)
        self._positions = [positions.get(entity_id) for entity_id in entity_ids]
        self._handle_channels = handle_channels
        self._start_session = start_session
        self._stop_session = stop_session
        self._is_active = is_active
        self._is_suppressed = is_suppressed

        self._topology: Topology | None = None  # None while not connected
        self._logged_topology: Topology | None = None
        self._resolved: list[tuple[Pixel, ...]] = []
        self._deadband = Deadband()
        self._armed = True
        self._in_session = False
        self._was_suppressed = False
        self._unexpected_logged: str | None = None
        self._non_black = 0  # consecutive non-black samples
        self._black_since: float | None = None
        self._silent_since: float | None = None
        self._first_sample_logged = False
        self._zero_checked = False

        self._polls = 0
        self._failures = 0
        self._failure_streak = 0
        self._sessions = 0
        self._last_error: str | None = None
        self._last_latency: float | None = None

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def stats(self) -> dict[str, Any]:
        """Counters and the resolved layout, for diagnostics."""
        return {
            "armed": self._armed,
            "connected": self._topology is not None and self._failure_streak == 0,
            "transport": {True: "https", False: "http", None: None}[self._client.secured],
            "polls": self._polls,
            "failed_polls": self._failures,
            "consecutive_failures": self._failure_streak,
            "last_error": self._last_error,
            "last_latency_ms": (
                None if self._last_latency is None else round(self._last_latency * 1000)
            ),
            "sessions_started": self._sessions,
            "topology": None if self._topology is None else self._topology.as_dict(),
            "light_pixels": {
                entity_id: [f"{side}:{index}" for side, index in pixels]
                for entity_id, pixels in zip(self._entity_ids, self._resolved)
            },
        }

    def release(self) -> None:
        """The lights were released: start nothing until the TV goes dark or away."""
        if self._armed:
            _LOGGER.info(
                "TV input disarmed by release; it re-arms after %g s of black or %g s "
                "without an answer from the TV",
                BLACK_TIMEOUT,
                SILENCE_TIMEOUT,
            )
        self._armed = False
        self._non_black = 0

    def _rearm(self, reason: str) -> None:
        self._armed = True
        self._non_black = 0
        _LOGGER.info("TV input armed again (%s)", reason)

    async def run(self) -> None:
        """Poll until cancelled."""
        backoff = BACKOFF_MIN
        task = asyncio.current_task()
        try:
            while True:
                if task is not None and task.cancelling():
                    # Cancelled, but a callback awaited on the way swallowed
                    # it. None is known to; this is a guard, because whoever
                    # cancelled is waiting for this task to end.
                    raise asyncio.CancelledError
                started = time.monotonic()
                try:
                    if self._topology is None:
                        await self._connect()
                        started = time.monotonic()
                    assert self._topology is not None
                    pixels = await self._client.measured(self._topology)
                    self._last_latency = time.monotonic() - started
                    await self._on_sample(pixels)
                except Exception as err:  # noqa: BLE001
                    # Not only TVError: whatever goes wrong, this task must
                    # keep running, or the lights stop following with nothing
                    # to show for it. (Cancellation is not an Exception.)
                    self._on_failure(err)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, BACKOFF_MAX)
                    continue
                backoff = BACKOFF_MIN
                await asyncio.sleep(max(0.0, POLL_INTERVAL - (time.monotonic() - started)))
        finally:
            await self._client.close()

    async def _connect(self) -> None:
        """Learn the transport (first time) and the pixel layout (every reconnect)."""
        if self._client.secured is None:
            system = await self._client.system()
            _LOGGER.info(
                "TV %r answers on %s; API %s; features %s",
                system.get("name"),
                "https :1926" if self._client.secured else "http :1925",
                system.get("api_version"),
                system.get("featuring", {}).get("systemfeatures"),
            )
        topology = await self._client.topology()
        if topology != self._logged_topology:
            # Once, and again only if a reconnect finds a different layout
            self._logged_topology = topology
            _LOGGER.info("Ambilight topology: %s", topology.as_dict())
        self._resolved = resolve_lights(topology, self._positions)
        self._topology = topology
        self._zero_checked = False
        if _LOGGER.isEnabledFor(logging.DEBUG):
            for entity_id, position, wanted in zip(
                self._entity_ids, self._positions, self._resolved
            ):
                _LOGGER.debug(
                    "%s (position %s) follows pixels %s",
                    entity_id,
                    position if parse_position(position) is not None else POSITION_AUTO,
                    ", ".join(f"{side}:{index}" for side, index in wanted),
                )

    def _on_failure(self, err: Exception) -> None:
        now = time.monotonic()
        self._failures += 1
        self._last_error = f"{type(err).__name__}: {err}"
        if not isinstance(err, TVError):
            # Not the TV's doing (the client reports everything as TVError):
            # a bug here or in what the poller calls. Traceback once per
            # distinct error; the TV's own state is left as it was.
            if self._last_error != self._unexpected_logged:
                self._unexpected_logged = self._last_error
                _LOGGER.error(
                    "Unexpected error while polling the TV; polling continues", exc_info=err
                )
            return
        self._failure_streak += 1
        self._topology = None  # read it again once the TV answers
        self._non_black = 0
        if self._silent_since is None:
            self._silent_since = now
        if self._failure_streak == 1:
            if isinstance(err, TVAuthError):
                _LOGGER.error(
                    "The TV refused the stored credentials (%s); pair again from the "
                    "integration's options",
                    err,
                )
            else:
                _LOGGER.info("TV not answering (%s); retrying quietly", self._last_error)
        else:
            _LOGGER.debug("Poll failed %d times in a row: %s", self._failure_streak, err)
        if not self._armed and now - self._silent_since >= SILENCE_TIMEOUT:
            self._rearm(f"no answer from the TV for {SILENCE_TIMEOUT:g} s")

    async def _on_sample(self, pixels: dict[Pixel, RGB]) -> None:
        now = time.monotonic()
        self._polls += 1
        if self._failure_streak:
            _LOGGER.info("TV answering again after %d failed polls", self._failure_streak)
            self._failure_streak = 0
        self._silent_since = None

        if not self._first_sample_logged:
            self._first_sample_logged = True
            _LOGGER.info("First Ambilight sample (r/g/b per pixel): %s", _describe(pixels))
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Sample in %.0f ms: %s", (self._last_latency or 0) * 1000, _describe(pixels)
            )
        if not self._zero_checked and _is_zero(pixels):
            self._zero_checked = True
            await self._log_processed()

        black = is_black(pixels)
        if black:
            self._non_black = 0
            if self._black_since is None:
                self._black_since = now
        else:
            self._non_black += 1
            self._black_since = None
        black_too_long = black and now - (self._black_since or now) >= BLACK_TIMEOUT

        active = self._is_active()
        if self._in_session and not active:
            self._in_session = False
            _LOGGER.info("Session ended by the bridge (TV silent, or lights released)")

        if not self._armed:
            if black_too_long:
                self._rearm(f"Ambilight black for {BLACK_TIMEOUT:g} s")
            return

        if not active:
            if self._non_black < START_SAMPLES:
                return
            _LOGGER.info("Ambilight colours from the TV: starting a session")
            self._deadband.reset()
            await self._start_session()
            self._in_session = True
            self._sessions += 1
        elif black_too_long:
            _LOGGER.info("Ambilight black for %g s: ending the session", BLACK_TIMEOUT)
            self._in_session = False
            await self._stop_session()
            return

        if self._is_suppressed():
            self._was_suppressed = True
        elif self._was_suppressed:
            # The engine drops what it is fed while paused and forgets what
            # it had sent: give every light its colour again.
            self._was_suppressed = False
            self._deadband.reset()

        self._handle_channels(
            self._deadband.filter(light_colors(pixels, self._resolved)), COLOR_SPACE_RGB
        )

    async def _log_processed(self) -> None:
        """All-zero colours: say whether ``processed`` differs (once per connection)."""
        try:
            payload = await self._client.colours("processed")
            assert self._topology is not None
            zero = _is_zero(parse_measured(payload, self._topology))
            processed = "all zero too" if zero else "not all zero"
        except (TVError, ValueError) as err:
            processed = f"unavailable ({err})"
        _LOGGER.info(
            "ambilight/measured is all zero (Ambilight off, or not reported by this TV); "
            "ambilight/processed is %s",
            processed,
        )
