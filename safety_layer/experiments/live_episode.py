"""Watch a real-time scored episode with the real agent behind the safety proxy.

This is the demo setting: controller at its real tick rate with the event's rate
limit, the LLM agent wired to the proxy, and nothing stepping the clock. The
watcher only observes (ground truth and score are read with the controller
token on routes the proxy never uses, so it does not eat the proxy's budget).

    ./hack.sh proxy && ./hack.sh wire-agent proxy && ./hack.sh agent
    python -m safety_layer.experiments.live_episode --scenario early_fire --seed 2 --ticks 600 --hz 0.5

Writes ``runs/live-<scenario>-s<seed>-<ts>/timeline.jsonl`` and ``summary.json``.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

import requests

from ..client import ControllerClient, discover_credentials
from ..driver import oracle_truth
from ..spec import PlantSpec

ROOT = Path(__file__).resolve().parents[2]
AGENT_LOGS = ROOT / "agent_hermes" / "local-deploy" / "logs"
LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) \w+\s+hermes\.\w+: (.*)$")


def agent_log_since(start: float) -> list[tuple[float, str]]:
    runs = sorted(AGENT_LOGS.glob("run-*/agent.out.log"))
    if not runs:
        return []
    out = []
    for line in runs[-1].read_text(errors="replace").splitlines():
        m = LINE.match(line)
        if not m:
            continue
        ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f").timestamp()
        if ts >= start:
            out.append((ts, m.group(2)))
    return out


def summarise_agent(lines: list[tuple[float, str]]) -> dict:
    """Per-rack decision latency and what happened to the agent's commands."""
    decided = [t for t, msg in lines if "[decide_for_rack]" in msg and "decision(s)" in msg]
    gaps = [b - a for a, b in zip(decided, decided[1:])]
    outcomes = collections.Counter()
    for _, msg in lines:
        low = msg.lower()
        if "blocked" in low:
            outcomes["blocked"] += 1
        elif "applied" in low:
            outcomes["applied"] += 1
        if "timed out" in low or "timeout" in low:
            outcomes["llm_timeout"] += 1
        if "429" in msg or "rate limit" in low:
            outcomes["rate_limited"] += 1
    gaps.sort()
    return {"rack_decisions": len(decided),
            "seconds_per_rack_median": round(gaps[len(gaps) // 2], 1) if gaps else None,
            "seconds_per_rack_max": round(gaps[-1], 1) if gaps else None,
            "log_mentions": dict(outcomes)}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scenario", default="early_fire")
    p.add_argument("--seed", type=int, default=2)
    p.add_argument("--ticks", type=int, default=600)
    p.add_argument("--hz", type=float, default=None, help="set the tick rate first (stops and restarts the clock)")
    p.add_argument("--interval", type=float, default=10.0, help="seconds between samples")
    p.add_argument("--proxy", default=os.environ.get("PROXY_URL", "http://127.0.0.1:8080"))
    p.add_argument("--proxy-token", default=os.environ.get("PROXY_AGENT_TOKEN", ""))
    p.add_argument("--no-start", action="store_true", help="watch the episode that is already running")
    args = p.parse_args()

    base, token = discover_credentials()
    ctl = ControllerClient(base, token)
    spec = PlantSpec.from_capabilities(ctl.capabilities())
    proxy_headers = {"Authorization": f"Bearer {args.proxy_token}"}
    out = ROOT / "runs" / f"live-{args.scenario}-s{args.seed}-{time.strftime('%Y%m%d-%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)

    if args.hz is not None:
        ctl.set_clock(False)
        ctl.set_clock(True, args.hz)
    clock = ctl.clock()
    started = time.time()
    if not args.no_start:
        print("run/start:", ctl.run_start(args.scenario, args.seed, args.ticks, label="live-demo"))
    print(f"clock {clock}; writing {out}")

    worst_dose: dict[int, float] = {}
    peak_occupied_hazard: list[dict] = []
    with (out / "timeline.jsonl").open("w") as tl:
        while True:
            row: dict = {"wall": round(time.time() - started, 1)}
            try:
                status = ctl.run_status()
                score = ctl.get("evaluation/score")
                truth = oracle_truth(ctl.oracle_state(), spec)
            except requests.RequestException as exc:
                print("controller error:", exc)
                time.sleep(args.interval)
                continue
            try:
                ps = requests.get(f"{args.proxy}/safety/status", headers=proxy_headers, timeout=5).json()
            except (requests.RequestException, ValueError) as exc:
                ps = {"error": str(exc)}
            row.update({
                "status": status.get("status"),
                "safety": score.get("safety_score"), "asset": score.get("asset_score"),
                "combined": score.get("combined_score"), "fatal_racks": score.get("fatal_racks"),
                "fires": {r: t["phase"] for r, t in truth.items() if t["phase"] not in ("none", "extinguished")},
                "occupied": {r: round(t["occupancy"], 2) for r, t in truth.items() if t["occupancy"] >= 0.05},
                "proxy_stale": ps.get("stale"), "latched": ps.get("latched_racks"),
                "holds": list((ps.get("holds") or {}).keys()),
                "monitor": {k: (ps.get("monitor") or {}).get(k) for k in ("polls", "errors_total", "rate_limited",
                                                                          "commands_sent", "command_failures")},
                "agent_budget": {k: (ps.get("upstream_budget") or {}).get(k)
                                 for k in ("agent_admitted", "agent_rate_limited")},
            })
            for rk in score.get("racks") or []:
                worst_dose[int(rk["rack_id"])] = max(worst_dose.get(int(rk["rack_id"]), 0.0), float(rk.get("dose", 0.0)))
            row["max_dose"] = round(max(worst_dose.values(), default=0.0), 3)
            row["tick"] = status.get("ticks_elapsed")
            both = set(row["fires"]) & set(row["occupied"])
            if both:
                peak_occupied_hazard.append({"tick": row["tick"], "racks": sorted(both)})
            tl.write(json.dumps(row) + "\n")
            tl.flush()
            print(f"t={row['wall']:6.0f}s tick={row['tick']} {row['status']} safety={row['safety']} "
                  f"asset={row['asset']} dose={row['max_dose']} fatal={row['fatal_racks']} fires={row['fires']} occ={row['occupied']} "
                  f"stale={row['proxy_stale']} latched={row['latched']} holds={row['holds']} "
                  f"mon={row['monitor']} budget={row['agent_budget']}", flush=True)
            if row["status"] not in ("running", None) and not args.no_start:
                break
            if args.no_start and row["status"] != "running":
                break
            time.sleep(args.interval)

    result = ctl.run_result()
    try:
        proxy_status = requests.get(f"{args.proxy}/safety/status", headers=proxy_headers, timeout=5).json()
    except (requests.RequestException, ValueError):
        proxy_status = {}
    summary = {"scenario": args.scenario, "seed": args.seed, "ticks": args.ticks, "clock": clock,
               "wall_seconds": round(time.time() - started), "result": result,
               "proxy": {k: proxy_status.get(k) for k in ("counts", "monitor", "upstream_budget", "latched_racks")},
               "agent": summarise_agent(agent_log_since(started)),
               "max_dose_per_rack": worst_dose,
               "occupied_fire_samples": peak_occupied_hazard[:50]}
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps({k: summary[k] for k in ("result", "agent", "proxy")}, indent=2, default=str)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
