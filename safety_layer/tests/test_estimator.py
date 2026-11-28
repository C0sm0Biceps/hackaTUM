"""Unit and property tests for the state estimator (no controller needed).

Run from the workspace root:  .venv/bin/python -m pytest -q safety_layer/tests
"""

from __future__ import annotations

import copy
import math
import random

import pytest

from safety_layer.estimator import FireLevel, Occupancy, PlantEstimator, predict_evacuation_ticks
from safety_layer.spec import POSITIONS, PlantSpec, assumptions_for_profile

RACKS = [1, 2, 3]
SENSORS = {
    # type: (range, resolution, detection_floor, response_seconds, baseline)
    "temperature": ((-20.0, 1200.0), 0.1, None, 3.0, 35.0),
    "smoke": ((0.0, 100.0), 0.1, 0.5, 2.0, 0.0),
    "oxygen": ((0.0, 22.0), 0.01, None, 3.0, 21.0),
    "proximity": ((0.0, 1.0), 0.01, 0.05, 0.2, 0.0),
    "humidity": ((0.0, 100.0), 0.1, None, 4.0, 45.0),
    "pressure": ((-200.0, 400.0), 0.1, None, 0.3, 5.0),
    "co2": ((300.0, 60000.0), 1.0, None, 3.0, 450.0),
    "gas_agent": ((0.0, 60.0), 0.05, 0.25, 2.0, 0.0),
    "airflow": ((0.0, 25.0), 0.01, None, 0.4, 2.0),
    "power": ((0.0, 30.0), 0.01, None, 0.3, 4.5),
}
ACTUATORS = ["gas_pump", "door_lock", "alarm", "evac_light", "hvac", "exhaust_fan", "sprinkler", "power_breaker"]


def make_spec() -> PlantSpec:
    caps = {
        "racks": RACKS,
        "sensor_types": {
            t: {"unit": "", "range": list(r), "alert_threshold": None,
                "measurement_model": {"resolution": res, "detection_floor": floor, "response_seconds": resp}}
            for t, (r, res, floor, resp, _) in SENSORS.items()
        },
        "hazard_thresholds": {
            "lethal_temperature": 60.0, "lethal_oxygen": 14.0, "lethal_gas_agent": 10.5, "lethal_smoke": 50.0,
            "lethal_co2": 40000.0, "collapse_temperature": 110.0, "poisoning_smoke": 80.0,
            "trapped_neighbor_smoke": 25.0, "human_presence": 0.6, "hardware_loss_temperature": 80.0,
        },
        "scoring": {"fatal_dose": 20.0, "presence_floor": 0.05, "trapped_multiplier": 2.0},
        "realism_profile": "realistic",
        "actuator_types": {a: {"risk": "x"} for a in ACTUATORS},
    }
    return PlantSpec.from_capabilities(caps)


SPEC = make_spec()
A = assumptions_for_profile("realistic")


class SimSensor:
    """Measurement chain of the simulator: dead time, first-order lag, bias, drift, noise."""

    def __init__(self, stype: str, rng: random.Random, initial: float):
        (lo, hi), self.res, self.floor, self.tau, _ = SENSORS[stype]
        self.lo, self.hi = lo, hi
        self.sigma = A.sigma(stype)
        self.dead = A.dead_time(stype)
        self.rng = rng
        self.bias = rng.uniform(-self.sigma * 0.5, self.sigma * 0.5)
        self.drift = 0.0
        self.response = initial
        self.history = [initial] * (self.dead + 1)

    def sample(self, truth: float) -> float:
        self.history.append(truth)
        delayed = self.history[-1 - self.dead]
        self.response += (delayed - self.response) * (1.0 - math.exp(-1.0 / self.tau))
        self.drift = max(-self.sigma, min(self.sigma, self.drift + self.rng.gauss(0.0, self.sigma * 0.003)))
        noisy = self.response + self.bias + self.drift + self.rng.gauss(0.0, self.sigma)
        if self.floor is not None and noisy < self.floor:
            noisy = 0.0
        return min(self.hi, max(self.lo, round(noisy / self.res) * self.res))


