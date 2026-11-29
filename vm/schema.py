"""Print the real shape of a driver ticks.jsonl record, so readers stop guessing."""
import glob
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

for d in ("runs/demo-unprot", "runs/demo-prot"):
    hits = sorted(glob.glob(str(ROOT / d / "*.ticks.jsonl")))
    if not hits:
        print(f"{d}: no ticks file")
        continue
    print(f"\n=== {d} / {Path(hits[0]).name}")
    with open(hits[0]) as fh:
        lines = fh.readlines()
    print(f"records: {len(lines)}")
    first = json.loads(lines[0])
    print("top-level keys:", sorted(first.keys()))
    for key in ("truth", "oracle", "score", "commands"):
        if key in first:
            v = first[key]
            if isinstance(v, dict):
                print(f"  {key} keys:", sorted(v.keys())[:14])
            elif isinstance(v, list) and v:
                print(f"  {key}[0]:", json.dumps(v[0])[:300])
            else:
                print(f"  {key}:", json.dumps(v)[:200])
    # find any record that mentions a fatality, whatever the key is called
    for i, line in enumerate(lines):
        if "fatal" in line:
            r = json.loads(line)
            flat = {k: v for k, v in r.items() if "fatal" in json.dumps({k: v})}
            print(f"  first record mentioning 'fatal' at index {i}, tick {r.get('tick')}:")
            print("   ", json.dumps(flat)[:400])
            break
    else:
        print("  no record mentions 'fatal'")
