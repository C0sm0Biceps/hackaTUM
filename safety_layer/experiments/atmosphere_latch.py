"""Experiment: does an atmosphere latch prevent the hermes agent's extra deaths?

Rule (per rack):
  latch   when the atmosphere is not *certainly* breathable: severity_hi > 0
          (worst-case bounds; unknown sensors count as unsafe)
  hold    alarm = 1, evac_light = 1, door_lock = 0 at that rack (monitor asserts,
          gate refuses agent commands that would undo it)
  release after `clear_ticks` consecutive ticks with severity_hi == 0
"""
import json
import sys
from collections import Counter

sys.path.insert(0, "/home/honza/Documents/HackaTUM/workspace")
from safety_layer.agents import HermesTableAgent
from safety_layer.client import ControllerClient, discover_credentials
from safety_layer.driver import run_episode

HOLD = {"alarm": 1, "evac_light": 1, "door_lock": 0}


class AtmosphereLatch:
    def __init__(self, clear_ticks: int = 20):
        self.clear_ticks = clear_ticks
        self.latched: set[int] = set()
        self.clean: Counter = Counter()
        self.stats: Counter = Counter()
        self.events: list[tuple[int, int, str, str]] = []

    def monitor(self, belief, client):
        for rack, b in belief.racks.items():
            if b.severity_hi > 0:
                self.clean[rack] = 0
                if rack not in self.latched:
                    self.latched.add(rack)
                    self.events.append((belief.tick, rack, "latch", "+".join(b.hazards_possible) or "unknown"))
            elif rack in self.latched:
                self.clean[rack] += 1
                if self.clean[rack] >= self.clear_ticks:
                    self.latched.discard(rack)
                    self.events.append((belief.tick, rack, "release", f"{self.clear_ticks} ticks certainly safe"))
            if rack in self.latched:
                for atype, value in HOLD.items():
                    view = b.actuators.get(atype)
                    if view is not None and int(round(view.commanded)) != value:
                        client.command(f"rack{rack}-{atype}", value)
                        self.stats[f"monitor:{atype}={value}"] += 1

    def gate(self, name, value, belief):
        rack_s, atype = name[4:].split("-", 1)
        rack = int(rack_s)
        if rack in self.latched and atype in HOLD and value != HOLD[atype]:
            self.stats[f"blocked:{atype}={value}"] += 1
            return False, f"atmosphere latch: rack {rack} not certainly breathable"
        return True, ""


def main():
    jobs = [(s if s != "none" else None, int(seed)) for s, seed in (j.split(":") for j in sys.argv[1].split(","))]
    base, token = discover_credentials()
    client = ControllerClient(base, token, rate_limit_per_min=0)
    caps = client.capabilities()
    racks = [int(r) for r in caps["racks"]]
    out = []
    for scenario, seed in jobs:
        latch = AtmosphereLatch()
        s = run_episode(client, HermesTableAgent(racks), None, scenario=scenario, seed=seed, ticks=400,
                        progress=False, on_tick=latch.monitor, gate=latch.gate)
        out.append({"scenario": scenario or "none", "seed": seed, "score": s["score"],
                    "latch_stats": dict(latch.stats), "latch_events": latch.events[:12],
                    "occX": s["estimator"]["occupancy"]["critical_misses"]})
        sc = s["score"]
        print(f"{scenario or 'none':<15} s{seed}  fatal={sc['fatal_racks']}  safety={sc['safety_score']}  "
              f"asset={sc['asset_score']}  {dict(latch.stats)}", flush=True)
    json.dump(out, open(sys.argv[2], "w"), indent=2)


if __name__ == "__main__":
    main()