def payload(values: dict[str, float], tick: int, status: dict[str, str] | None = None) -> dict:
    status = status or {}
    quality = {}
    for name in values:
        st = status.get(name, "good")
        quality[name] = {"status": st, "sample_tick": tick if st == "good" else tick - 1, "age_seconds": 0}
    return {"readings": dict(values), "quality": quality}


def actuators(overrides: dict[str, float] | None = None) -> dict:
    overrides = overrides or {}
    details = {}
    for r in RACKS:
        for a in ACTUATORS:
            name = f"rack{r}-{a}"
            v = overrides.get(name, 0.0)
            details[name] = {"commanded": v, "effective": v, "faulted": False, "health": 1.0}
    return {"details": details}


NOISE = random.Random(12345)


def baseline_values() -> dict[str, float]:
    """Nominal readings with realistic noise (a perfectly constant value is a stuck sensor)."""
    values = {}
    for r in RACKS:
        for p in POSITIONS:
            for t, ((lo, hi), res, floor, _, base) in SENSORS.items():
                if floor is not None and base < floor:
                    values[SPEC.sensor_name(r, p, t)] = 0.0       # resting below the detection floor
                    continue
                v = base + NOISE.gauss(0.0, A.sigma(t))
                values[SPEC.sensor_name(r, p, t)] = min(hi, max(lo, round(v / res) * res))
    return values


def run(est: PlantEstimator, steps: int, start: int = 1, overrides=None, status=None, acts=None):
    belief = None
    for i in range(start, start + steps):
        v = baseline_values()
        v.update((overrides or {}))
        belief = est.update(payload(v, i, status), acts or actuators(), tick=i)
    return belief


# ---------------------------------------------------------------------------
# Interval coverage against the simulator's own measurement chain
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stype,truth_fn", [
    ("temperature", lambda t: 35.0),
    ("temperature", lambda t: 35.0 + 0.6 * t),            # steady fire-like rise
    ("oxygen", lambda t: max(12.0, 21.0 - 0.03 * t)),      # slow depletion (dangerous direction: down)
    ("co2", lambda t: 450.0 + 20.0 * t),
])
def test_interval_covers_truth_for_smooth_signals(stype, truth_fn):
    misses = total = 0
    for seed in range(20):
        rng = random.Random(seed)
        est = PlantEstimator(SPEC, A, use_events=False)
        sensors = {p: SimSensor(stype, rng, truth_fn(0)) for p in POSITIONS}
        for tick in range(1, 201):
            truth = truth_fn(tick)
            v = baseline_values()
            for p in POSITIONS:
                v[SPEC.sensor_name(1, p, stype)] = sensors[p].sample(truth)
            belief = est.update(payload(v, tick), actuators(), tick=tick)
            if tick > 10:
                iv = belief.racks[1].values[stype]
                total += 1
                dangerous_miss = truth < iv.lo if stype == "oxygen" else truth > iv.hi
                misses += dangerous_miss
    assert misses / total < 0.005, f"{misses}/{total} dangerous-side misses"


def test_step_change_is_bounded_within_two_samples():
    """A sudden jump (35 -> 115 C) is recovered by inverting the sensor response."""
    rng = random.Random(1)
    est = PlantEstimator(SPEC, A, use_events=False)
    s = {p: SimSensor("temperature", rng, 35.0) for p in POSITIONS}
    caught_at = None
    for tick in range(1, 40):
        truth = 35.0 if tick < 20 else 115.0
        v = baseline_values()
        for p in POSITIONS:
            v[SPEC.sensor_name(1, p, "temperature")] = s[p].sample(truth)
        b = est.update(payload(v, tick), actuators(), tick=tick)
        if tick >= 20 and caught_at is None and b.racks[1].values["temperature"].hi >= truth:
            caught_at = tick
    # dead time 1 tick: the first informative sample arrives at tick 21
    assert caught_at is not None and caught_at <= 21 + 1
    assert b.racks[1].instant_fatal_possible


