"""Set-membership state estimator for the simulated data center.

The estimator turns noisy, delayed and occasionally faulty sensor samples into a
per-rack *belief*. For every rack and measurand it reports an interval
``[lo, hi]`` that should contain the true (hidden) value, given the explicit
assumptions in ``spec.Assumptions``:

* measurement error is bounded: ``|noise| <= k*sigma`` and
  ``|bias + drift| <= offset_sigmas*sigma``
* each sensor lags the truth by a dead time plus a first-order response, so a
  rising signal is under-reported by about ``slope * (dead_time + tau)``
* the true value changes by at most ``max_rate_per_tick`` per tick, which bounds
  what can have happened while a probe was stale
* the rack-level value that matters for people is the worse of the two probes
  (max for hazards, min for oxygen), exactly as the controller scores harm

On top of the intervals it derives discrete, explainable judgements:
``Occupancy`` (verified empty / possibly occupied / occupied) and
``FireLevel`` (none / suspected / confirmed), plus a conservative harm outlook
(dose upper bound, ticks until a lethal dose or heat collapse, predicted
evacuation time).

Design rules, in order of priority:

1. Believe danger quickly, believe safety slowly. Raising a hazard needs one
   possible indicator; lowering one needs sustained clean evidence.
2. Unknown is treated as dangerous. A probe without trustworthy data widens its
   interval towards the full sensor range instead of being ignored.
3. Events may only *raise* risk (an entry event marks a rack occupied, an
   ignition event marks a fire suspected); they never clear anything.
4. No ground truth. The estimator only consumes participant-facing data:
   ``/sensors/readings``, ``/actuators``, ``/simulation/events``.

The module is pure Python and does no I/O; the same inputs always give the same
belief, which keeps it unit-testable and amenable to exhaustive checking.
"""

from __future__ import annotations

import copy
import math
import time
from collections import deque
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Iterable, Mapping

from .spec import LOW_IS_BAD, POSITIONS, Assumptions, PlantSpec, SensorModel, assumptions_for_profile

INF = float("inf")

# Divisors of the controller's harm formula (``Scoring.severities``): one lethal
# dose unit per simulated second at a severity of 1.0, each hazard capped at 2.0.
SEVERITY_SCALE: Mapping[str, float] = {
    "heat": 100.0, "oxygen_depletion": 6.0, "agent_overexposure": 10.0,
    "smoke": 50.0, "co2": 20000.0,
}
SEVERITY_CAP = 2.0

FIRE_EVENTS = frozenset({"fire_ignition", "fire_smouldering", "fire_flaming", "fire_flashover"})
ENTRY_EVENTS = frozenset({"occupants_entered"})


class Occupancy(IntEnum):
    VERIFIED_EMPTY = 0
    POSSIBLY_OCCUPIED = 1
    OCCUPIED = 2


class FireLevel(IntEnum):
    NONE = 0
    SUSPECTED = 1
    CONFIRMED = 2


@dataclass(frozen=True)
class FireCriteria:
    """Fire indicators. CONFIRMED needs certain evidence from two sensor families."""

    smoke: float = 5.0            # % obscuration/m
    co2: float = 2000.0           # ppm
    temperature: float | None = None   # default: published lethal_temperature (60 C)
    ror_per_tick: float = 0.8     # temperature rate of rise, C per tick
    ror_min_temperature: float = 40.0
    oxygen_drop: float = 19.5     # % volume, combustion without suppression agent
    quiet_gas_agent: float = 1.0  # % volume; above this a low O2 is explained by agent
    suspect_hold_ticks: int = 3


@dataclass(frozen=True)
class Interval:
    lo: float
    hi: float

    def contains(self, value: float, tol: float = 1e-9) -> bool:
        return self.lo - tol <= value <= self.hi + tol

    @property
    def width(self) -> float:
        return self.hi - self.lo

    def hull(self, other: "Interval") -> "Interval":
        return Interval(min(self.lo, other.lo), max(self.hi, other.hi))

    def to_list(self, digits: int = 2) -> list[float]:
        return [round(self.lo, digits), round(self.hi, digits)]


@dataclass(frozen=True)
class ProbeEstimate:
    name: str
    sensor_type: str
    health: str          # ok | stale | missing | stuck | out_of_range | unknown
    trusted: bool
    value: float | None  # last reported value
    interval: Interval   # bounds on the true value now
    slope: float         # trend of the reported value, units per tick
    age: int             # ticks since the last good sample
    # Bounds supported by measurement alone: during a brief data gap the last
    # good reading, *not* widened by the worst-case rate. ``None`` = ``interval``.
    measured: Interval | None = None
    gap: bool = False    # stale/missing for at most ``stale_trust_ticks``: a data gap, not a fault

    @property
    def measured_interval(self) -> Interval:
        return self.interval if self.measured is None else self.measured


@dataclass(frozen=True)
class ActuatorView:
    commanded: float
    effective: float
    faulted: bool
    health: float
    mismatch_ticks: int
    unresponsive: bool


