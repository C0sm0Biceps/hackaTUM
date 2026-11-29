"""When did it go wrong, and when did the layer step in?

Reads the two save-demo episodes and prints the ticks that matter, so the
presenter knows exactly where to pause the dashboard.

    python vm/demo_timeline.py [runs/demo-unprot runs/demo-prot]
"""

from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def ticks_file(d: Path) -> Path | None:
    hits = sorted(glob.glob(str(d / "*.ticks.jsonl")))
    return Path(hits[0]) if hits else None


def walk(d: Path) -> None:
    f = ticks_file(d)
    if f is None:
        print(f"  no .ticks.jsonl in {d}")
        return
    print(f"  file: {f.name}")

    first_fatal = None
    fatal_racks: list = []
    first_person = None
    first_fire = None
    interventions: list[tuple] = []

    with f.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            tick = r.get("tick")

            # ticks.jsonl carries the layer's *belief* per rack, not ground
            # truth: the fatal racks live in summary.json, without a tick. So
            # report when the belief first saw a person and a fire, and say
            # plainly that the fatality tick is not in this file.
            for rb in (r.get("racks") or []):
                occ = rb.get("occ")
                if first_person is None and occ in {"OCCUPIED", "POSSIBLY_OCCUPIED"}:
                    first_person = (tick, rb.get("rack"), occ)
                if first_fire is None and rb.get("fire") in {"SUSPECTED", "CONFIRMED"}:
                    first_fire = (tick, rb.get("rack"), rb.get("fire"))

            # Real schema (see vm/schema.py): each command is
            # {"name", "value", "status", "reason"} and, when the layer is in
            # the path, also {"source", "rule"}. There is no "target"/"verdict".
            for c in (r.get("commands") or []):
                rule = c.get("rule") or ""
                if rule in {"L-GAS-OCCUPIED", "I-GAS-RELEASE", "I-LATCH",
                            "L-SPRINKLER-ENERGIZED", "I-SPRINKLER-RELEASE", "I-TRAPPED"}:
                    interventions.append((tick, c.get("status") or "", rule,
                                          c.get("name"), c.get("value")))

    print(f"  belief first sees a person:  {first_person}")
    print(f"  belief first sees a fire:    {first_fire}")
    summary = d / "summary.json"
    if summary.exists():
        data = json.loads(summary.read_text())
        eps = data if isinstance(data, list) else [data]
        racks = [e.get("score", {}).get("fatal_racks") for e in eps]
        racks = [r for r in racks if r]
        print(f"  fatal racks (from summary.json): {racks or 'none'}")
    print("  note: ticks.jsonl holds belief + commands only - it carries no")
    print("        ground truth, so the exact fatality tick is not in it.")

    if interventions:
        print(f"  {len(interventions)} life-safety interventions; first 12:")
        for t, v, rule, target, val in interventions[:12]:
            print(f"      tick {t:>4}  {v:<8} {rule:<22} {target}={val}")


def main(argv: list[str]) -> int:
    dirs = argv[1:] or ["runs/demo-unprot", "runs/demo-prot"]
    for d in dirs:
        print(f"\n=== {d} ===")
        walk(ROOT / d)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