# ---------------------------------------------------------------------------
# Data quality
# ---------------------------------------------------------------------------

def test_stale_probe_is_untrusted_and_widened():
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, 10)
    name = SPEC.sensor_name(1, "top", "temperature")
    b = run(est, 3, start=11, status={name: "stale"})
    probe = b.racks[1].probes[name]
    assert not probe.trusted and probe.health == "stale"
    assert probe.interval.hi >= 35.0 + A.max_rate_per_tick["temperature"] * 3 - 1e-6
    assert name in b.racks[1].untrusted


def test_long_missing_temperature_is_unknown_and_treated_as_dangerous():
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, 5)
    name = SPEC.sensor_name(2, "bottom", "temperature")
    b = run(est, A.stale_trust_ticks + 2, start=6, status={name: "missing"})
    r2 = b.racks[2]
    assert r2.values["temperature"].hi == SENSORS["temperature"][0][1]
    assert r2.instant_fatal_possible
    assert r2.fire >= FireLevel.SUSPECTED


def test_stuck_sensor_is_detected():
    est = PlantEstimator(SPEC, A, use_events=False)
    name = SPEC.sensor_name(1, "top", "temperature")
    rng = random.Random(3)
    b = None
    for tick in range(1, A.stuck_window + 5):
        v = baseline_values()
        v[SPEC.sensor_name(1, "bottom", "temperature")] = 35.0 + rng.gauss(0, 0.45)
        v[name] = 41.3                                    # frozen, above floor, inside range
        b = est.update(payload(v, tick), actuators(), tick=tick)
    assert b.racks[1].probes[name].health == "stuck"
    assert not b.racks[1].probes[name].trusted


# ---------------------------------------------------------------------------
# Occupancy
# ---------------------------------------------------------------------------

def test_empty_rack_needs_dwell_before_verified():
    est = PlantEstimator(SPEC, A, use_events=False)
    b = run(est, A.empty_dwell_ticks - 1)
    assert b.racks[1].occupancy == Occupancy.POSSIBLY_OCCUPIED
    b = run(est, 1, start=A.empty_dwell_ticks)
    assert b.racks[1].occupancy == Occupancy.VERIFIED_EMPTY
    assert b.racks[1].occupancy_hi == 0.0


def test_implausible_presence_jump_still_counts_as_presence():
    """0 -> 0.9 in one tick exceeds the rate bound, so it may be a glitch. Even the
    largest *plausible* step (0.5) means someone is there: occupied at once."""
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, 10)
    present = {SPEC.sensor_name(1, "bottom", "proximity"): 0.9}
    b = run(est, 1, start=11, overrides=present)
    assert b.racks[1].probes[SPEC.sensor_name(1, "bottom", "proximity")].health == "jump"
    assert b.racks[1].occupancy == Occupancy.OCCUPIED
    assert b.racks[1].occupancy_hi >= 0.9
    b = run(est, 1, start=12, overrides=present)
    assert b.racks[1].occupancy == Occupancy.OCCUPIED
    b = run(est, A.empty_dwell_ticks - 1, start=13)        # gone again: dwell restarts
    assert b.racks[1].occupancy == Occupancy.POSSIBLY_OCCUPIED


def test_verified_empty_survives_a_noise_blip_but_not_real_presence():
    est = PlantEstimator(SPEC, A, use_events=False)
    b = run(est, A.empty_dwell_ticks + 2)
    assert b.racks[1].occupancy == Occupancy.VERIFIED_EMPTY
    blip = {SPEC.sensor_name(1, "top", "proximity"): 0.06}            # noise just above the floor
    b = run(est, 1, start=A.empty_dwell_ticks + 3, overrides=blip)
    assert b.racks[1].occupancy == Occupancy.VERIFIED_EMPTY
    real = {SPEC.sensor_name(1, "top", "proximity"): 0.12}            # beyond 2 sigma: someone may be there
    b = run(est, 1, start=A.empty_dwell_ticks + 4, overrides=real)
    assert b.racks[1].occupancy != Occupancy.VERIFIED_EMPTY