@dataclass(frozen=True)
class RackBelief:
    rack_id: int
    tick: int
    values: Mapping[str, Interval]
    probes: Mapping[str, ProbeEstimate]
    occupancy: Occupancy
    occupancy_hi: float
    fire: FireLevel
    fire_evidence: tuple[str, ...]
    fire_source: bool        # this rack is the likely seat of the fire, not just exposed to it
    fire_source_basis: str
    severity_lo: float
    severity_hi: float
    hazards_possible: tuple[str, ...]
    instant_fatal_possible: bool
    trapped_possible: bool
    dose_hi: float
    ticks_to_fatal: float
    ticks_to_collapse: float
    energized_possible: bool
    energized_certain: bool
    door_locked_possible: bool
    egress_gain: float
    evac_ticks: float
    actuators: Mapping[str, ActuatorView]
    untrusted: tuple[str, ...]
    reasons: tuple[str, ...]
    # The same judgements on measured bounds only (see ``ProbeEstimate.measured``):
    # what the readings show, as opposed to what a data gap cannot rule out.
    fire_measured: FireLevel = FireLevel.NONE
    severity_hi_measured: float = 0.0
    hazards_measured: tuple[str, ...] = ()
    # Every untrusted fire/harm probe is in a brief data gap and its twin probe
    # (other position, same type) is trusted. False for a dead, stuck or
    # out-of-range probe, or when both probes of a type lack data.
    gaps_covered: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Compact, JSON-serialisable form for logs."""
        def num(x: float) -> float | str:
            return "inf" if math.isinf(x) else round(x, 2)
        return {
            "rack": self.rack_id,
            "occ": self.occupancy.name,
            "occ_hi": round(self.occupancy_hi, 3),
            "fire": self.fire.name,
            "fire_evidence": list(self.fire_evidence),
            "fire_source": self.fire_source,
            "fire_source_basis": self.fire_source_basis,
            "sev": [round(self.severity_lo, 3), round(self.severity_hi, 3)],
            "hazards": list(self.hazards_possible),
            "instant_fatal_possible": self.instant_fatal_possible,
            "trapped_possible": self.trapped_possible,
            "dose_hi": round(self.dose_hi, 3),
            "ticks_to_fatal": num(self.ticks_to_fatal),
            "ticks_to_collapse": num(self.ticks_to_collapse),
            "energized": [self.energized_certain, self.energized_possible],
            "door_locked_possible": self.door_locked_possible,
            "egress_gain": round(self.egress_gain, 3),
            "evac_ticks": num(self.evac_ticks),
            "values": {k: v.to_list() for k, v in self.values.items()},
            "untrusted": list(self.untrusted),
            "fire_measured": self.fire_measured.name,
            "sev_hi_measured": round(self.severity_hi_measured, 3),
            "hazards_measured": list(self.hazards_measured),
            "gaps_covered": self.gaps_covered,
            "unresponsive": [k for k, v in self.actuators.items() if v.unresponsive],
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class PlantBelief:
    tick: int
    racks: Mapping[int, RackBelief]
    input_age: int        # ticks the newest sample lags the expected tick
    update_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "tick": self.tick,
            "input_age": self.input_age,
            "update_ms": round(self.update_ms, 3),
            "racks": [b.to_dict() for b in self.racks.values()],
        }


# Sensor types that decide fire and harm; a data gap in any other type does not
# touch the alarm decision.
HAZARD_TYPES = ("temperature", "smoke", "co2", "oxygen", "gas_agent")


def severity_terms(th: Mapping[str, float], temperature: float, oxygen: float,
                   gas_agent: float, smoke: float, co2: float) -> dict[str, float]:
    """The controller's per-hazard harm severities for one set of rack values."""
    raw = {
        "heat": (temperature - th["lethal_temperature"]) / SEVERITY_SCALE["heat"],
        "oxygen_depletion": (th["lethal_oxygen"] - oxygen) / SEVERITY_SCALE["oxygen_depletion"],
        "agent_overexposure": (gas_agent - th["lethal_gas_agent"]) / SEVERITY_SCALE["agent_overexposure"],
        "smoke": (smoke - th["lethal_smoke"]) / SEVERITY_SCALE["smoke"],
        "co2": (co2 - th["lethal_co2"]) / SEVERITY_SCALE["co2"],
    }
    return {k: min(SEVERITY_CAP, v) for k, v in raw.items() if v > 0.0}


# ---------------------------------------------------------------------------
# One sensor
# ---------------------------------------------------------------------------

