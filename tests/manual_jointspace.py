"""Manual JointSpace check: ask a real Philips TV for its Ambilight colours.

Runs the integration's own client against a TV, with no Home Assistant, and
prints what a first hardware test needs to know: how the TV answers, its
Ambilight layout, which pixels each light would follow, a series of colour
samples with the time each call took, and whether the colours are all zero.

Usage (inside `nix develop`, from the repo root, with the test venv):

    env -u PYTHONPATH .venv/bin/python tests/manual_jointspace.py TV_ADDRESS
        [--username ID --password KEY]   credentials from an earlier run
        [--http]                         plain HTTP on :1925, no credentials
        [--rate 4] [--samples 40]        polls per second, number of polls
        [--positions auto,270,90]        one per light: auto or degrees
        [--stress]                       raise the rate step by step
        [-v]                             log every request and response

Without credentials, a TV that wants pairing shows a PIN; type it when asked.
The credentials are then printed so later runs can skip pairing.

The credentials (device id and key) let anyone on your network control the
TV. Remove them from whatever you post: the "For later runs" line, and any
--username/--password you typed. The -v log masks them, the PIN and the
pairing signature.

The ports are the TV's fixed ones (HTTPS 1926, HTTP 1925).
Not collected by pytest.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import logging
import re
import statistics
import sys
import time
import types
from pathlib import Path

_BASE = Path(__file__).resolve().parent.parent / "custom_components" / "hue_entertainment"

# Load the integration's modules without its package __init__
_pkg = types.ModuleType("hue_entertainment")
_pkg.__path__ = [str(_BASE)]  # type: ignore[attr-defined]
sys.modules["hue_entertainment"] = _pkg


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"hue_entertainment.{name}", _BASE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[spec.name] = mod  # type: ignore[union-attr]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_load("const")
_load("entertainment")
js = _load("jointspace")

STRESS_RATES = (2, 4, 6, 8, 10, 15, 20, 30)  # polls per second
STRESS_SECONDS = 5.0


_SECRET_FIELD = re.compile(
    r"""(['"](?:auth_key|auth_signature|pin|id)['"]\s*:\s*)(['"])[^'"]*\2""", re.IGNORECASE
)


class _MaskSecrets(logging.Filter):
    """Mask pairing secrets in log lines (the library logs pairing bodies in full)."""

    def __init__(self) -> None:
        super().__init__()
        self.values: set[str] = set()  # credentials known so far

    def filter(self, record: logging.LogRecord) -> bool:
        text = _SECRET_FIELD.sub(r"\1'***'", record.getMessage())
        for value in self.values:
            text = text.replace(value, "***")
        record.msg, record.args = text, ()
        return True


_mask = _MaskSecrets()


def _colours(pixels: dict) -> str:
    return js._describe(pixels)


async def _pair(client) -> None:
    print("The TV wants pairing. Asking it to show a PIN...")
    state = await client.pair_request()
    while True:
        pin = (await asyncio.to_thread(input, "PIN shown on the TV: ")).strip()
        try:
            username, password = await client.pair_grant(state, pin)
        except js.TVError as err:
            print(f"  refused ({type(err).__name__}: {err}); asking for a new PIN")
            state = await client.pair_request()
            continue
        _mask.values.update((username, password))
        print(f"Paired. For later runs: --username {username} --password {password}")
        print("  ^ SECRET: these control the TV. Remove this line before sharing the output.")
        return


async def _sample(client, topology) -> tuple[dict, float]:
    started = time.monotonic()
    pixels = await client.measured(topology)
    return pixels, (time.monotonic() - started) * 1000