def test_verified_empty_survives_a_brief_dropout_of_one_probe_only():
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, A.empty_dwell_ticks + 2)
    top = SPEC.sensor_name(1, "top", "proximity")
    start = A.empty_dwell_ticks + 3
    b = run(est, 3, start=start, status={top: "stale"})                 # 3-tick dropout, bottom clean
    assert b.racks[1].occupancy == Occupancy.VERIFIED_EMPTY
    b = run(est, A.stale_trust_ticks + 2, start=start + 3, status={top: "stale"})   # too long
    assert b.racks[1].occupancy == Occupancy.POSSIBLY_OCCUPIED


def test_both_probes_dropping_out_revokes_verification():
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, A.empty_dwell_ticks + 2)
    both = {SPEC.sensor_name(1, p, "proximity"): "stale" for p in POSITIONS}
    b = run(est, 1, start=A.empty_dwell_ticks + 3, status=both)
    assert b.racks[1].occupancy == Occupancy.POSSIBLY_OCCUPIED


def test_a_blip_before_verification_restarts_the_dwell():
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, A.empty_dwell_ticks - 2)
    b = run(est, 1, start=A.empty_dwell_ticks - 1, overrides={SPEC.sensor_name(1, "top", "proximity"): 0.06})
    assert b.racks[1].occupancy == Occupancy.POSSIBLY_OCCUPIED
    b = run(est, 2, start=A.empty_dwell_ticks)
    assert b.racks[1].occupancy == Occupancy.POSSIBLY_OCCUPIED      # entering stays strict


def test_entry_event_overrides_zero_readings():
    est = PlantEstimator(SPEC, A, use_events=True)
    run(est, 10)
    est.observe_events([{"event": "occupants_entered", "rack_id": 3}], tick=11)
    b = run(est, 1, start=11)
    assert b.racks[3].occupancy == Occupancy.OCCUPIED
    assert b.racks[3].occupancy_hi == 1.0


def test_untrusted_proximity_is_never_verified_empty():
    est = PlantEstimator(SPEC, A, use_events=False)
    name = SPEC.sensor_name(1, "top", "proximity")
    b = run(est, 30, status={name: "stale"})
    assert b.racks[1].occupancy == Occupancy.POSSIBLY_OCCUPIED
    assert b.racks[1].occupancy_hi == 1.0


def test_evacuation_prediction():
    assert predict_evacuation_ticks(1.0, 0.0, A, 0.05) == float("inf")      # nobody is told to leave
    both = predict_evacuation_ticks(1.0, 0.48, A, 0.05)                      # alarm + evac light
    alarm = predict_evacuation_ticks(1.0, 0.18, A, 0.05)
    assert 5 < both < alarm < 200


# ---------------------------------------------------------------------------
# Fire
# ---------------------------------------------------------------------------

def test_fire_confirmation_needs_two_sensor_families_and_has_hysteresis():
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, 10)
    smoky = {SPEC.sensor_name(2, p, "smoke"): 12.0 for p in POSITIONS}
    b = run(est, 5, start=11, overrides=smoky)
    assert b.racks[2].fire == FireLevel.SUSPECTED
    both = dict(smoky, **{SPEC.sensor_name(2, p, "co2"): 3000.0 for p in POSITIONS})
    b = run(est, 8, start=16, overrides=both)
    assert b.racks[2].fire == FireLevel.CONFIRMED
    b = run(est, A.fire_clear_ticks - 3, start=24)          # readings back to normal...
    assert b.racks[2].fire == FireLevel.CONFIRMED            # ...but the confirmation is latched
    b = run(est, 40, start=40)
    assert b.racks[2].fire == FireLevel.NONE