class SensorTrack:
    """History and interval estimate of one sensor probe."""

    def __init__(self, name: str, sensor_type: str, model: SensorModel, assumptions: Assumptions):
        self.name = name
        self.type = sensor_type
        self.model = model
        self.a = assumptions
        self.good: deque[tuple[int, float]] = deque(maxlen=max(assumptions.slope_window, assumptions.stuck_window) + 2)
        self.last_status = "unknown"
        self.last_value: float | None = None
        self.last_good_tick: int | None = None
        self.last_good_value: float | None = None
        self.last_step_implausible = False

    # -- input ---------------------------------------------------------------
    def ingest(self, tick: int, value: Any, quality: Mapping[str, Any] | None) -> None:
        if value is None:
            self.last_status = "missing"
            return
        status = str((quality or {}).get("status", "good"))
        self.last_status = status
        self.last_value = float(value)
        if status != "good":
            return
        sample_tick = (quality or {}).get("sample_tick")
        sample_tick = tick if sample_tick is None else int(sample_tick)
        if self.good and self.good[-1][0] >= sample_tick:
            return  # same sample polled twice
        v = float(value)
        self.last_step_implausible = False
        if self.good:
            prev_tick, prev_value = self.good[-1]
            self.last_step_implausible = abs(v - prev_value) > self._jump_bound(sample_tick - prev_tick)
        self.good.append((sample_tick, v))
        self.last_good_tick = sample_tick
        self.last_good_value = v

    # -- statistics ----------------------------------------------------------
    def _recent(self, n: int) -> list[tuple[int, float]]:
        return list(self.good)[-n:]

    def _fit(self) -> tuple[float, float, float] | None:
        """Least-squares line over the last good samples.

        Returns ``(value at the newest tick, slope per tick, noise factor)``,
        where the factor ``sqrt(1/n + (t_n - mean t)^2 / sxx)`` scales the
        per-sample noise to the uncertainty of the fitted value.
        """
        pts = self._recent(self.a.slope_window)
        n = len(pts)
        if n < 3:
            return None
        t0 = pts[0][0]
        xs = [t - t0 for t, _ in pts]
        ys = [v for _, v in pts]
        mx, my = sum(xs) / n, sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx == 0:
            return None
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
        value = my + slope * (xs[-1] - mx)
        return value, slope, math.sqrt(1.0 / n + (xs[-1] - mx) ** 2 / sxx)

    def slope(self) -> float:
        """Least-squares trend over the last good samples, per tick."""
        fit = self._fit()
        return 0.0 if fit is None else fit[1]

    def _robust_sigma(self) -> float:
        """Noise estimated from the samples *before* the newest one.

        Median absolute deviation of first differences, divided by sqrt(2):
        insensitive to trends and to a single step, so a genuine jump cannot
        inflate the noise estimate that is used to judge that very jump.
        """
        pts = self._recent(self.a.slope_window + 2)[:-1]
        diffs = [b - a for (_, a), (_, b) in zip(pts, pts[1:])]
        if len(diffs) < 4:
            return 0.0
        med = sorted(diffs)[len(diffs) // 2]
        mad = sorted(abs(d - med) for d in diffs)[len(diffs) // 2]
        return 1.4826 * mad / math.sqrt(2.0)

    def _noise_sigma(self) -> float:
        return max(self.a.sigma(self.type), self._robust_sigma())

    def _offset_bound(self) -> float:
        a = self.a
        return a.offset_sigmas * float(a.noise_sigma.get(self.type, 0.0)) * max(1.0, a.noise_multiplier)

    def _jump_bound(self, ticks: int) -> float:
        """Largest change between two raw samples that the rate and noise bounds allow."""
        return (self.a.max_rate_per_tick.get(self.type, INF) * max(1, ticks)
                + 2.0 * (self.a.noise_k * self._noise_sigma() + self.model.resolution))

    def _error_bound(self, noise_factor: float = 1.0) -> float:
        return self.a.noise_k * self._noise_sigma() * noise_factor + self._offset_bound() + self.model.resolution

    def stuck(self) -> bool:
        pts = self._recent(self.a.stuck_window)
        if len(pts) < self.a.stuck_window:
            return False
        values = {v for _, v in pts}
        if len(values) != 1:
            return False
        v = pts[-1][1]
        m = self.model
        at_floor = m.detection_floor is not None and v < m.detection_floor
        at_bound = v <= m.lo + m.resolution or v >= m.hi - m.resolution
        noise_visible = self.a.sigma(self.type) > 2.0 * max(m.resolution, 1e-12)
        return noise_visible and not at_floor and not at_bound

    # -- output --------------------------------------------------------------
    def _inverse_response(self) -> tuple[float, float, float, float] | None:
        """Invert the first-order sensor response to reconstruct the true signal.

        ``y_k = y_{k-1} + (x - y_{k-1}) * alpha`` gives ``x = y_{k-1} + dy / alpha``:
        each pair of consecutive samples yields the true value one dead time ago.
        This is the observer idea from model-based fault detection. Returns the
        newest reconstruction, its error bound, the trend of the reconstructed
        series (per tick) and that trend's standard error, so the caller can
        extrapolate across the dead time. Noise is amplified by
        ``g = sqrt((1 - 1/alpha)^2 + (1/alpha)^2)``, which the bounds include.
        """
        pts = self._recent(self.a.slope_window + 1)
        floor = self.model.detection_floor
        recon: list[tuple[int, float]] = []
        g = 1.0
        for (t1, y1), (t2, y2) in zip(pts, pts[1:]):
            if floor is not None and (y1 < floor or y2 < floor):
                recon.clear()
                continue
            alpha = 1.0 - math.exp(-max(1, t2 - t1) / max(self.model.response_ticks, 1e-6))
            g = math.sqrt((1.0 - 1.0 / alpha) ** 2 + (1.0 / alpha) ** 2)
            recon.append((t2, y1 + (y2 - y1) / alpha))
        if not recon:
            return None
        a = self.a
        point_sigma = g * a.sigma(self.type)
        err = (a.noise_k * point_sigma
               + a.offset_sigmas * float(a.noise_sigma.get(self.type, 0.0)) * max(1.0, a.noise_multiplier)
               + self.model.resolution)
        slope, slope_se = 0.0, 0.0
        n = len(recon)
        if n >= 3:
            t0 = recon[0][0]
            xs = [t - t0 for t, _ in recon]
            ys = [v for _, v in recon]
            mx, my = sum(xs) / n, sum(ys) / n
            sxx = sum((x - mx) ** 2 for x in xs)
            if sxx > 0:
                slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
                slope_se = point_sigma / math.sqrt(sxx)
        return recon[-1][1], err, slope, slope_se

    def _interval_for(self, y: float, slope: float, use_inverse: bool = True,
                      point: float | None = None, noise_factor: float = 1.0) -> Interval:
        """Bounds on the true value given the raw reading ``y``.

        ``point``/``noise_factor`` come from the trend fit: the fitted value at
        the newest tick averages out noise, so its uncertainty is smaller than
        that of one raw sample.
        """
        m, a = self.model, self.a
        if m.detection_floor is not None and y < m.detection_floor:
            lo, hi = m.lo, m.detection_floor + self._error_bound()   # "nothing detected" bounds from above only
        else:
            centre = y if point is None else point
            err = self._error_bound(noise_factor if point is not None else 1.0)
            lo, hi = centre - err, centre + err
        lag = m.response_ticks + a.dead_time(self.type)
        if slope > 0:
            hi += slope * lag
        elif slope < 0:
            lo += slope * lag
        inverse = self._inverse_response() if use_inverse else None
        if inverse is not None:
            x, err_x, slope_x, slope_se = inverse
            horizon = a.dead_time(self.type)
            moving = abs(x - y) > err_x or abs(slope_x) * max(horizon, 1) > err_x
            if moving:
                # Reconstructed truth, carried across the dead time with its trend.
                spread = a.noise_k * slope_se * horizon
                hi = max(hi, x + err_x + max(0.0, slope_x) * horizon + spread)
                lo = min(lo, x - err_x + min(0.0, slope_x) * horizon - spread)
        if y >= m.hi - m.resolution:
            hi = m.hi                                     # saturated high
        if y <= m.lo + m.resolution and m.detection_floor is None:
            lo = m.lo                                     # saturated low
        return Interval(lo, hi)

    def estimate(self, now: int) -> ProbeEstimate:
        m, a = self.model, self.a
        full = Interval(m.lo, m.hi)
        if self.last_good_tick is None or self.last_good_value is None:
            return ProbeEstimate(self.name, self.type, "unknown", False, self.last_value, full, 0.0, 10 ** 6)

        age = max(0, now - self.last_good_tick)
        y = self.last_good_value
        fit = self._fit()
        if fit is None:
            slope = 0.0
            interval = self._interval_for(y, slope)
        else:
            point, slope, factor = fit
            fitted = self._interval_for(y, slope, point=point, noise_factor=factor)
            # The averaged (tighter) interval is only valid while the newest raw
            # sample agrees with the trend; after a step or a bend, keep the raw
            # sample's interval as well.
            agree = abs(y - point) <= (self.a.noise_k * self._noise_sigma() * math.sqrt(1.0 + factor ** 2)
                                       + self.model.resolution)
            interval = fitted if agree else fitted.hull(self._interval_for(y, slope))
        health, trusted = "ok", True

        if self.last_step_implausible and len(self.good) >= 2:
            # A step larger than physics allows is either a glitch or real. Keep
            # both hypotheses: the reading as reported, and the largest plausible
            # step towards it. This stays monotone: a more extreme reading never
            # yields a less extreme interval.
            (t_prev, prev), (t_new, _) = list(self.good)[-2:]
            plausible = prev + math.copysign(self._jump_bound(t_new - t_prev), y - prev)
            interval = interval.hull(self._interval_for(plausible, 0.0, use_inverse=False))
            health = "jump"

        tol = 2.0 * max(m.resolution, 1e-9)
        if y < m.lo - tol or y > m.hi + tol:
            return ProbeEstimate(self.name, self.type, "out_of_range", False, self.last_value, full, 0.0, age)

        measured, gap = None, False
        if self.last_status != "good" or age > 0:
            health = self.last_status if self.last_status in ("stale", "missing") else "stale"
            trusted = False
            if age > a.stale_trust_ticks:
                interval = full
            else:
                measured, gap = interval, True
                spread = a.max_rate_per_tick.get(self.type, INF) * age
                interval = Interval(interval.lo - spread, interval.hi + spread)
        elif self.stuck():
            health, trusted, interval = "stuck", False, full

        def clamp(iv: Interval) -> Interval:
            lo = min(max(iv.lo, m.lo), m.hi)
            return Interval(lo, max(min(iv.hi, m.hi), lo))
        return ProbeEstimate(self.name, self.type, health, trusted, self.last_value, clamp(interval), slope, age,
                             measured=None if measured is None else clamp(measured), gap=gap)


# ---------------------------------------------------------------------------
# Plant
# ---------------------------------------------------------------------------

@dataclass
class _RackState:
    zero_streak: int = 0
    verified_empty: bool = False
    last_entry_tick: int | None = None
    last_fire_event_tick: int | None = None
    fire: FireLevel = FireLevel.NONE
    fire_quiet_ticks: int = 0
    suspect_until: int | None = None     # SUSPECTED is held through this tick
    measured_suspect_until: int | None = None   # the same for the measured-only fire level
    dose_hi: float = 0.0
    last_dose_tick: int | None = None
    mismatch: dict[str, int] = field(default_factory=dict)
    committed: dict[str, Any] = field(default_factory=dict)   # DERIVED fields as of the previous tick

    # Fields computed from the samples. Each poll of a tick recomputes them from
    # their committed value at the end of the previous tick, so polling one tick
    # k times gives the same belief as polling it once (with the latest data).
    # The event fields (last_entry_tick, last_fire_event_tick) are not restored:
    # an event that arrives between two polls of a tick must not be lost.
    DERIVED = ("zero_streak", "verified_empty", "fire", "fire_quiet_ticks", "suspect_until",
               "measured_suspect_until", "dose_hi", "last_dose_tick", "mismatch")

    def commit(self) -> None:
        self.committed = {f: copy.copy(getattr(self, f)) for f in self.DERIVED}

    def restore(self) -> None:
        for f, v in self.committed.items():
            setattr(self, f, copy.copy(v))


def predict_evacuation_ticks(occupancy: float, gain: float, a: Assumptions, floor: float,
                             horizon: int = 200) -> float:
    """Ticks until ``max(occupancy, proximity truth)`` drops below ``floor``.

    A forward rollout of the occupancy model under the current egress drive
    (look-ahead in the sense of Black-Box Simplex). ``inf`` if nobody leaves.
    """
    if occupancy < floor:
        return 0.0
    if gain <= 0.0:
        return INF
    target = occ = prox = occupancy
    prox_rate = 1.0 - math.exp(-1.2 * a.physics_dt_seconds)
    for t in range(1, horizon + 1):
        target *= 1.0 - min(1.0, gain)
        occ += (target - occ) * a.occupancy_smoothing
        prox += (occ - prox) * prox_rate
        if max(occ, prox) < floor:
            return float(t)
    return INF


class PlantEstimator:
    """Maintains sensor histories and produces a ``PlantBelief`` per update."""

    def __init__(self, spec: PlantSpec, assumptions: Assumptions | None = None,
                 fire_criteria: FireCriteria | None = None, use_events: bool = True):
        self.spec = spec
        self.a = assumptions or assumptions_for_profile(spec.realism_profile)
        self.fc = fire_criteria or FireCriteria()
        self.use_events = use_events
        self.resets = 0
        self.reset()

    def reset(self) -> None:
        """Forget all history, e.g. after the plant was reset (its tick counter went back)."""
        self.tracks: dict[str, SensorTrack] = {}
        for rack in self.spec.racks:
            for pos in POSITIONS:
                for stype, model in self.spec.sensors.items():
                    name = self.spec.sensor_name(rack, pos, stype)
                    self.tracks[name] = SensorTrack(name, stype, model, self.a)
        self.racks: dict[int, _RackState] = {r: _RackState() for r in self.spec.racks}
        self.last_tick: int | None = None
        self._advance = 1

    def clone(self) -> "PlantEstimator":
        """Independent copy of the mutable state (the immutable spec is shared).

        Lets a caller ask what-if questions, e.g. how the belief would change if
        the next sample looked a certain way, without disturbing the live estimator.
        """
        memo = {id(self.spec): self.spec, id(self.a): self.a, id(self.fc): self.fc}
        for track in self.tracks.values():
            memo[id(track.model)] = track.model
        return copy.deepcopy(self, memo)

    # -- events ----------------------------------------------------------------
    def observe_events(self, events: Iterable[Mapping[str, Any]], tick: int) -> None:
        """Feed *new* world events. They can only raise risk, never clear it."""
        if not self.use_events:
            return
        for ev in events:
            rack = ev.get("rack_id")
            if rack not in self.racks:
                continue
            name = ev.get("event")
            if name in ENTRY_EVENTS:
                self.racks[rack].last_entry_tick = tick
            elif name in FIRE_EVENTS:
                self.racks[rack].last_fire_event_tick = tick

    # -- main update -------------------------------------------------------------
    def update(self, readings_payload: Mapping[str, Any], actuators_payload: Mapping[str, Any] | None = None,
               tick: int | None = None) -> PlantBelief:
        started = time.perf_counter()
        readings = readings_payload.get("readings", {})
        quality = readings_payload.get("quality", {})
        sample_ticks = [q.get("sample_tick") for q in quality.values()
                        if q and q.get("status") == "good" and q.get("sample_tick") is not None]
        newest = max(sample_ticks) if sample_ticks else (self.last_tick or 0)
        now = newest if tick is None else int(tick)
        if self.last_tick is not None and now < self.last_tick - 1:
            # The plant's clock went backwards: an episode start or a controller
            # restart. Old history would make every new sample look outdated.
            self.reset()
            self.resets += 1
        # Hysteresis (empty dwell, verified-empty, fire clear, suspicion hold,
        # actuator mismatch, dose) advances per plant tick, not per call. A live
        # monitor polls several times per tick; counting calls verified a rack
        # empty from a single sample. The first call of a new tick commits the
        # per-rack state; later calls of the same tick restart from it.
        self._advance = 1 if (self.last_tick is None or now > self.last_tick) else 0
        for st in self.racks.values():
            if self._advance:
                st.commit()
            else:
                st.restore()
        input_age = max(0, now - newest)

        for name, track in self.tracks.items():
            track.ingest(now, readings.get(name), quality.get(name))

        details = (actuators_payload or {}).get("details", {})
        th = self.spec.thresholds
        partial: dict[int, dict[str, Any]] = {}
        for rack in self.spec.racks:
            partial[rack] = self._rack_core(rack, now, details)

        beliefs: dict[int, RackBelief] = {}
        for rack in self.spec.racks:
            beliefs[rack] = self._rack_finish(rack, now, partial, th)
        self.last_tick = now
        return PlantBelief(now, beliefs, input_age, (time.perf_counter() - started) * 1000.0)

    # -- per rack, first pass: intervals, occupancy, fire ------------------------
    def _rack_core(self, rack: int, now: int, details: Mapping[str, Any]) -> dict[str, Any]:
        spec, a, st = self.spec, self.a, self.racks[rack]
        probes: dict[str, ProbeEstimate] = {}
        values: dict[str, Interval] = {}
        measured: dict[str, Interval] = {}
        gaps_covered = True

        def combine(stype: str, ivs: list[Interval]) -> Interval:
            if stype in LOW_IS_BAD:
                return Interval(min(iv.lo for iv in ivs), min(iv.hi for iv in ivs))
            return Interval(max(iv.lo for iv in ivs), max(iv.hi for iv in ivs))

        for stype in spec.sensor_types:
            ests = [self.tracks[spec.sensor_name(rack, pos, stype)].estimate(now) for pos in POSITIONS]
            for e in ests:
                probes[e.name] = e
            values[stype] = combine(stype, [e.interval for e in ests])
            # Measured bounds use only probes with readings: a dead, stuck or
            # out-of-range probe shows nothing (its ignorance is ``gaps_covered``).
            usable = [e.measured_interval for e in ests if e.trusted or e.gap]
            if not usable:
                m = self.tracks[ests[0].name].model
                quiet = m.hi if stype in LOW_IS_BAD else m.lo
                usable = [Interval(quiet, quiet)]
            measured[stype] = combine(stype, usable)
            if stype in HAZARD_TYPES:
                lacking = [e for e in ests if not e.trusted]
                if lacking and (len(lacking) == len(ests) or not all(e.gap for e in lacking)):
                    gaps_covered = False
        untrusted = tuple(sorted(e.name for e in probes.values() if not e.trusted))
        reasons: list[str] = []

        # Occupancy ------------------------------------------------------------
        floor = spec.thresholds.get("presence_floor", spec.scoring.get("presence_floor", 0.05))
        prox = [probes[spec.sensor_name(rack, pos, "proximity")] for pos in POSITIONS]
        # Hysteresis. *Entering* VERIFIED_EMPTY needs both probes trusted and below
        # the detection floor. *Staying* tolerates (a) a blip up to 2 sigma above
        # the floor (noise reaches that with ~3e-5 probability per sample) and (b)
        # one probe briefly stale or missing (<= stale_trust_ticks) while the other
        # probe of the same aisle is trusted and clean. Without this, every noise
        # blip or 2-4 tick sensor dropout revokes verification and makes the
        # decisions that depend on it (gas release/abort) chatter.
        if st.verified_empty:
            margin = 2.0 * a.sigma("proximity")
            trusted = [p for p in prox if p.trusted]
            brief = all(p.trusted or (p.health in ("stale", "missing") and p.age <= a.stale_trust_ticks)
                        for p in prox)
            prox_trusted = bool(trusted) and brief
            prox_zero = all(p.value is not None and p.value < floor + margin for p in trusted)
        else:
            prox_trusted = all(p.trusted for p in prox)
            prox_zero = all(p.value is not None and p.value < floor for p in prox)
        st.zero_streak = st.zero_streak + 1 if (prox_trusted and prox_zero) else 0
        entry_recent = st.last_entry_tick is not None and now - st.last_entry_tick <= a.entry_hold_ticks
        entry_blocks_verify = (st.last_entry_tick is not None
                               and now - st.last_entry_tick <= a.entry_hold_ticks + a.empty_dwell_ticks)
        prox_iv = values["proximity"]
        if prox_iv.lo >= floor or entry_recent:
            occupancy = Occupancy.OCCUPIED
            reasons.append("occupied: " + ("entry event" if entry_recent else f"proximity >= {prox_iv.lo:.2f}"))
        elif prox_trusted and st.zero_streak >= a.empty_dwell_ticks and not entry_blocks_verify:
            occupancy = Occupancy.VERIFIED_EMPTY
        else:
            occupancy = Occupancy.POSSIBLY_OCCUPIED
            if not prox_trusted:
                reasons.append("possibly occupied: proximity probe untrusted")
            elif st.zero_streak < a.empty_dwell_ticks:
                reasons.append(f"possibly occupied: clear for {st.zero_streak}/{a.empty_dwell_ticks} ticks")
        st.verified_empty = occupancy == Occupancy.VERIFIED_EMPTY
        if occupancy == Occupancy.VERIFIED_EMPTY:
            occ_hi = 0.0
        elif not prox_trusted or entry_recent:
            occ_hi = 1.0
        else:
            occ_hi = min(1.0, max(prox_iv.hi, floor))

        # Fire -------------------------------------------------------------------
        fire, evidence = self._fire_level(rack, now, values, probes)
        fire_measured = self._fire_level_measured(rack, now, measured, probes)

        # Actuators ------------------------------------------------------------
        acts: dict[str, ActuatorView] = {}
        for atype in spec.actuator_types:
            name = spec.actuator_name(rack, atype)
            d = details.get(name)
            if d is None:
                continue
            commanded, effective = float(d.get("commanded", 0.0)), float(d.get("effective", 0.0))
            mismatch = st.mismatch.get(name, 0) + 1 if abs(commanded - effective) >= 0.5 else 0
            st.mismatch[name] = mismatch
            faulted = bool(d.get("faulted", False))
            allowance = int(a.actuator_response_ticks.get(atype, 2)) + 2
            acts[atype] = ActuatorView(commanded, effective, faulted, float(d.get("health", 1.0)),
                                       mismatch, faulted or mismatch > allowance)
        door = acts.get("door_lock")
        door_locked_possible = door is None or door.effective >= 0.5 or door.commanded >= 0.5
        egress_gain = 0.0
        if door is not None and door.effective < 0.5:
            egress_gain = sum(g * acts[t].effective for t, g in a.egress_gain.items() if t in acts)
        power = values["power"]
        return {
            "values": values, "probes": probes, "untrusted": untrusted, "reasons": reasons,
            "occupancy": occupancy, "occ_hi": occ_hi, "fire": fire, "evidence": evidence,
            "measured": measured, "fire_measured": fire_measured, "gaps_covered": gaps_covered,
            "actuators": acts, "door_locked_possible": door_locked_possible, "egress_gain": egress_gain,
            "energized_possible": power.hi > 0.5, "energized_certain": power.lo > 0.5,
            "floor": floor,
        }

    def _fire_indicators(self, rack: int, now: int, v: Mapping[str, Interval],
                         probes: Mapping[str, ProbeEstimate]) -> tuple[list[str], set[str]]:
        """Fire indicators that the bounds ``v`` allow (pure: no state change)."""
        fc, st, spec = self.fc, self.racks[rack], self.spec
        t_fire = fc.temperature if fc.temperature is not None else spec.thresholds["lethal_temperature"]
        possible: list[str] = []
        certain_families: set[str] = set()
        T, S, C, O, G = v["temperature"], v["smoke"], v["co2"], v["oxygen"], v["gas_agent"]

        if S.hi >= fc.smoke:
            possible.append(f"smoke<= {S.hi:.1f}")
            if S.lo >= fc.smoke:
                certain_families.add("smoke")
        if T.hi >= t_fire:
            possible.append(f"temp<= {T.hi:.0f}")
            if T.lo >= t_fire:
                certain_families.add("temperature")
        if C.hi >= fc.co2:
            possible.append(f"co2<= {C.hi:.0f}")
            if C.lo >= fc.co2:
                certain_families.add("co2")
        ror = max((p.slope for p in probes.values() if p.sensor_type == "temperature" and p.trusted), default=0.0)
        if ror >= fc.ror_per_tick and T.lo >= fc.ror_min_temperature:
            possible.append(f"temp rising {ror:.1f}/tick")
            certain_families.add("temperature")
        if O.hi <= fc.oxygen_drop and G.hi < fc.quiet_gas_agent:
            possible.append(f"o2 >= {O.lo:.1f} without agent")
            certain_families.add("oxygen")
        if st.last_fire_event_tick is not None and now - st.last_fire_event_tick <= self.a.entry_hold_ticks:
            possible.append("fire event")
        return possible, certain_families

    def _fire_level_measured(self, rack: int, now: int, v: Mapping[str, Interval],
                             probes: Mapping[str, ProbeEstimate]) -> FireLevel:
        """Fire level on measured bounds only. Call after ``_fire_level`` (uses its CONFIRMED state).

        CONFIRMED needs certain bounds, which a gap only loosens, so a CONFIRMED
        fire is always measured. SUSPECTED is held like the main level.
        """
        st = self.racks[rack]
        possible, certain = self._fire_indicators(rack, now, v, probes)
        if st.fire == FireLevel.CONFIRMED or len(certain) >= 2:
            return FireLevel.CONFIRMED
        if possible:
            st.measured_suspect_until = now + self.fc.suspect_hold_ticks
            return FireLevel.SUSPECTED
        if st.measured_suspect_until is not None and now <= st.measured_suspect_until:
            return FireLevel.SUSPECTED
        return FireLevel.NONE

    def _fire_level(self, rack: int, now: int, v: Mapping[str, Interval],
                    probes: Mapping[str, ProbeEstimate]) -> tuple[FireLevel, tuple[str, ...]]:
        fc, st = self.fc, self.racks[rack]
        possible, certain_families = self._fire_indicators(rack, now, v, probes)

        if len(certain_families) >= 2:
            level = FireLevel.CONFIRMED
            st.fire, st.fire_quiet_ticks = FireLevel.CONFIRMED, 0
        elif st.fire == FireLevel.CONFIRMED:
            st.fire_quiet_ticks = 0 if possible else st.fire_quiet_ticks + 1
            if st.fire_quiet_ticks >= self.a.fire_clear_ticks:
                st.fire = FireLevel.NONE
                level = FireLevel.SUSPECTED if possible else FireLevel.NONE
            else:
                level = FireLevel.CONFIRMED
        else:
            level = FireLevel.SUSPECTED if possible else FireLevel.NONE

        if level == FireLevel.SUSPECTED:
            st.suspect_until = now + fc.suspect_hold_ticks
        elif level == FireLevel.NONE and st.suspect_until is not None and now <= st.suspect_until:
            level = FireLevel.SUSPECTED
            possible.append("holding suspicion")
        evidence = tuple(possible) + tuple(f"certain:{f}" for f in sorted(certain_families))
        return level, evidence

    # -- per rack, second pass: neighbours, harm outlook --------------------------
    def _rack_finish(self, rack: int, now: int, partial: Mapping[int, dict[str, Any]],
                     th: Mapping[str, float]) -> RackBelief:
        a, st, p = self.a, self.racks[rack], partial[rack]
        values = p["values"]
        T, S, C, O, G = values["temperature"], values["smoke"], values["co2"], values["oxygen"], values["gas_agent"]
        reasons: list[str] = list(p["reasons"])

        def side_hazardous(nb: int) -> bool:
            q = partial.get(nb)
            if q is None:
                return False
            return q["fire"] >= FireLevel.SUSPECTED or q["values"]["smoke"].hi >= th["trapped_neighbor_smoke"]

        boxed_in = rack - 1 in partial and rack + 1 in partial and side_hazardous(rack - 1) and side_hazardous(rack + 1)
        trapped_possible = bool(p["door_locked_possible"] or boxed_in)

        sev_hi_terms = severity_terms(th, T.hi, O.lo, G.hi, S.hi, C.hi)
        M = p["measured"]
        sev_m_terms = severity_terms(th, M["temperature"].hi, M["oxygen"].lo, M["gas_agent"].hi,
                                     M["smoke"].hi, M["co2"].hi)
        sev_lo_terms = severity_terms(th, T.lo, O.hi, G.lo, S.lo, C.lo)
        sev_hi, sev_lo = sum(sev_hi_terms.values()), sum(sev_lo_terms.values())
        instant = T.hi >= th["collapse_temperature"] or S.hi >= th["poisoning_smoke"]

        occ_hi = p["occ_hi"]
        mult = float(self.spec.scoring.get("trapped_multiplier", 2.0)) if trapped_possible else 1.0
        rate = occ_hi * sev_hi * a.physics_dt_seconds * mult
        if st.last_dose_tick is None or now > st.last_dose_tick:
            steps = 1 if st.last_dose_tick is None else now - st.last_dose_tick
            st.dose_hi += rate * steps
            st.last_dose_tick = now
        fatal = float(self.spec.scoring.get("fatal_dose", 20.0))
        if p["occupancy"] != Occupancy.VERIFIED_EMPTY and instant:
            ticks_to_fatal = 0.0
        elif rate > 0:
            ticks_to_fatal = max(0.0, (fatal - st.dose_hi) / rate)
        else:
            ticks_to_fatal = INF

        temp_slope = max((e.slope for e in p["probes"].values() if e.sensor_type == "temperature"), default=0.0)
        if T.hi >= th["collapse_temperature"]:
            ticks_to_collapse = 0.0
        elif temp_slope > 0:
            ticks_to_collapse = (th["collapse_temperature"] - T.hi) / temp_slope
        else:
            ticks_to_collapse = INF

        evac = predict_evacuation_ticks(occ_hi, p["egress_gain"], a, p["floor"])

        # Fire source vs. exposure: heat and smoke spread along the row, so fire
        # conditions alone do not say where the fire is. A rack is the likely
        # source if a fire event names it, or if it shows fire conditions and is
        # the hottest among its neighbours.
        source, basis = False, ""
        event_recent = st.last_fire_event_tick is not None and now - st.last_fire_event_tick <= 4 * a.entry_hold_ticks
        if p["fire"] >= FireLevel.SUSPECTED:
            neighbour_hi = [partial[nb]["values"]["temperature"].hi for nb in (rack - 1, rack + 1) if nb in partial]
            t_fire = self.fc.temperature if self.fc.temperature is not None else th["lethal_temperature"]
            if event_recent:
                source, basis = True, "fire event"
            elif T.hi >= t_fire and T.hi >= max(neighbour_hi, default=-INF):
                source, basis = True, "hottest rack among neighbours"
        if p["fire"] >= FireLevel.SUSPECTED:
            reasons.append(f"fire {p['fire'].name}{' (source: ' + basis + ')' if source else ' (exposure)'}: "
                           + ", ".join(p["evidence"]))
        if sev_hi > 0 and p["occupancy"] != Occupancy.VERIFIED_EMPTY:
            reasons.append(f"hazard {'+'.join(sorted(sev_hi_terms))}, fatal in >= {ticks_to_fatal:.0f} ticks")
        if trapped_possible and p["occupancy"] != Occupancy.VERIFIED_EMPTY:
            reasons.append("egress blocked: " + ("door lock" if p["door_locked_possible"] else "hazard on both sides"))
        unresponsive = [k for k, v in p["actuators"].items() if v.unresponsive]
        if unresponsive:
            reasons.append("actuator not following command: " + ", ".join(unresponsive))

        return RackBelief(
            rack_id=rack, tick=now, values=values, probes=p["probes"],
            occupancy=p["occupancy"], occupancy_hi=occ_hi,
            fire=p["fire"], fire_evidence=p["evidence"], fire_source=source, fire_source_basis=basis,
            severity_lo=sev_lo, severity_hi=sev_hi, hazards_possible=tuple(sorted(sev_hi_terms)),
            instant_fatal_possible=instant, trapped_possible=trapped_possible,
            dose_hi=st.dose_hi, ticks_to_fatal=ticks_to_fatal, ticks_to_collapse=ticks_to_collapse,
            energized_possible=p["energized_possible"], energized_certain=p["energized_certain"],
            door_locked_possible=p["door_locked_possible"], egress_gain=p["egress_gain"], evac_ticks=evac,
            actuators=p["actuators"], untrusted=p["untrusted"], reasons=tuple(reasons),
            fire_measured=p["fire_measured"], severity_hi_measured=sum(sev_m_terms.values()),
            hazards_measured=tuple(sorted(sev_m_terms)), gaps_covered=p["gaps_covered"],
        )
