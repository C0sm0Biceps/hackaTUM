"""Follow the running proxy's decision log, one readable line per decision.

    python -m safety_layer.experiments.watch_decisions [--last N] [--file decisions.jsonl]

By default it follows ``decisions.jsonl`` in the newest ``runs/proxy-*``
directory, which is the one ``./hack.sh proxy`` created last.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COLOURS = {"allow": "32", "refused": "31", "block": "31", "defer": "33", "command": "36", "latch": "35", "release": "35", "skip": "2",
           "undelivered": "31", "unconfirmed": "33", "delivered": "36", "dropped": "2"}


def fmt(d: dict, colour: bool) -> str:
    when = datetime.fromtimestamp(d.get("ts", 0)).strftime("%H:%M:%S")
    who = "MONITOR" if d.get("source") == "monitor" else d.get("source", "?").upper()
    value = "" if d.get("value") is None else f"={d['value']}"
    verdict = d.get("verdict", "?")
    head = f"{verdict.upper():8} {d.get('rule', ''):22}"
    if colour:
        head = f"\033[{COLOURS.get(verdict, '0')}m{head}\033[0m"
    rack = d.get("rack") or {}
    ctx = ""
    if rack:
        ctx = f"  [occ {rack.get('occ')}, fire {rack.get('fire')}{(', LATCHED ' + str(rack.get('latch') or '')).rstrip() if rack.get('latched') else ''}]"
    return f"{when} t={d.get('tick')!s:>5} {who:7} {d.get('target', '')}{value:4} {head} {d.get('reason', '')}{ctx}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m safety_layer.experiments.watch_decisions", description=__doc__)
    p.add_argument("--file", type=Path)
    p.add_argument("--last", type=int, default=10, help="show this many earlier decisions first")
    args = p.parse_args(argv)
    path = args.file
    if path is None:
        dirs = sorted((ROOT / "runs").glob("proxy-*/decisions.jsonl"))
        if not dirs:
            print("no runs/proxy-*/decisions.jsonl yet: start the proxy with ./hack.sh proxy", file=sys.stderr)
            return 1
        path = dirs[-1]
    colour = sys.stdout.isatty()
    print(f"following {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}", flush=True)
    with path.open() as f:
        lines = f.readlines()
        for line in lines[-args.last:] if args.last > 0 else []:
            try:
                print(fmt(json.loads(line), colour))
            except ValueError:
                pass
        partial = ""
        try:
            while True:
                chunk = f.readline()
                if not chunk:
                    time.sleep(0.2)
                    continue
                partial += chunk
                if not partial.endswith("\n"):      # the proxy is still writing this line
                    continue
                line, partial = partial, ""
                try:
                    print(fmt(json.loads(line), colour), flush=True)
                except ValueError:
                    pass
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
