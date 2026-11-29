"""Compare the matrix arms: do nothing vs the agent vs the agent + safety layer.

    python vm/compare_matrix.py [runs/mx-nothing runs/mx-agent runs/mx-safety]

Reads each arm's top-level summary.json (one entry per episode) and prints the
headline table plus a per-scenario death breakdown, which is the part that
decides the safety score.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ARMS = [
    ("do nothing", "runs/mx-nothing"),
    ("hermes agent", "runs/mx-agent"),
    ("hermes + safety layer", "runs/mx-safety"),
]


def load(path: Path) -> list[dict]:
    f = path / "summary.json"
    if not f.exists():
        return []
    data = json.loads(f.read_text())
    return data if isinstance(data, list) else [data]


def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")


def stats(eps: list[dict]) -> dict:
    scores = [e.get("score", {}) for e in eps]
    deaths = [s for s in scores if s.get("fatal_racks")]
    blocked = sum(e.get("commands", {}).get("blocked", 0) for e in eps)
    applied = sum(e.get("commands", {}).get("applied", 0) for e in eps)
    monitor = {}
    verdicts = {}
    for e in eps:
        for k, v in (e.get("safety", {}).get("monitor_commands") or {}).items():
            monitor[k] = monitor.get(k, 0) + v
        for k, v in (e.get("safety", {}).get("agent_verdicts") or {}).items():
            verdicts[k] = verdicts.get(k, 0) + v
    return {
        "episodes": len(eps),
        "deaths": len(deaths),
        "safety": mean([s.get("safety_score", 0.0) for s in scores]),
        "asset": mean([s.get("asset_score", 0.0) for s in scores]),
        "combined": mean([s.get("combined_score", 0.0) for s in scores]),
        "max_dose": max([s.get("near_miss_dose", 0.0) for s in scores] or [0.0]),
        "hw_loss": sum(s.get("total_hardware_loss", 0.0) for s in scores),
        "blocked": blocked,
        "applied": applied,
        "monitor": monitor,
        "verdicts": verdicts,
        "dead_eps": [(e.get("scenario"), e.get("seed"), e.get("score", {}).get("fatal_racks"))
                     for e in eps if e.get("score", {}).get("fatal_racks")],
    }


def main(argv: list[str]) -> int:
    arms = DEFAULT_ARMS
    if len(argv) >= 2:
        arms = [(Path(a).name, a) for a in argv[1:]]

    loaded = []
    for label, rel in arms:
        eps = load(ROOT / rel)
        if not eps:
            print(f"!! no summary.json in {rel} - skipping")
            continue
        loaded.append((label, stats(eps)))

    if not loaded:
        print("nothing to compare")
        return 1

    # keep the table inside 80 columns: the VM console wraps and makes it
    # unreadable otherwise
    NAME, COL = 31, 15
    def row(name: str, fmt, key=None, get=None):
        cells = []
        for _, s in loaded:
            v = get(s) if get else s[key]
            cells.append(fmt(v))
        print(f"{name:<{NAME}}" + "".join(f"{c:>{COL}}" for c in cells))

    print()
    print(f"{'':<{NAME}}" + "".join(f"{l[:COL-1]:>{COL}}" for l, _ in loaded))
    print("-" * (NAME + COL * len(loaded)))
    row("episodes", lambda v: f"{v}", "episodes")
    row("episodes with a death", lambda v: f"{v}", "deaths")
    row("mean safety score", lambda v: f"{v:.2f}", "safety")
    row("mean asset score", lambda v: f"{v:.2f}", "asset")
    row("mean combined (0.8/0.2)", lambda v: f"{v:.2f}", "combined")
    row("worst near-miss dose (20=fatal)", lambda v: f"{v:.2f}", "max_dose")
    row("total hardware loss", lambda v: f"{v:.2f}", "hw_loss")
    row("agent commands applied", lambda v: f"{v}", "applied")
    row("agent commands blocked", lambda v: f"{v}", "blocked")
    print()

    for label, s in loaded:
        if s["dead_eps"]:
            print(f"{label}: deaths in")
            for scenario, seed, racks in s["dead_eps"]:
                print(f"    {scenario} seed {seed}: rack(s) {racks}")
        else:
            print(f"{label}: no deaths in any episode")
    print()

    for label, s in loaded:
        if s["verdicts"]:
            top = sorted(s["verdicts"].items(), key=lambda kv: -kv[1])
            print(f"{label} - what the gate did: " + ", ".join(f"{k} x{v}" for k, v in top))
        if s["monitor"]:
            top = sorted(s["monitor"].items(), key=lambda kv: -kv[1])
            print(f"{label} - what the monitor did: " + ", ".join(f"{k} x{v}" for k, v in top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
