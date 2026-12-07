# Pause, resume, release

The bridge writes to real Zigbee lights, which means it shares a radio with —
and can collide with — anything else that also controls those lights: a
script sweeping a room's lights off, a firmware update on a nearby device,
anything sending a burst of commands. Three services let another automation
coordinate with the bridge instead of fighting it.

| Service | Use it for | Effect on the running session |
|---|---|---|
| `hue_entertainment.pause` | a brief courtesy gap (radio airtime) | none — frames keep arriving, they're just not applied |
| `hue_entertainment.resume` | ending a pause early | none |
| `hue_entertainment.release` | an intent change (a lighting sweep) | asks the TV to stop; forces a clean teardown if it doesn't |

All three act on every loaded bridge (in practice, the one). They raise a
`ServiceValidationError` if the integration is not loaded, so a calling
automation sees an error rather than a silent no-op.

With the experimental JointSpace source there is no TV to ask: `release`
holds the integration back until the session would have ended anyway (60
seconds of black, or 10 seconds without an answer from the TV). See
[jointspace.md](jointspace.md#pause-and-release).

## Example: a house-off sweep that stays off

```yaml
alias: Bedtime — everything off
sequence:
  - action: hue_entertainment.release
    data:
      seconds: 3          # give the TV a moment to stop the stream on its own
  - action: light.turn_off
    target:
      area_id: living_room
    data:
      transition: 2
```

Without the `release`, the Ambilight session would relight the living room
on its next frame, and — when the TV eventually stops — the bridge would
"restore" the lights to the state they had *before* the stream started
(on, most likely).

If your sweep runs immediately after `release` (as above) and you're still
seeing an occasional light not take the off command, add `settle_seconds`:

```yaml
- action: hue_entertainment.release
  data:
    seconds: 3
    settle_seconds: 1        # block here briefly before the sweep below runs
- action: light.turn_off
  target:
    area_id: living_room
    transition: 2
```

See "`settle_seconds` — waiting out an in-flight command" below for what
this closes and what it doesn't.

For an automation that only needs the radio quiet for a moment (a scene
across many bulbs, an OTA update), use `pause` instead:

```yaml
  - action: hue_entertainment.pause
    data:
      seconds: 4
  - action: scene.turn_on
    target:
      entity_id: scene.kitchen_cooking
```

## `hue_entertainment.pause` — a courtesy gap

Suppresses the bridge's effect on its lights for `seconds` (default, or
`seconds: 0`, is a couple of seconds; capped at 30 s), then resumes
automatically. Nothing about what these lights should look like has changed
— the session, if any, is left completely alone underneath: frames or
classic-mode commands keep arriving and keep being counted, they're just not
applied. A DTLS handshake or classic command is never blocked by a pause;
only its *effect* on the lights is dropped — including a command a frame
queued a moment before the call: pausing (or releasing) discards anything
already queued but not yet sent, not just new arrivals. Without that, a
command queued an instant earlier would still reach the light during the
"paused" window.

## `hue_entertainment.resume` — end a pause early

Cancels an in-progress pause immediately, before its timer would have. No
effect if nothing is paused, or if a release is already in progress (release
has no early-cancel counterpart of its own — see below).

## `hue_entertainment.release` — an intent change

For when what these lights *should* be doing has actually changed — the
canonical case is a bedtime or arm-away sweep that wants these lights to
switch off and *stay* off. Release:

1. **Discards the pending restore target immediately.** Whatever the caller
   sets next is now correct — there is nothing to restore back to, so the
   session ending later won't relight the room. That holds for a session
   that has *just* ended, too: a restore already on its way to the lights
   is called off (lights it has already reached keep what they got; the
   rest are left alone), and a `release` that lands after the session
   ended but before its restore began prevents that restore altogether.
2. **Drops frame/command effects immediately**, same as pause — including
   anything already queued but not yet sent, so a live stream can't undo the
   sweep a fraction of a second later.
3. **Flips the bridge's `stream.active` flag to `false`**, so a well-behaved
   TV notices on its next check and disconnects on its own — an ordinary,
   clean teardown.
4. **If the TV doesn't comply within `seconds`** (default/`0` → a couple of
   seconds, capped at 30 s), forces the same teardown anyway: the
   *existing* dead-stream watchdog tears the session down through the
   normal path on its next check. The worst-case wait is bounded at
   `seconds` + the watchdog's check interval (2 s), never indefinite.

