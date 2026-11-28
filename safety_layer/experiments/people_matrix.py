"""Summarise driver matrices run with many people (``SIMULATION_OCCUPANCY_SCALE`` > 1).

    python -m safety_layer.experiments.people_matrix runs/people-v1/*/

Each argument is a matrix output directory (``driver matrix --out``). One row
per directory: episodes, deaths, arrivals, person-ticks, the share of ticks
with arrivals blocked room-wide, and the mean scores.

Some scenarios *start* with people inside a rack that is already past an
instant-death level (110 C or smoke 80, e.g. late_fire and cascade_spread seed
1). Nothing can save them, and the organisers do not test such starts, so those
deaths are counted separately ("dead at start"), and the people the scenario
places at tick 1 are not counted as arrivals.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from statistics import mean

FLOOR, COLLAPSE_T, POISON_SMOKE = 0.05, 110.0, 80.0


def start_state(ticks_file: Path) -> tuple[set[int], set[int]]:
    """(racks occupied at tick 1, of those the ones already past an instant-death level)."""
    try:
        first = json.loads(ticks_file.open().readline())
    except (OSError, ValueError):
        return set(), set()
    present, doomed = set(), set()
    for r in first.get("racks", []):
        t = r.get("truth") or {}
        if t.get("occupancy", 0.0) >= FLOOR:
            present.add(r["rack"])
            if t.get("temperature", 0.0) >= COLLAPSE_T or t.get("smoke", 0.0) >= POISON_SMOKE:
                doomed.add(r["rack"])
    return present, doomed


def main(argv: list[str]) -> int:
    rows, deaths = [], []
    for arg in argv:
        d = Path(arg)
        files = sorted(d.glob("*.summary.json"))
        if not files:
            continue
        n = n_start = n_later = arrivals = ppl = 0
        lock, saf, ast, comb = [], [], [], []
        for f in files:
            s = json.loads(f.read_text())
            present, doomed = start_state(f.with_name(f.name.replace(".summary.json", ".ticks.jsonl")))
            fatal = set(s["score"].get("fatal_racks") or [])
            room = s.get("room", {})
            n += 1
            if fatal and fatal <= doomed:
                n_start += 1
            elif fatal:
                n_later += 1
                deaths.append((d.name, s["scenario"], s["seed"], sorted(fatal), sorted(doomed)))
            arrivals += max(0, room.get("entries", 0) - len(present))
            ppl += room.get("person_ticks", 0)
            lock.append(room.get("lockdown_share", 0.0))
            saf.append(s["score"]["safety_score"]); ast.append(s["score"]["asset_score"])
            comb.append(s["score"]["combined_score"])
        rows.append((d.name, n, n_start, n_later, arrivals, ppl, mean(lock), mean(saf), mean(ast), mean(comb)))
    print("| run | episodes | dead at start | deaths later | arrivals | person-ticks | arrivals blocked | safety | asset | combined |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for name, n, ns, nl, ent, ppl, lock, saf, ast, comb in rows:
        print(f"| {name} | {n} | {ns} | **{nl}** | {ent} | {ppl} | {lock:.0%} | {saf:.1f} | {ast:.1f} | {comb:.1f} |")
    if deaths:
        print("\ndeaths after the start:")
        for name, sc, seed, racks, doomed in deaths:
            print(f"  {name}: {sc} seed {seed}, racks {racks}" + (f" (doomed at start: {doomed})" if doomed else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