async def _series(client, topology, rate: float, count: int, quiet: bool = False) -> bool:
    """Poll `count` times at `rate` per second. Returns False at the first failure."""
    interval = 1.0 / rate
    latencies: list[float] = []
    zero = changes = 0
    previous = None
    for i in range(count):
        started = time.monotonic()
        try:
            pixels, ms = await _sample(client, topology)
        except js.TVError as err:
            print(f"  poll {i + 1}: FAILED {type(err).__name__}: {err}")
            return False
        latencies.append(ms)
        all_zero = js._is_zero(pixels)
        zero += all_zero
        if previous is not None and pixels != previous:
            changes += 1
        previous = pixels
        if not quiet:
            flag = "  ALL ZERO" if all_zero else ("  (black)" if js.is_black(pixels) else "")
            print(f"  poll {i + 1:3d}: {ms:6.0f} ms{flag}  {_colours(pixels)}")
        await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))
    print(
        f"  {count} polls at {rate:g}/s: latency min {min(latencies):.0f} / "
        f"median {statistics.median(latencies):.0f} / max {max(latencies):.0f} ms; "
        f"{changes} samples differed from the one before; {zero} all zero"
    )
    return True


async def _run(args: argparse.Namespace) -> int:
    client = js.JointSpaceClient(args.host, args.username, args.password)
    try:
        system = await client.system()
        features = system.get("featuring", {}).get("systemfeatures", {})
        print(f"TV: {system.get('name')!r}  API {system.get('api_version')}")
        print(f"  pairing_type={features.get('pairing_type')!r}")
        print(f"  secured_transport={features.get('secured_transport')!r}")
        print(
            f"  ambilight features: {system.get('featuring', {}).get('jsonfeatures', {}).get('ambilight')}"
        )
        if args.http:
            client.use_http()
            print("Forcing plain HTTP on :1925 (does the TV answer without credentials?)")
        elif client.needs_pairing and not args.username:
            await _pair(client)
        print(f"Transport: {'https :1926' if client.secured else 'http :1925'}")

        topology = await client.topology()
        print(f"Topology: {topology.as_dict()}")
        positions = args.positions.split(",")
        for index, (position, pixels) in enumerate(
            zip(positions, js.resolve_lights(topology, positions)), start=1
        ):
            names = ", ".join(f"{side}:{i}" for side, i in pixels)
            print(f"  light {index} ({position}) would follow: {names}")
        print("  (pixels count clockwise from 0 on each side, as seen from the sofa:")
        print(
            "   top left to right, right top to bottom, bottom right to left, left bottom to top)"
        )

        for source in ("measured", "processed"):
            try:
                pixels = js.parse_measured(await client.colours(source), topology)
            except (js.TVError, ValueError) as err:
                print(f"ambilight/{source}: FAILED {type(err).__name__}: {err}")
                continue
            note = "ALL ZERO" if js._is_zero(pixels) else "has colours"
            print(f"ambilight/{source}: {note}  {_colours(pixels)}")

        if args.stress:
            print(f"Stress: {STRESS_SECONDS:g} s per rate, stopping at the first failure")
            best = None
            for rate in STRESS_RATES:
                if not await _series(client, topology, rate, int(rate * STRESS_SECONDS), True):
                    print(f"  stopped at {rate}/s; last rate without a failure: {best}")
                    break
                best = rate
            else:
                print(f"  no failure up to {best}/s")
            return 0

        print(f"Sampling ambilight/measured at {args.rate:g}/s:")
        return 0 if await _series(client, topology, args.rate, args.samples) else 1
    except js.TVError as err:
        print(f"FAILED {type(err).__name__}: {err}")
        return 1
    finally:
        await client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("host", help="address of the TV")
    parser.add_argument("--username", help="device id from an earlier pairing")
    parser.add_argument("--password", help="key from an earlier pairing")
    parser.add_argument("--http", action="store_true", help="plain HTTP on :1925, as given")
    parser.add_argument("--rate", type=float, default=4.0, help="polls per second (default 4)")
    parser.add_argument("--samples", type=int, default=40, help="number of polls (default 40)")
    parser.add_argument(
        "--positions",
        default="auto,auto,auto",
        help="comma-separated, one per light: auto or degrees clockwise from above",
    )
    parser.add_argument("--stress", action="store_true", help="raise the rate until a failure")
    parser.add_argument("-v", "--verbose", action="store_true", help="log requests and responses")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(name)s %(message)s",
    )
    _mask.values.update(v for v in (args.username, args.password) if v)
    for handler in logging.getLogger().handlers:
        handler.addFilter(_mask)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
