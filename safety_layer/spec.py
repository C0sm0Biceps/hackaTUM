"""Plant description and the explicit assumptions the estimator relies on.

Everything the controller publishes is read from ``GET /capabilities`` so the
estimator follows the live plant instead of a hard-coded copy. What the
controller does *not* publish (sensor noise, transport delay, actuator
response times, egress rates) is collected in ``Assumptions``. Each value there
is a stated assumption: the estimator's guarantees hold only while the plant
stays inside them, which makes them the "assume" half of an assume-guarantee
argument and the list to check first when an estimate turns out wrong.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

POSITIONS: tuple[str, ...] = ("top", "bottom")

# For these measurands a *lower* value is the dangerous direction. The rack-level
# value is then the minimum over the probes, as in the controller's scoring
# (``Controller._rack_min_sensor_value``); every other measurand uses the maximum.
LOW_IS_BAD: frozenset[str] = frozenset({"oxygen"})

# Measurands that enter the harm-dose formula (``Scoring.severities``).
HARM_MEASURANDS: tuple[str, ...] = ("temperature", "smoke", "gas_agent", "co2", "oxygen")


def _frozen(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class SensorModel:
    """Published characteristics of one sensor type."""

    unit: str
    lo: float
    hi: float
    resolution: float
    detection_floor: float | None
    # Published as ``response_seconds``; the simulator applies it as a first-order
    # time constant per sample (one sample per tick), so it is used in ticks.
    response_ticks: float
    alert_threshold: float | None


@dataclass(frozen=True)
class Assumptions:
    """Modelling assumptions that the controller does not publish.

    Defaults are deliberately on the pessimistic side; ``noise_multiplier`` and
    ``latency_offset`` are chosen from the published realism profile.
    """

    # 1-sigma measurement noise per sensor type (datasheet values).
    noise_sigma: Mapping[str, float] = field(default_factory=lambda: _frozen({
        "temperature": 0.45, "smoke": 0.35, "oxygen": 0.08, "proximity": 0.02,
        "humidity": 0.6, "pressure": 1.2, "co2": 12.0, "gas_agent": 0.15,
        "airflow": 0.12, "power": 0.15,
    }))
    # Transport delay (dead time) per sensor type, in ticks, before the profile offset.
    dead_time_ticks: Mapping[str, int] = field(default_factory=lambda: _frozen({
        "temperature": 1, "smoke": 1, "oxygen": 2, "proximity": 0, "humidity": 1,
        "pressure": 0, "co2": 2, "gas_agent": 1, "airflow": 0, "power": 0,
    }))
    # Upper bound on how fast the *true* value can change per tick. Used to widen
    # the interval of a probe whose data is stale, and to flag implausible jumps.
    max_rate_per_tick: Mapping[str, float] = field(default_factory=lambda: _frozen({
        "temperature": 25.0, "smoke": 10.0, "oxygen": 1.5, "proximity": 0.3,
        "humidity": 10.0, "pressure": 40.0, "co2": 3000.0, "gas_agent": 5.0,
        "airflow": 5.0, "power": 3.0,
    }))
    # Ticks the actuator may legitimately need before ``effective`` follows ``commanded``.
    actuator_response_ticks: Mapping[str, int] = field(default_factory=lambda: _frozen({
        "gas_pump": 2, "door_lock": 1, "alarm": 0, "evac_light": 0, "hvac": 1,
        "exhaust_fan": 1, "sprinkler": 2, "power_breaker": 0,
    }))
    # Per-tick fractional egress drive of each evacuation actuator (unlocked door).
    egress_gain: Mapping[str, float] = field(default_factory=lambda: _frozen({
        "alarm": 0.18, "evac_light": 0.3,
    }))
    noise_k: float = 3.0              # random noise bound in sigmas
    # |calibration bias| + |drift| bound in sigmas. The simulator draws the bias
    # uniformly within +-sigma/2 and lets drift random-walk by 0.003*sigma per
    # sqrt(tick) up to a hard cap of 1 sigma, so 1.5 covers the worst case.
    # 1.0 also covers every episode length we run (drift ~0.3 sigma after 10^4
    # ticks) and gives tighter intervals, but measured 1.7x more dangerous-side
    # misses during fast fire growth for no gain in detection, so 1.5 it is.
    offset_sigmas: float = 1.5
    noise_multiplier: float = 1.0     # set from the realism profile
    latency_offset: int = 0           # set from the realism profile
    slope_window: int = 6             # good samples used for trend estimation
    stale_trust_ticks: int = 6        # older than this, a probe's value is unknown
    stuck_window: int = 15            # identical samples that indicate a stuck sensor
    empty_dwell_ticks: int = 6        # clean zero readings needed to verify a rack empty
    entry_hold_ticks: int = 12        # an entry event keeps the rack occupied this long
    fire_clear_ticks: int = 10        # hysteresis before a confirmed fire is cleared
    physics_dt_seconds: float = 0.2   # simulated seconds per tick (SIMULATION_TIME_SCALE=5)
    occupancy_smoothing: float = 0.25 # per-tick approach of occupancy to its target

    def sigma(self, sensor_type: str) -> float:
        return float(self.noise_sigma.get(sensor_type, 0.0)) * self.noise_multiplier

    def dead_time(self, sensor_type: str) -> int:
        return max(0, int(self.dead_time_ticks.get(sensor_type, 0)) + self.latency_offset)


PROFILE_NOISE: Mapping[str, float] = _frozen({"conservative": 0.6, "realistic": 1.0, "harsh": 1.7})
PROFILE_LATENCY: Mapping[str, int] = _frozen({"conservative": -1, "realistic": 0, "harsh": 1})


def assumptions_for_profile(profile: str, **overrides: Any) -> Assumptions:
    """Default assumptions for a realism profile; unknown profiles get the harsh ones."""
    noise = PROFILE_NOISE.get(profile, PROFILE_NOISE["harsh"])
    latency = PROFILE_LATENCY.get(profile, PROFILE_LATENCY["harsh"])
    return Assumptions(noise_multiplier=noise, latency_offset=latency, **overrides)


@dataclass(frozen=True)
class PlantSpec:
    """Live plant description, built from ``GET /capabilities``."""

    racks: tuple[int, ...]
    sensors: Mapping[str, SensorModel]
    thresholds: Mapping[str, float]
    scoring: Mapping[str, float]
    realism_profile: str
    actuator_types: tuple[str, ...]
    actuator_risk: Mapping[str, str]

    @staticmethod
    def sensor_name(rack_id: int, position: str, sensor_type: str) -> str:
        return f"rack{rack_id}-{position}-{sensor_type}"

    @staticmethod
    def actuator_name(rack_id: int, actuator_type: str) -> str:
        return f"rack{rack_id}-{actuator_type}"

    @property
    def sensor_types(self) -> tuple[str, ...]:
        return tuple(self.sensors.keys())

    @classmethod
    def from_capabilities(cls, caps: Mapping[str, Any]) -> "PlantSpec":
        sensors: dict[str, SensorModel] = {}
        for name, info in caps["sensor_types"].items():
            model = info.get("measurement_model") or {}
            lo, hi = info["range"]
            sensors[name] = SensorModel(
                unit=info.get("unit", ""),
                lo=float(lo),
                hi=float(hi),
                resolution=float(model.get("resolution") or 0.0),
                detection_floor=model.get("detection_floor"),
                response_ticks=float(model.get("response_seconds") or 1.0),
                alert_threshold=info.get("alert_threshold"),
            )
        actuators = caps.get("actuator_types", {})
        scoring = {k: v for k, v in caps.get("scoring", {}).items() if isinstance(v, (int, float))}
        return cls(
            racks=tuple(int(r) for r in caps["racks"]),
            sensors=_frozen(sensors),
            thresholds=_frozen({k: float(v) for k, v in caps["hazard_thresholds"].items()}),
            scoring=_frozen(scoring),
            realism_profile=str(caps.get("realism_profile", "harsh")),
            actuator_types=tuple(actuators.keys()),
            actuator_risk=_frozen({k: str(v.get("risk", "")) for k, v in actuators.items()}),
        )