A new session starting while a release is still pending (the TV reconnects)
*is* the release resolving — treated as the old session ending and a fresh
one beginning, with a fresh snapshot, not as "already active".

**The TV does not start again by itself after a release.** Observed on a
Philips Ambilight TV on 2026-12-07 (other models or firmware may differ):
once the bridge had ended the session, the TV did not notice. It kept
Ambilight+Hue switched on and went on asking the bridge for its lights every
few seconds, without streaming. A new session only started after
Ambilight+Hue was switched off and on again at the TV. So after a `release`,
expect the lights to stay out of the TV's hands until someone does that.

**Classic mode** (the TV drives the bulbs over plain REST, no stream) has no
session to tear down, so the grace period is the whole guarantee: commands
are dropped for `seconds`, then the next one drives the lights again.

## `settle_seconds` — waiting out an in-flight command

`release` flushes anything already queued but not yet sent (step 2 above),
which closes the most common way a stream undoes a sweep a fraction of a
second later. It cannot close one narrower gap: a command that's already
*mid-send* — past the flush point, in the middle of its own Zigbee service
call — when `release` runs. That command was already on the wire before
your call landed; nothing can recall it.

`settle_seconds` (default `0`, off) is how you wait that gap out instead of
closing it. It's not a background timer like `seconds` — it's a real block
on the `hue_entertainment.release` call itself, applied *after* the release
has already taken effect (queued commands flushed, session marked
releasing, grace timer running). While your automation is paused there, any
command that was already in flight gets the time it needs to actually land
on the mesh, so it's done contending for the radio by the time your next
action — typically `light.turn_off` — runs.

Two things worth being clear-eyed about:

- It's a statistical mitigation, not a guarantee. A slow Zigbee hop can
  still occasionally outlast a short `settle_seconds`. Capped at 5 s (vs.
  `seconds`' 30 s) precisely because this blocks your automation — a longer
  wait trades a rare miss for guaranteed lag on every bedtime/away run,
  which is usually the worse trade.
- It only matters directly after a `release` whose caller is about to send
  its own commands to the *same* lights right away. A `release` with
  nothing else queued behind it, or one aimed at lights nothing else is
  about to command, gets nothing from a nonzero `settle_seconds` beyond a
  needless wait.

If you're chasing an unreliable light and a bit of `settle_seconds` alone
doesn't close it, the gap is probably elsewhere — e.g. a ZHA group multicast
command that reached the coordinator but not every member, which no amount
of waiting before you send it will fix (see your automation's own
retry/verify logic for that case).

## The contract between them

These are documented guarantees, not implementation happenstance — a caller
shouldn't need to know what else might be calling these services to reason
about the outcome:

- **`release` always wins over an in-flight `pause`.** An intent change
  supersedes a courtesy gap; letting the pause's own timer later re-enable
  things would silently undo the release.
- **`pause` is a no-op while a release is in progress.** Effects are already
  suppressed; a pause's later auto-expiry must not interfere with the
  release.
- **`resume` is a no-op while releasing**, and a no-op if nothing is paused.
  A release resolves via the TV stopping, or via its own grace-period
  timeout — never via a service call.
- **Calling `pause` again while already paused** resets the timer to a fresh
  `seconds` from the moment of the new call (last call wins).
- **Calling `release` again while already releasing** restarts its grace
  period the same way — safe for a caller that isn't sure an earlier call
  landed.
- **`release` always wins over a restore.** Whether the session is still
  running, is being torn down, or ended a moment ago and its restore is
  still in flight, nothing puts the pre-session state back after a
  `release`. Like any command already mid-send, a restore command already
  on the wire cannot be recalled — `settle_seconds` covers that gap too.

## Observability

Two entities under the bridge device:

- **`binary_sensor.hue_entertainment_bridge_ambilight_active`** answers one
  question only: is the bridge driving these lights *right now* — `on` for
  both a DTLS stream and classic mode, `off` while paused or releasing
  regardless of what's happening underneath. Use it in conditions such as
  "don't run the sunset scene while the TV owns the lights".
- **`sensor.hue_entertainment_bridge_status`** (diagnostic) says *why*: one
  of `idle` / `streaming` / `classic` / `paused` / `releasing`, with
  `paused_remaining_seconds`, `release_forcing` and `underlying_activity`
  attributes while a pause or release is in progress.

Entity IDs depend on your instance; look them up on the bridge device page.