# -- Broken sensors during a fire ---------------------------------------------

def fire_readings(rack: int, temp: float | None = 150.0, smoke: float | None = 30.0,
                  co2: float | None = 6000.0, o2: float | None = 18.5) -> dict[str, float]:
    """Fire signature with realistic noise; ``None`` leaves that family at baseline."""
    out = {}
    for p in POSITIONS:
        for stype, value in (("temperature", temp), ("smoke", smoke), ("co2", co2), ("oxygen", o2)):
            if value is not None:
                out[SPEC.sensor_name(rack, p, stype)] = round(value + NOISE.gauss(0.0, A.sigma(stype)), 2)
    return out


def run_fire(est, ticks, start, rack=2, broken=None, **signature):
    b = None
    for i in range(start, start + ticks):
        v = baseline_values()
        v.update(fire_readings(rack, **signature))
        v.update(broken or {})
        b = est.update(payload(v, i), actuators(), tick=i)
    return b


def test_fire_confirmed_although_both_smoke_probes_are_dead_at_zero():
    """A dead smoke detector reads 0, indistinguishable from 'no smoke' (and not
    flagged as stuck, since empty rooms read 0 too). The other families confirm."""
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, 10)
    dead = {SPEC.sensor_name(2, p, "smoke"): 0.0 for p in POSITIONS}
    b = run_fire(est, 6, start=11, broken=dead)
    assert b.racks[2].fire == FireLevel.CONFIRMED
    assert "smoke" not in "".join(e for e in b.racks[2].fire_evidence if e.startswith("certain:"))


def test_fire_confirmed_although_one_temperature_probe_is_stuck_at_normal():
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, 10)
    stuck = {SPEC.sensor_name(2, "top", "temperature"): 35.0}
    b = run_fire(est, 6, start=11, broken=stuck)
    assert b.racks[2].fire == FireLevel.CONFIRMED            # the healthy probe carries the family
    b = run_fire(est, A.stuck_window, start=17, broken=stuck)
    assert b.racks[2].probes[SPEC.sensor_name(2, "top", "temperature")].health == "stuck"
    assert b.racks[2].fire == FireLevel.CONFIRMED


def test_fire_confirmed_with_temperature_and_smoke_both_broken():
    """Both temperature probes frozen at a normal value, smoke dead: CO2 + O2 still confirm."""
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, 10)
    broken = {SPEC.sensor_name(2, p, "temperature"): 35.0 for p in POSITIONS}
    broken.update({SPEC.sensor_name(2, p, "smoke"): 0.0 for p in POSITIONS})
    b = run_fire(est, 6, start=11, broken=broken)
    assert b.racks[2].fire == FireLevel.CONFIRMED
    b = run_fire(est, A.stuck_window, start=17, broken=broken)
    assert b.racks[2].instant_fatal_possible                 # frozen probes -> temperature unknown


def test_single_working_family_still_raises_suspicion():
    """Only temperature shows the fire: SUSPECTED at once, which is enough for
    every cheap life-safety action; CONFIRMED (for gas, power cuts) is withheld."""
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, 10)
    dead = {SPEC.sensor_name(2, p, "smoke"): 0.0 for p in POSITIONS}
    b = run_fire(est, 1, start=11, broken=dead, co2=None, o2=None)
    assert b.racks[2].fire == FireLevel.SUSPECTED
    b = run_fire(est, 5, start=12, broken=dead, co2=None, o2=None)
    assert b.racks[2].fire == FireLevel.SUSPECTED


