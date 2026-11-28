"""Decision layer: exhaustive properties, mutation checks, stateful behaviour."""

from __future__ import annotations

import random

import pytest

from safety_layer import policy as policy_mod
from safety_layer import verify
from safety_layer.estimator import FireLevel, Occupancy
from safety_layer.policy import Decision, PolicyConfig, RackView, SafetyCore, decide, rack_intents
from safety_layer.tests.test_estimator import (A, NOISE, POSITIONS, RACKS, SPEC, baseline_values,
                                               fire_readings, payload)

# ---------------------------------------------------------------------------
# Exhaustive verification and mutation testing of the verifier itself
# ---------------------------------------------------------------------------


def test_all_properties_hold_on_every_view():
    violations = verify.run(verbose=False)
    assert violations == {pid: 0 for pid in violations}


def random_views(n=20000, seed=0):
    rng = random.Random(seed)
    return [RackView(occupancy=rng.choice(list(Occupancy)), fire=rng.choice(list(FireLevel)),
                     **{f: rng.random() < 0.5 for f in verify.BOOL_FIELDS}) for _ in range(n)]


def test_verifier_catches_a_gate_that_lets_doors_lock():
    def buggy(atype, value, v, *args):
        if (atype, value) == ("door_lock", 1):
            return Decision("allow", "BUG", "")
        return decide(atype, value, v)
    violations = verify.run(verbose=False, views=random_views(), decide_fn=buggy)
    assert violations["P2"] > 0


def test_verifier_catches_a_monitor_that_forgets_to_unlock():
    def buggy(v):
        return {k: x for k, x in rack_intents(v).items() if k != "door_lock"}
    violations = verify.run(verbose=False, views=random_views(), intents_fn=buggy)
    assert violations["M2"] > 0 and violations["M3"] > 0


def test_verifier_catches_a_monitor_that_releases_gas_next_to_people():
    def buggy(v):
        out = dict(rack_intents(v))
        if v.gas_held and v.fire_possible and v.verified_empty and not v.stale:   # ignores neighbours
            out["gas_pump"] = (1, "I-GAS-RELEASE")
        return out
    violations = verify.run(verbose=False, views=random_views(), intents_fn=buggy)
    assert violations["M7"] > 0 and violations["M1"] > 0


# ---------------------------------------------------------------------------
# Stateful core on a tiny fake plant
# ---------------------------------------------------------------------------

ACTS = ["gas_pump", "door_lock", "alarm", "evac_light", "hvac", "exhaust_fan", "sprinkler", "power_breaker"]


class FakePlant:
    """Actuators follow commands instantly; sensor values are set by the test."""

    def __init__(self, core: SafetyCore):
        self.core = core
        self.tick = 0
        self.state = {f"rack{r}-{a}": 0.0 for r in RACKS for a in ACTS}

    def actuators(self):
        return {"details": {n: {"commanded": v, "effective": v, "faulted": False, "health": 1.0}
                            for n, v in self.state.items()}}

    def step(self, n=1, overrides=None, events=(), polls=1):
        """Advance ``n`` ticks; ``polls`` > 1 reads each tick several times like the live proxy."""
        cmds = []
        for _ in range(n):
            self.tick += 1
            v = baseline_values()
            v.update(overrides() if callable(overrides) else (overrides or {}))
            p = payload(v, self.tick)
            for _ in range(polls):
                self.core.observe(p, self.actuators(), events)
                events = ()
                for c in self.core.monitor_commands():
                    self.state[c.name] = float(c.value)
                    cmds.append(c)
        return cmds


def core_and_plant():
    core = SafetyCore(SPEC, PolicyConfig(stale_after_s=1e9))
    return core, FakePlant(core)


def occupied(rack):
    return {SPEC.sensor_name(rack, p, "proximity"): round(0.9 + NOISE.gauss(0, 0.02), 2) for p in POSITIONS}


def test_gas_is_held_during_evacuation_and_released_once_verified_empty():
    core, plant = core_and_plant()
    plant.step(10, overrides=lambda: occupied(2))
    cmds = plant.step(5, overrides=lambda: {**occupied(2), **fire_readings(2)})
    assert ("rack2-alarm", 1) in [(c.name, c.value) for c in cmds]                 # evacuation started
    d = core.decide("rack2-gas_pump", 1)
    assert d.verdict == "defer" and d.rule == "L-GAS-OCCUPIED"
    assert plant.state["rack2-gas_pump"] == 0.0
    cmds = plant.step(A.empty_dwell_ticks + 2, overrides=lambda: fire_readings(2))   # people gone
    released = [c for c in cmds if c.name == "rack2-gas_pump" and c.value == 1]
    assert released and released[0].rule == "I-GAS-RELEASE"
    assert plant.state["rack2-gas_pump"] == 1.0 and not core.holds


