# Hue Entertainment Bridge

[![Tests](https://github.com/83noit/ha-hue-entertainment/actions/workflows/tests.yaml/badge.svg)](https://github.com/83noit/ha-hue-entertainment/actions/workflows/tests.yaml)
[![HACS](https://github.com/83noit/ha-hue-entertainment/actions/workflows/hacs.yaml/badge.svg)](https://github.com/83noit/ha-hue-entertainment/actions/workflows/hacs.yaml)
[![Hassfest](https://github.com/83noit/ha-hue-entertainment/actions/workflows/hassfest.yaml/badge.svg)](https://github.com/83noit/ha-hue-entertainment/actions/workflows/hassfest.yaml)
[![Release](https://img.shields.io/github/v/release/83noit/ha-hue-entertainment?sort=semver)](https://github.com/83noit/ha-hue-entertainment/releases)
[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/default)

A Home Assistant integration that emulates a Philips Hue Bridge's **entertainment mode**, allowing a Hue-compatible TV (Ambilight) to control Zigbee lights managed by [ZHA](https://www.home-assistant.io/integrations/zha/).

Your TV thinks it's talking to a real Hue Bridge. Your Zigbee bulbs change colour in sync with what's on screen.

## How it works

```mermaid
flowchart TD
    TV["📺 Ambilight TV"]

    subgraph HA["Home Assistant"]
        subgraph Integration["Hue Entertainment Bridge"]
            API["Hue API\n:80 HTTP — standalone,\nor on HA's own server"]
            DTLS["DTLS Server\n:2100 UDP"]
            JS["JointSpace poller\n(experimental, no port)"]
            Engine["Entertainment Engine\nframe parser · throttle · coalesce"]
        end
        ZHA["ZHA"]
    end

    Lights["💡 Zigbee lights"]

    TV -->|"mDNS discovery + pairing"| API
    TV -->|"HueStream frames @ 25 fps"| DTLS
    DTLS --> Engine
    TV -.->|"Ambilight colours, polled @ 4 Hz\n(JointSpace: instead of the bridge, per entry)"| JS
    JS -.-> Engine
    Engine -->|"light.turn_on · adaptive rate"| ZHA
    ZHA -->|Zigbee| Lights
```

The integration:

1. Advertises a Hue Bridge via mDNS (`_hue._tcp.local`), and optionally via SSDP for TVs that only look there
2. Serves the Hue v1 REST API for pairing and configuration — on its own port-80 server, or
   through Home Assistant's web server when HA itself listens on port 80 (HA 2026.8+)
3. Accepts DTLS-PSK connections for real-time colour streaming
4. Parses HueStream frames (v1 XY and RGB, v2 RGB)
5. Dispatches colour updates to HA lights via an adaptive drain loop that matches Zigbee throughput
6. Also follows the TV's "classic" per-light commands (no streaming), at the same Zigbee-safe pace
7. Or, for Philips TVs without the Ambilight+hue menu, polls the TV's own JointSpace API for its
   Ambilight colours instead of emulating a bridge, and feeds them to the same engine
   ([experimental](#philips-tvs-without-ambilighthue-experimental))

The DTLS server is a separate package, [`dtls-psk`](https://github.com/83noit/dtls-psk)
([PyPI](https://pypi.org/project/dtls-psk/)). Home Assistant
installs it together with the integration; it runs on the host's OpenSSL 3 (`libssl`), which
Home Assistant OS and the official container image include.

## Features

- **Zero-config pairing** — config flow walks you through light selection and TV pairing
- **Adaptive rate control** — round-robin drain loop with per-light coalescing ensures the Zigbee radio is never overloaded
- **Dynamic transitions** — fade duration automatically matches the update interval for smooth colour changes, and is short for cuts
- **State snapshot/restore** — the lights a session changed return to their previous state when it ends
- **Your switch wins** — a light switched off during a session, by hand or by an automation, stays off until it is switched on again or the next session starts
- **Watchdog** — auto-stops if the TV disconnects or stops sending frames
- **Classic mode fallback** — if the TV drives lights over plain REST instead of streaming, they still follow
- **No port juggling on HA 2026.8+** — when Home Assistant listens on port 80 the Hue API rides on HA's own web server
- **Resilient** — options apply without a restart, unavailable lights are skipped, bind failures are reported cleanly
- **Test lights** — a button that shows which light is which, and on the JointSpace source whether each sits where you said
- **Diagnostics** — downloadable diagnostics (credentials and addresses redacted, latest events listed) and a bridge device grouping the entities
- **Pause / release** — services your automations call to coordinate Zigbee airtime, or a lighting sweep, with the bridge
- **JointSpace source (experimental)** — for Philips TVs without the Ambilight+hue menu, Home Assistant polls the TV's Ambilight colours itself; no bridge emulation, no ports ([details](#philips-tvs-without-ambilighthue-experimental))

## Pause, resume, release

Three services let your own automations coordinate with the bridge instead of fighting it
for the Zigbee radio:

- **`hue_entertainment.pause`** — a courtesy gap: drop the bridge's effect on its lights for a few
  seconds (max 30), then carry on. The session is untouched.
- **`hue_entertainment.resume`** — end a pause early.
- **`hue_entertainment.release`** — an intent change, e.g. a bedtime sweep that wants the lights
  off and *staying* off: forgets the pre-session state so nothing relights the room (a restore
  already under way after a session that just ended is called off too), asks the TV to stop, and forces a clean teardown if it doesn't within the grace period. An optional
  `settle_seconds` blocks the call briefly before returning, for a caller whose own sweep runs
  immediately after.

```yaml
- action: hue_entertainment.release
  data:
    seconds: 3
- action: light.turn_off
  target:
    area_id: living_room
```

Two entities under the bridge device show what's going on: **Ambilight active** (is the bridge
driving the lights right now: off when no session is running, and also while paused or
releasing) and a diagnostic **Status** sensor (`idle` / `streaming` / `classic` / `paused` /
`releasing`). Full contract, examples and edge cases:
[docs/pause-release.md](docs/pause-release.md). With the JointSpace source, `release` cannot ask
the TV to stop, so the integration holds back until the session would have ended anyway; see
[docs/jointspace.md](docs/jointspace.md#pause-and-release).

## Philips TVs without Ambilight+hue (experimental)

Some recent Philips TVs (the OLED909 is the reported case) have no Ambilight+hue menu
and cannot pair with any Hue bridge. For those, the integration has a second, **experimental**
colour source: instead of waiting for the TV to stream, Home Assistant asks the TV for its
Ambilight colours 4 times per second over the TV's JointSpace API and drives the same lights with
them. Choose it when adding the integration, enter the TV's address and the PIN it shows, and tell
it in which direction each light sits. It needs no port on the Home Assistant host.

It is untested on a real TV. Setup, behaviour, limits and what to report from a
first test: [docs/jointspace.md](docs/jointspace.md).

## Requirements

- Home Assistant 2024.11+
- [ZHA](https://www.home-assistant.io/integrations/zha/) with colour-capable Zigbee lights
- A Philips TV with Ambilight (or any device that speaks the Hue Entertainment API)
- Port 80 (TCP) and port 2100 (UDP) reachable on the HA host from the TV — the TV hardcodes both
  (not needed for the [experimental JointSpace source](docs/jointspace.md))

## Installation

### HACS (recommended)

1. Open HACS and go to **Integrations**
2. Search for **Hue Entertainment Bridge** and install
3. Restart Home Assistant

### Manual

1. Copy `custom_components/hue_entertainment/` into your HA config directory
2. Restart Home Assistant (it installs the integration's Python requirements, `dtls-psk` among
   them, the first time the integration is set up)

## Setup

1. Go to **Settings > Devices & Services > Add Integration**
2. Search for **Hue Entertainment Bridge**
3. Select the Zigbee lights to include in the entertainment area (leave the colour source on its
   default unless your TV has no Ambilight+hue menu — see [above](#philips-tvs-without-ambilighthue-experimental))
4. If your Philips TV dates from about 2019 to 2021 (Saphi), turn on **Announce over SSDP too**: such
   TVs are reported to ignore mDNS
5. The pairing wizard starts a 60-second window — trigger a Hue bridge search on your TV
6. Once paired, the integration is ready

The **Test lights** button on the device page colours the lights for 10 seconds, then puts them
back. The colours run from red for the first light you selected, through green, to blue for the
last: the order in which the bridge announces them to the TV. With the JointSpace source they show
each light's [position](docs/jointspace.md#checking-the-directions) instead. The button works while
the TV is not driving the lights.

## Configuration

Open **Configure** on the integration card to:

- **Change lights** — update which entities are in the entertainment area
- **Pair TV** — open a new 60-second pairing window
- **Bind IP address** — bind the bridge to a specific IP address (see [Port conflicts](#port-conflicts) below)
- **Hue API server** — *Automatic* (default), *Standalone server on port 80*, or *Home Assistant's
  web server*; see [Port conflicts](#port-conflicts) for when each applies
- **Announce over SSDP too** — for Philips TVs that don't find the bridge via mDNS (off by default)

Changes apply immediately — no restart needed. **Download diagnostics** on the same card gives a
redacted snapshot (paired clients, engine counters, options, the latest events) to attach to bug reports.

## Port conflicts

The TV hardcodes port 80 (HTTP) and 2100 (DTLS). On **HA 2026.8+ with the frontend on port 80**
the Hue API is served through Home Assistant's own web server and there is no conflict — nothing
to configure. Otherwise the integration runs its own server on port 80; if something else
(Traefik, Nginx, Pi-hole) already owns it, bind the bridge to a secondary IP address or redirect
the TV's traffic with iptables. Both are walked through in
[docs/port-conflicts.md](docs/port-conflicts.md).

## Network requirements

- The TV must reach the HA host on **port 80 (TCP)** and **port 2100 (UDP)**
- If the TV and HA are on different VLANs, **mDNS relay** must be enabled (e.g. Avahi, Unifi mDNS, or a multicast relay) — without it, the TV cannot discover the bridge. With SSDP turned on, the relay must pass its multicast too (239.255.255.250, UDP 1900)
- The TV ignores the port advertised by mDNS and always connects to port 80; only the IP address from mDNS is used
- The bridge only answers direct requests from local (non-public) addresses: don't forward its ports from the internet or put it behind a reverse proxy — Hue clients never need either

## How the adaptive drain loop works

Zigbee radios handle one command per light at a time (~150–200 ms round-trip). At 25 fps input with 4 lights, naive dispatch creates a backlog that grows without bound.

Instead, each incoming frame writes its colour into a per-light slot (newest wins, older frames discarded). A background loop round-robins through the lights, sending one `light.turn_on` call at a time. The transition duration is set dynamically to match the measured inter-update interval, so lights fade smoothly rather than stepping. On a cut the fade is short, so the lights change with the picture.

The loop waits up to 2 seconds for a light to answer, then moves on to the others; the slow light gets its latest colour once it responds. Failed commands are retried, 1 second later at first and up to 30 seconds apart.

With 4 lights on a typical Zigbee coordinator, expect ~5–6 commands/second (~1.5 updates/light/second) with continuous smooth fading.

This pacing only covers the bridge's own traffic — it has no visibility into commands your other automations send to the same lights or the same Zigbee mesh at the same time, and a scene, a sweep or an OTA update competing for that airtime can cause the same kind of lag or a missed command on either side. `pause` and `release` (see [Pause, resume, release](#pause-resume-release) above) exist for exactly this: calling one before your own automation touches these lights is how it steps out of the way instead of contending for the radio. Full contract and edge cases: [docs/pause-release.md](docs/pause-release.md).

## Tested with

- Philips 55OLED806/12 (Ambilight, v1 XY frames at 25 fps)
- Home Assistant OS 2026.8 to 2026.12 with the frontend on port 80 (Hue API on HA's server) and on 8123 (standalone)
- SLZB-06Mg24 Zigbee coordinator (TCP, via ZHA)
- Various Zigbee colour bulbs

## Troubleshooting

**TV doesn't find the bridge**
- If the integration card says *Failed to set up* / *Retrying*, port 80 (TCP) or port 2100 (UDP)
  is taken on the HA host; the reason shown on the card and in the log (`Cannot bind Hue bridge
  ports`) names both and the error. For port 80 see [Port conflicts](#port-conflicts).
  `curl http://<HA_IP>/api/nouser/config` must return the bridge JSON.
- If the card says *Failed to set up* with a message about OpenSSL 3 (`libssl`), the host has no
  OpenSSL 3 library that the DTLS server can load. That does not happen on Home Assistant OS or
  the official container image.
- Verify mDNS works across VLANs if the TV is on a separate network segment
- Check HA logs for mDNS registration errors
- On a Philips TV of about 2019 to 2021, turn on **Announce over SSDP too** under **Configure**

**TV says the bulbs are connected but they barely follow, or lag a lot**
- The TV has fallen into "classic" mode (per-light REST commands, ~4 updates/s shared by all bulbs,
  no DTLS stream). This happens when the bridge disappears while the TV is on — e.g. an HA restart.
  Toggling Ambilight+hue does not fix it; **restart the TV** and it will stream again (allow 2–3
  minutes for it to rediscover the bridge).

**Lights don't change colour**
- Confirm the selected lights are ZHA colour-capable entities (`color_mode: xy` or `hs`)
- Check port 2100 (UDP) is reachable from the TV: `nc -u <HA_IP> 2100`
- Look for `DTLS handshake with <TV address> failed: …` warnings in the log (logger
  `dtls_psk`). The TV reached port 2100 but was not let in: typically it is still using
  a pairing the bridge no longer knows (remove the bridge on the TV and pair again). A handshake
  is given up after 5 seconds; repeated failures are reported at most once every 10 seconds.
- Enable debug logging. The DTLS server is the [`dtls-psk`](https://github.com/83noit/dtls-psk)
  package and logs under its own name, so list both:
  ```yaml
  logger:
    logs:
      custom_components.hue_entertainment: debug
      dtls_psk: debug
  ```

**Colours are behind / out of sync**
- This is normal for Zigbee — the adaptive drain loop minimises lag but Zigbee throughput is the hard limit (~1.5 updates/light/second with 4 lights)
- Reducing the number of lights in the entertainment area increases the per-light update rate

## License

MIT