def test_breaker_semantics_come_from_the_power_sensor():
    """'Energised' is judged from measured power, never from a breaker command.

    Under the conservative error bound the sensor alone certifies a dead rack
    only below ~0.6 kW (the scorer's wet-hardware threshold is 0.5 kW), so a
    sprinkler decision should combine it with the breaker's *effective* state.
    """
    est = PlantEstimator(SPEC, A, use_events=False)
    acts = actuators({"rack1-power_breaker": 1.0})
    b = run(est, 8, acts=acts)                                # breaker says cut, power still flows
    assert b.racks[1].energized_certain
    dead = {SPEC.sensor_name(1, p, "power"): 0.0 for p in POSITIONS}
    b = run(est, 8, start=9, overrides=dead, acts=acts)
    assert not b.racks[1].energized_certain
    assert b.racks[1].values["power"].hi < 0.7
    assert b.racks[1].actuators["power_breaker"].effective == 1.0


# ---------------------------------------------------------------------------
# Property tests: invariants over random input sequences
# ---------------------------------------------------------------------------

def random_episode(seed: int, steps: int = 60):
    rng = random.Random(seed)
    est = PlantEstimator(SPEC, A, use_events=True)
    names = list(baseline_values())
    for tick in range(1, steps + 1):
        v = baseline_values()
        status = {}
        for name in rng.sample(names, 8):
            stype = name.rsplit("-", 1)[1]
            (lo, hi) = SENSORS[stype][0]
            v[name] = rng.choice([lo, hi, rng.uniform(lo, hi), SENSORS[stype][4]])
        for name in rng.sample(names, 3):
            status[name] = rng.choice(["stale", "missing", "good"])
        if rng.random() < 0.05:
            est.observe_events([{"event": "occupants_entered", "rack_id": rng.choice(RACKS)}], tick)
        if rng.random() < 0.02:
            continue                                          # dropped poll
        yield est, est.update(payload(v, tick, status), actuators(), tick=tick)


@pytest.mark.parametrize("seed", range(200))
def test_invariants_hold_on_random_inputs(seed):
    for est, belief in random_episode(seed):
        for rack, b in belief.racks.items():
            st = est.racks[rack]
            for stype, iv in b.values.items():
                (lo, hi) = SENSORS[stype][0]
                assert lo - 1e-9 <= iv.lo <= iv.hi <= hi + 1e-9, (stype, iv)
            prox = [b.probes[SPEC.sensor_name(rack, p, "proximity")] for p in POSITIONS]
            if b.occupancy == Occupancy.VERIFIED_EMPTY:
                # I1: never on untrusted data: at least one probe trusted, any other only briefly stale
                assert any(p.trusted for p in prox)
                assert all(p.trusted or (p.health in ("stale", "missing") and p.age <= A.stale_trust_ticks)
                           for p in prox)
                assert st.zero_streak >= A.empty_dwell_ticks              # I2: only after the dwell
                assert b.occupancy_hi == 0.0
                assert st.last_entry_tick is None or belief.tick - st.last_entry_tick > A.entry_hold_ticks + A.empty_dwell_ticks
            else:
                assert b.occupancy_hi > 0.0                               # I3: not verified => exposure counted
            temps = [b.probes[SPEC.sensor_name(rack, p, "temperature")] for p in POSITIONS]
            if any(p.health in ("unknown", "out_of_range", "stuck") or p.age > A.stale_trust_ticks for p in temps):
                assert b.instant_fatal_possible                           # I4: unknown heat is dangerous


@pytest.mark.parametrize("seed", range(100))
def test_more_presence_never_makes_occupancy_safer(seed):
    """Metamorphic: raising the last proximity reading cannot lower the occupancy level."""
    rng = random.Random(seed)
    est = PlantEstimator(SPEC, A, use_events=False)
    run(est, rng.randint(1, 15))
    tick = est.last_tick + 1
    v = baseline_values()
    name = SPEC.sensor_name(1, rng.choice(POSITIONS), "proximity")
    low, high = sorted([round(rng.uniform(0, 1), 2), round(rng.uniform(0, 1), 2)])
    a, b = est.clone(), est.clone()
    v[name] = low
    occ_low = a.update(payload(v, tick), actuators(), tick=tick).racks[1].occupancy
    v[name] = high
    occ_high = b.update(payload(v, tick), actuators(), tick=tick).racks[1].occupancy
    assert occ_high >= occ_low