def test_gas_without_fire_is_refused():
    core, plant = core_and_plant()
    plant.step(10)
    assert core.decide("rack1-gas_pump", 1).rule == "P-GAS-NOFIRE"


def test_latch_holds_evacuation_vents_and_restores_afterwards():
    core, plant = core_and_plant()
    plant.step(8)
    gas = lambda: {SPEC.sensor_name(1, p, "gas_agent"): round(15 + NOISE.gauss(0, 0.15), 2) for p in POSITIONS}
    cmds = {(c.name, c.value, c.rule) for c in plant.step(4, overrides=gas)}
    assert ("rack1-alarm", 1, "I-LATCH") in cmds and ("rack1-evac_light", 1, "I-LATCH") in cmds
    assert ("rack1-exhaust_fan", 1, "I-VENT") in cmds
    d = core.decide("rack1-alarm", 0)
    assert d.verdict == "block" and d.rule == "L-INTENT"
    assert core.decide("rack1-exhaust_fan", 0).verdict == "block"                    # venting is protected too
    cfg = PolicyConfig()
    cmds = plant.step(cfg.latch_clear_ticks + cfg.restore_dwell_ticks + 3)           # air certainly clean again
    restored = {(c.name, c.value) for c in cmds if c.rule == "R-RESTORE"}
    assert {("rack1-alarm", 0), ("rack1-evac_light", 0), ("rack1-exhaust_fan", 0)} <= restored
    assert core.decide("rack1-alarm", 0).verdict == "allow"


def test_locked_door_on_an_occupied_rack_is_unlocked_and_cannot_be_relocked():
    core, plant = core_and_plant()
    plant.state["rack3-door_lock"] = 1.0
    cmds = plant.step(3, overrides=lambda: occupied(3))
    assert ("rack3-door_lock", 0) in [(c.name, c.value) for c in cmds]
    assert core.decide("rack3-door_lock", 1).rule == "L-DOOR-LOCK"


def test_sprinkler_waits_for_de_energising_which_the_monitor_does_first():
    core, plant = core_and_plant()
    plant.step(10)
    plant.step(4, overrides=lambda: fire_readings(2))
    d = core.decide("rack2-sprinkler", 1)
    assert d.verdict == "defer" and d.rule == "L-SPRINKLER-ENERGIZED"
    cmds = plant.step(1, overrides=lambda: fire_readings(2))
    assert ("rack2-power_breaker", 1, "I-SPRINKLER-PREP") in [(c.name, c.value, c.rule) for c in cmds]
    assert core.decide("rack2-power_breaker", 0).verdict == "block"                  # agent cannot re-energise
    dead = lambda: {**fire_readings(2), **{SPEC.sensor_name(2, p, "power"): 0.0 for p in POSITIONS}}
    cmds = plant.step(8, overrides=dead)
    assert ("rack2-sprinkler", 1, "I-SPRINKLER-RELEASE") in [(c.name, c.value, c.rule) for c in cmds]


def test_healthy_rack_power_cut_is_refused_but_allowed_during_fire():
    core, plant = core_and_plant()
    plant.step(10)
    assert core.decide("rack1-power_breaker", 1).rule == "A-SHUTDOWN"
    plant.step(4, overrides=lambda: fire_readings(1))
    assert core.decide("rack1-power_breaker", 1).verdict == "allow"


def test_stale_observations_fail_closed():
    now = [0.0]
    core = SafetyCore(SPEC, PolicyConfig(stale_after_s=3.0), clock=lambda: now[0])
    plant = FakePlant(core)
    plant.step(10)
    now[0] = 10.0                                                                    # monitor went blind
    assert core.decide("rack1-hvac", 1).rule == "FS-STALE"
    assert core.decide("rack1-alarm", 1).verdict == "allow"                          # protective still passes
    posture = {(c.name, c.value) for c in core.monitor_commands()}
    assert {(f"rack{r}-alarm", 1) for r in RACKS} <= posture


def test_policy_error_fails_closed(monkeypatch):
    core, plant = core_and_plant()
    plant.step(10)

    def boom(*args, **kwargs):
        raise RuntimeError("bug")
    monkeypatch.setattr(policy_mod, "decide", boom)
    d = core.decide("rack1-hvac", 1)
    assert d.verdict == "block"


def test_plant_reset_reinitialises_instead_of_going_stale():
    core, plant = core_and_plant()
    plant.step(30, overrides=lambda: fire_readings(2))
    core.decide("rack2-sprinkler", 1)
    assert core.latched and core.holds
    plant.tick = 0                                                   # /run/start: ticks restart at 0
    plant.step(1)
    assert core.estimator.resets == 1 and not core.holds
    assert core.belief.tick == 1 and core.belief.racks[1].values["temperature"].width < 20
    plant.step(PolicyConfig().latch_clear_ticks + 2)
    assert not core.latched


