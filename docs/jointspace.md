# Philips TVs without Ambilight+hue (JointSpace input, experimental)

Some recent Philips TVs have no **Ambilight+hue** menu, so they
cannot pair with a Hue bridge, real or emulated. The OLED909 is the one
reported case. These TVs do answer the JointSpace API that phone apps and
Home Assistant's own Philips TV integration use, and that API can report the
colours the Ambilight LEDs are showing.

With this input, Home Assistant asks the TV for those colours a few times per
second and drives your lights with them. Nothing listens for the TV: no port
80, no port 2100, no mDNS record.

**Nobody has run this against a real TV yet.** It is built from other
projects' code and documentation and tested against a simulated TV. If you
try it, please open an issue with what you saw, whether it worked or not; the
[first test](#first-test-on-a-real-tv) section says what helps most.

## How it differs from the Ambilight+hue menu

| | Ambilight+hue (emulated bridge) | JointSpace input |
|---|---|---|
| Who decides each lamp's colour | the TV, from where you placed the lamp in its menu | Home Assistant, from the direction you give each light |
| How colours travel | the TV streams them, 25 times per second | Home Assistant polls the TV, 4 times per second |
| When a session starts and ends | the TV starts and stops the stream | Home Assistant infers it from the colours (see below) |
| Ports on the Home Assistant host | 80 and 2100 | none |
| Tested on real hardware | yes | no |

The lights themselves take a handful of Zigbee commands per second in total
(about 1.5 updates per light per second with four lights), so the slower
input costs less than the numbers suggest: expect up to a quarter of a second
of extra delay.

## Setup

One input per installation: the integration has a single entry, and its input
is chosen when the entry is created. To switch an existing installation,
remove the integration and add it again.

1. Turn the TV on, with Ambilight on and following the picture.
2. **Settings > Devices & Services > Add Integration > Hue Entertainment Bridge**.
3. Select the lights, and choose **Philips TV without Ambilight+hue
   (JointSpace, experimental)** as the colour source.
4. Enter the TV's IP address.
5. If the TV shows a PIN, type it in. A refused or expired PIN makes the TV
   show a new one.
6. For each light, choose the direction in which it sits as seen from the
   middle of the screen: above, below, left, right, or one of the four
   corners. The light then follows the Ambilight colours on that part of the
   screen's edge. A light blinks as its form opens, unless Ambilight is
   running. Several lights may share a direction; they get the same
   colour. Lights left on **Automatic** share the top edge, from left to right
   in the order you selected them.

**Configure** on the integration card changes the lights, the TV's address
and the directions, and can pair again (for example after the TV was reset).
The TV must be on while you save: the settings are checked against it.

On a TV whose Ambilight has no LEDs on one side (often the bottom), a light
set to that side follows the nearest LEDs of the neighbouring sides.

### Checking the directions

Press **Test lights** on the device page while the lights are not following
the TV. For 10 seconds each light shows a colour for its direction:

| Direction | Colour |
|---|---|
| Left | red |
| Above | green |
| Right | blue |
| Below | white |
| A corner | a mix of its two sides |

A light in another colour than its place around the screen calls for has the
wrong direction: change it under **Configure**. The test uses your settings
only, not the TV, which may be off.

## When the lights follow the TV

- A session **starts** when the TV reports colours (two samples in a row that
  are not black). The lights' state at that moment is remembered.
- While it runs, the lights follow the picture, dark scenes included: on a
  black screen they switch off, and come back on with the colours.
- It **ends** after 60 seconds of black (Ambilight switched off, TV off with
  its network still up), or 10 seconds without an answer from the TV
  (standby, unplugged). The lights then return to how they were.

The **Ambilight active** and **Status** entities work as with the bridge
input; a session shows as `streaming`.

### Pause and release

[`pause`, `resume` and `release`](pause-release.md) work, with one difference.
A polled TV cannot be told to stop, and it keeps reporting colours after a
`release`. So after a release the integration holds back until the session
would have ended anyway: 60 seconds of black, or 10 seconds without an answer.
Only then can new colours start a session again. In practice: after a bedtime
sweep the lights stay off for as long as the TV keeps playing, and follow it
again the next time it is switched on.

Restarting Home Assistant or reloading the integration forgets that it was
holding back.

During a `pause`, polling continues and the session stays up; the colours are
just not applied.

## Things to know

- **Requirement.** This input uses [`ha-philipsjs`](https://pypi.org/project/ha-philipsjs/),
  the library behind Home Assistant's Philips TV integration. Home Assistant
  installs it with this integration, for everyone, whichever input is used.
- **Credentials.** Pairing gives Home Assistant a device id and a key for the
  TV. They are stored in the integration's config entry, like other
  integrations' credentials, and redacted from downloaded diagnostics. Keep
  them out of anything you post (see the note under
  [First test on a real TV](#first-test-on-a-real-tv)).
- **The TV's certificate is not verified.** The TV serves HTTPS with a
  self-signed certificate, as every JointSpace client accepts.
- **Home Assistant's Philips TV integration** may poll the same TV. Both can
  run, but they add up: if the TV becomes slow or stops answering, try with
  only one of them.
- **Standby.** The TV is never woken. While it does not answer, the
  integration retries quietly, at most every 30 seconds.
- **Two TVs** are not supported.

## First test on a real TV

What is not known yet, and how to find out. Run the test script first. It
needs a checkout of this repository and a Python 3.14 environment with its
test requirements (`pip install uv`, then
`uv pip install -r requirements_test.txt`; plain `pip` can take very long to
work out the versions):

```
python tests/manual_jointspace.py TV_ADDRESS
python tests/manual_jointspace.py TV_ADDRESS --username ID --password KEY --stress
python tests/manual_jointspace.py TV_ADDRESS --http
```

**Before you post any output or log, remove the TV's credentials.** They are
the device id and the key from pairing, and they let anyone on your network
control the TV:

- in the script's output, the `For later runs: --username … --password …`
  line, and the same values wherever you typed them on a command line;
- in a Home Assistant log with the library's debug logging on, the
  `pair/request` and `pair/grant` lines: `auth_key`, the device `id`,
  `auth_signature` and `pin`.

The script's own `-v` log masks these. Home Assistant's log does not.

| Question | Where the answer shows |
|---|---|
| Does the TV report live colours, and does `ambilight/processed` differ from `ambilight/measured`? | script: the `ambilight/measured:` and `ambilight/processed:` lines (`has colours` or `ALL ZERO`); Home Assistant log: `ambilight/measured is all zero ... ambilight/processed is ...` |
| Does it answer over plain HTTP without credentials? | script with `--http` |
| How fast can it be polled, how long does a call take, do bursts upset it? | script: the latency summary; `--stress` raises the rate until the first failure. Diagnostics: `last_latency_ms`, `failed_polls` |
| What does it report with Ambilight off, the screen off, another input, standby, or the "follow audio" and fixed-colour styles? | run the script in each state; Home Assistant log lines `starting a session`, `Ambilight black for 60 s: ending the session`, `TV not answering` |
| What is the LED layout, and is the numbering clockwise as documented? | script: `Topology:` and the per-poll colours with a picture that is red on one side only; diagnostics: `topology`, `light_pixels` |
| Do the credentials survive a firmware update? | Home Assistant log: `The TV refused the stored credentials` |
| Does the TV keep answering in quick standby? | Home Assistant log: `TV not answering` / `TV answering again` |

For the Home Assistant log, enable debug logging for the integration:

```yaml
logger:
  logs:
    custom_components.hue_entertainment: debug
```

The library's own log (`haphilipsjs: debug`) shows every request and answer.
Add it only **after** the TV is paired: during pairing it writes the new
credentials to the log in full.