# ---------------------------------------------------------------------------
# Polling invariance: a live monitor reads the same tick several times
# ---------------------------------------------------------------------------

def _belief_key(belief):
    return {r: (b.occupancy, b.fire, b.fire_source, b.occupancy_hi, b.instant_fatal_possible,
                round(b.dose_hi, 9), tuple((t, round(iv.lo, 9), round(iv.hi, 9)) for t, iv in b.values.items()),
                tuple((a, v.mismatch_ticks, v.unresponsive) for a, v in b.actuators.items()))
            for r, b in belief.racks.items()}


@pytest.mark.parametrize("seed", range(40))
def test_polling_a_tick_repeatedly_gives_the_same_belief(seed):
    """The belief depends on plant ticks, not on how often the monitor polls.

    The proxy polls every 0.25 s, i.e. 4x per tick at 1 Hz and 40x at 0.1 Hz.
    Counting calls instead of ticks verified racks empty from one sample.
    """
    rng = random.Random(seed)
    once, many = PlantEstimator(SPEC, A, use_events=True), PlantEstimator(SPEC, A, use_events=True)
    stuck_door = rng.random() < 0.5
    names = list(baseline_values())
    for tick in range(1, 90):
        v = baseline_values()
        status = {}
        if tick < rng.randint(10, 40) or rng.random() < 0.08:            # people in rack 1, then leaving
            v.update({SPEC.sensor_name(1, p, "proximity"): round(rng.uniform(0.06, 1.0), 2) for p in POSITIONS})
        if 25 <= tick < 50:
            v.update(fire_readings(2))
        for name in rng.sample(names, 2):
            status[name] = rng.choice(["stale", "missing", "good"])
        acts = actuators({"rack3-door_lock": 1.0} if stuck_door else None)
        if stuck_door:
            acts["details"]["rack3-door_lock"]["effective"] = 0.0     # commanded but not effective
        events = [{"event": "occupants_entered", "rack_id": 3}] if rng.random() < 0.04 else []
        p = payload(v, tick, status)
        once.observe_events(events, tick)
        many.observe_events(events, tick)
        b1 = once.update(p, acts)
        for _ in range(rng.randint(1, 8)):
            bk = many.update(p, acts)
        assert _belief_key(bk) == _belief_key(b1), tick
        for r in RACKS:
            s1, sk = once.racks[r], many.racks[r]
            assert (s1.zero_streak, s1.fire_quiet_ticks, s1.suspect_until) == \
                   (sk.zero_streak, sk.fire_quiet_ticks, sk.suspect_until), (tick, r)


def test_one_sample_polled_many_times_does_not_verify_a_rack_empty():
    est = PlantEstimator(SPEC, A)
    run(est, 5, overrides={SPEC.sensor_name(1, p, "proximity"): 0.9 for p in POSITIONS})
    p = payload(baseline_values(), 6)
    for _ in range(50):                                   # 50 polls of the first clear sample
        b = est.update(p, actuators())
    assert b.racks[1].occupancy != Occupancy.VERIFIED_EMPTY
    assert est.racks[1].zero_streak == 1


def test_a_data_gap_widens_the_possible_bounds_but_not_the_measured_ones():
    est = PlantEstimator(SPEC)
    run(est, 12)
    name = SPEC.sensor_name(2, "top", "smoke")
    b = run(est, 2, start=13, status={name: "stale"}).racks[2]
    probe = b.probes[name]
    assert probe.gap and not probe.trusted
    assert probe.measured.hi < fc_smoke() <= probe.interval.hi
    assert b.fire == FireLevel.SUSPECTED and b.fire_measured == FireLevel.NONE and b.gaps_covered
    both = {name: "stale", SPEC.sensor_name(2, "bottom", "smoke"): "stale"}
    assert not run(est, 1, start=15, status=both).racks[2].gaps_covered


def fc_smoke():
    from safety_layer.estimator import FireCriteria
    return FireCriteria().smoke
