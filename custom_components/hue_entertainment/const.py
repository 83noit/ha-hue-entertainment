"""Constants for the Hue Entertainment Bridge integration."""

DOMAIN = "hue_entertainment"

CONF_LIGHTS = "lights"
CONF_ENTERTAINMENT_PORT = "entertainment_port"
CONF_API_PORT = "api_port"
CONF_BRIDGE_ID = "bridge_id"
CONF_PAIR_NOW = "pair_now"
CONF_BIND_IP = "bind_ip"
CONF_HTTP_MODE = "http_mode"

# Where the colours come from. Absent means the emulated bridge (HueStream).
CONF_INPUT = "input"
INPUT_HUESTREAM = "huestream"  # a TV or app streams to the emulated bridge
INPUT_JOINTSPACE = "jointspace"  # experimental: poll a Philips TV's Ambilight colours
CONF_TV_HOST = "tv_host"
CONF_TV_USERNAME = "tv_username"  # Digest credentials from PIN pairing
CONF_TV_PASSWORD = "tv_password"
CONF_TV_POSITIONS = "tv_positions"  # {light entity id: "auto" or degrees}

# Where the Hue REST API is served from
HTTP_MODE_AUTO = "auto"  # HA's own server if it listens on :80 without TLS, else standalone
HTTP_MODE_STANDALONE = "standalone"  # own aiohttp server on DEFAULT_API_PORT
HTTP_MODE_HOMEASSISTANT = "homeassistant"  # views on hass.http (whatever port HA uses)
DEFAULT_HTTP_MODE = HTTP_MODE_AUTO

# Announce the bridge over SSDP too, for TVs that ignore mDNS
CONF_SSDP = "ssdp"
DEFAULT_SSDP = False

DEFAULT_ENTERTAINMENT_PORT = 2100
DEFAULT_API_PORT = 80

# HueStream protocol
HUESTREAM_HEADER = b"HueStream"
HUESTREAM_HEADER_SIZE = 52  # v2 header
HUESTREAM_CHANNEL_SIZE = 7  # bytes per channel in v2

COLOR_SPACE_RGB = 0x00
COLOR_SPACE_XY = 0x01

# Bridge identity
BRIDGE_MODEL_ID = "BSB002"
BRIDGE_SW_VERSION = "1967054020"
BRIDGE_API_VERSION = "1.67.0"
BRIDGE_UDN_PREFIX = "uuid:2f402f80-da50-11e1-9b23-"  # followed by the MAC, no separators

# Tolerances to avoid redundant light updates. BRIGHTNESS_TOLERANCE is on the
# 0-255 scale sent to the lights; frames carry 16-bit values, so it is scaled up
# before comparing (see BRIGHTNESS_TOLERANCE_16BIT).
CIE_TOLERANCE = 0.03
BRIGHTNESS_TOLERANCE = 16
BRIGHTNESS_TOLERANCE_16BIT = BRIGHTNESS_TOLERANCE * 257  # 255 * 257 == 65535

# Below this brightness (0-255) a colour is black. Some lights take a percentage,
# of which so little is 0: they would switch off, unlike the others.
BLACK_BELOW = 3

# From this far apart (0-255 scale, CIE x or y), two colours of a light are a
# cut rather than a drift of the picture, and the light changes at once.
JUMP_BRIGHTNESS = 64
JUMP_CIE = 0.1

# Seconds to wait for a light to take a command (some 0.2 s over Zigbee) before
# going on with the others.
COMMAND_TIMEOUT = 2.0

# Seconds before a light whose command failed is tried again; doubles with every
# failure in a row up to the maximum.
RETRY_MIN = 1.0
RETRY_MAX = 30.0

# Least time between two commands to one light, in seconds. Zigbee lights take
# longer than that to answer; this is for those whose service returns at once.
MIN_COMMAND_INTERVAL = 0.1

# How long after a command (and its fade) a light may still report the state
# that command, or one before it, gave it. An "off" reported later than that
# after our own last one is somebody else's.
STATE_REPORT_DELAY = 3.0

# Entertainment lifecycle
FRAME_WATCHDOG_INTERVAL = 2.0  # seconds between watchdog polls
FRAME_TIMEOUT = 10.0  # seconds of silence before auto-stop (a real bridge's value)
FRAME_GAP = 2.0  # seconds without frames from which a pause is kept in the event history
RESTORE_TRANSITION = 1.5  # seconds for light transition on restore
RESTORE_TIMEOUT = RESTORE_TRANSITION * 4  # bound on async_reproduce_state; a light that never
# answers must not hang teardown — see EntertainmentEngine.async_restore_lights
CLASSIC_DRAIN_IDLE = 2.0  # seconds without classic-mode commands before the drain loop exits
DRAIN_STOP_TIMEOUT = 2.0  # bound on waiting for the drain loop to stop at the end of a session

# pause() / release(): shared "quiet please" contract for external callers
# coordinating radio airtime (pause) or an intent change like a lighting sweep
# (release) with the bridge — see README "Pause, resume, release".
DEFAULT_YIELD_SECONDS = 2.0  # what `seconds: 0` resolves to on both services
MAX_YIELD_SECONDS = 30.0  # hard cap, enforced at the service schema — a caller
# that forgets resume() must not be able to suppress the lights indefinitely

# release(): optional settle delay. Unlike `seconds` (a background grace
# period the call returns immediately without waiting for), this blocks the
# calling automation itself before the service call returns — giving a
# command that was already mid-send when release() was called (the one gap
# the queued-command flush can't close; "a byte already on the wire stays
# sent") wall-clock time to actually land before the caller's own sweep
# starts competing for the same radio. Capped far below MAX_YIELD_SECONDS:
# this stalls whatever automation called release(), so a caller mistake here
# should waste seconds, not tie up an alarm/bedtime sequence for 30 of them.
DEFAULT_SETTLE_SECONDS = 0.0  # opt-in — off unless a caller asks for it
MAX_SETTLE_SECONDS = 5.0

# Dispatcher signal
SIGNAL_ENTERTAINMENT_CHANGED = f"{DOMAIN}_entertainment_changed"

LINK_BUTTON_TIMEOUT = 60.0  # seconds the link button stays pressed (config flow waits this long)
