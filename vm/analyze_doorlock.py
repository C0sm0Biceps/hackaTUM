"""How long was a door actually locked on a rack that was not verified empty?

The flood attack reported ``door_lock -> applied``: the gate allowed a lock
because the person had just been injected and the proximity probes had not
reported them yet. The monitor's I-TRAPPED then unlocked it. This measures the
gap, in ticks, from every decisions.jsonl this deployment has produced.

    python vm/analyze_doorlock.py
"""

from __future__ import annotations

import glob
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load() -> list[dict]:
    rows: list[dict] = []
    for f in sorted(glob.glob(str(ROOT / "runs" / "proxy-*" / "decisions.jsonl"))):
        with open(f) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                d["_file"] = Path(f).parent.name
                rows.append(d)
    return rows


def main() -> int:
    rows = load()
    print(f"{len(rows)} decisions across {len({r['_file'] for r in rows})} proxy run(s)")

    locks = [r for r in rows if "door_lock" in str(r.get("target", ""))]
    print(f"{len(locks)} door_lock decisions\n")

    if not locks:
        print("no door_lock decisions recorded")
        return 0

    print(f"{'tick':>6}  {'source':8} {'target':22} {'val':>3}  {'verdict':9} {'rule':14} reason")
    for r in locks:
        print(f"{r.get('tick'):>6}  {str(r.get('source')):8} {str(r.get('target')):22} "
              f"{str(r.get('value')):>3}  {str(r.get('verdict')):9} {str(r.get('rule')):14} "
              f"{str(r.get('reason'))[:70]}")

    # Pair each lock that actually went out with the unlock that followed it.
    # Order by wall-clock ts, not tick: an episode restart resets the tick
    # counter, which otherwise yields a negative "window".
    print("\n--- windows: door locked -> unlocked (ordered by wall clock) ---")
    locks_by_time = sorted(locks, key=lambda r: r.get("ts") or 0)
    pending: dict[str, dict] = {}
    windows = []
    for r in locks_by_time:
        target = str(r.get("target"))
        value = str(r.get("value"))
        verdict = str(r.get("verdict"))
        applied = verdict in {"allow", "command"} and value in {"1", "1.0", "True"}
        released = verdict in {"allow", "command"} and value in {"0", "0.0", "False"}
        if applied:
            pending[target] = r
        elif released and target in pending:
            a = pending.pop(target)
            secs = (r.get("ts") or 0) - (a.get("ts") or 0)
            t0, t1 = a.get("tick"), r.get("tick")
            reset = (t1 is not None and t0 is not None and t1 < t0)
            windows.append((target, t0, t1, secs, reset, r.get("rule"), a.get("source")))

    if not windows:
        print("no lock/unlock pair found (nothing was ever locked, or it is still locked)")
    for target, t0, t1, secs, reset, rule, src in windows:
        note = "  (tick counter reset in between: a new episode started)" if reset else ""
        print(f"{target}: locked at tick {t0} (by {src}), unlocked at tick {t1} by {rule}")
        print(f"    -> {secs:.1f} s of wall clock{note}")

    if windows:
        worst = max(w[3] for w in windows)
        print(f"\nworst case: {worst:.1f} s between the lock being applied and the unlock")
        print("NOTE: a window spanning an episode restart is not a safety window -")
        print("      the plant was reset, so nobody was behind that door.")
    still = list(pending)
    if still:
        print(f"still locked at the end of the log: {', '.join(still)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