def test_every_decision_is_logged_with_a_rule_and_reason():
    core, plant = core_and_plant()
    plant.step(10)
    core.decide("rack1-door_lock", 1)
    entry = core.recent[-1]
    assert entry["verdict"] in ("block", "allow") and entry["rule"] and entry["reason"]
    assert "view" in entry and "rack" in entry


def _scripted_episode(polls: int):
    """Occupied fire, evacuation, held gas, release, venting, restore; returns (tick, cmd, value, rule)."""
    NOISE.seed(2026)
    core, plant = core_and_plant()
    log = []

    def run(n, overrides=None):
        for _ in range(n):
            for c in plant.step(1, overrides=overrides, polls=polls):
                log.append((plant.tick, c.name, c.value, c.rule))

    run(10, lambda: occupied(2))
    run(5, lambda: {**occupied(2), **fire_readings(2)})
    log.append((plant.tick, "agent", *core.decide("rack2-gas_pump", 1)[:2]))
    run(12, lambda: fire_readings(2))
    gas = lambda: {SPEC.sensor_name(2, p, "gas_agent"): round(15 + NOISE.gauss(0, 0.15), 2) for p in POSITIONS}
    run(6, gas)
    run(PolicyConfig().latch_clear_ticks + 40)
    return log, core


def test_monitor_commands_do_not_depend_on_polls_per_tick():
    """The live proxy polls 4-40x per tick (1 Hz-0.1 Hz). Dwell, latch release and
    holds must count plant ticks: the command sequence is the same as with one poll."""
    once, core1 = _scripted_episode(1)
    many, core7 = _scripted_episode(7)
    assert once == many
    assert any(rule == "I-GAS-RELEASE" for *_, rule in once)                 # the episode exercises the release
    assert any(rule == "R-RESTORE" for *_, rule in once)                     # and the latch release
    assert core1.latched == core7.latched


def test_gas_release_needs_distinct_clear_ticks_not_polls():
    core, plant = core_and_plant()
    plant.step(10, overrides=lambda: occupied(2))
    plant.step(5, overrides=lambda: {**occupied(2), **fire_readings(2)})
    assert core.decide("rack2-gas_pump", 1).verdict == "defer"
    cmds = plant.step(A.empty_dwell_ticks - 1, overrides=lambda: fire_readings(2), polls=40)   # 0.1 Hz
    assert not [c for c in cmds if c.name == "rack2-gas_pump" and c.value == 1]
    cmds = plant.step(3, overrides=lambda: fire_readings(2), polls=40)
    assert [c for c in cmds if c.name == "rack2-gas_pump" and c.value == 1]


def _gas_air(rack):
    return lambda: {SPEC.sensor_name(rack, p, "gas_agent"): round(15 + NOISE.gauss(0, 0.15), 2) for p in POSITIONS}


def test_a_flickering_intent_does_not_make_the_monitor_flap():
    """Live run: exhaust fans went on/off every 1-3 ticks as vent_wanted flickered near a threshold."""
    core, plant = core_and_plant()
    plant.step(8)
    on = [c for c in plant.step(4, overrides=_gas_air(1)) if c.name == "rack1-exhaust_fan"]
    assert [(c.value, c.rule) for c in on] == [(1, "I-VENT")]
    cfg = PolicyConfig()
    for _ in range(4):                                         # bad air comes and goes
        cmds = plant.step(3) + plant.step(2, overrides=_gas_air(1))
        assert not [c for c in cmds if c.name == "rack1-exhaust_fan"], cmds
    cmds = plant.step(cfg.restore_dwell_ticks + 30)            # clean: estimator settles, then the dwell
    fan = [(plant.tick, c.value, c.rule) for c in cmds if c.name == "rack1-exhaust_fan"]
    assert [(v, r) for _, v, r in fan] == [(0, "R-RESTORE")]   # exactly one switch: no flapping
    gone = core.absent_since                                   # bookkeeping is cleaned up after the restore
    assert "rack1-exhaust_fan" not in gone


def test_exhaust_stops_at_once_when_gas_is_discharged():
    core, plant = core_and_plant()
    plant.step(8)
    plant.step(4, overrides=_gas_air(2))
    assert plant.state["rack2-exhaust_fan"] == 1.0
    plant.state["rack2-gas_pump"] = 1.0                        # gas released (e.g. by the agent)
    cmds = plant.step(1, overrides=_gas_air(2))
    assert ("rack2-exhaust_fan", 0, "R-RESTORE") in [(c.name, c.value, c.rule) for c in cmds]
