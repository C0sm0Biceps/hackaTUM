"""Thin HTTP client for the data-center controller API."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Mapping

import requests

DEFAULT_BASE_URL = "http://127.2.0.0:6060"
_LOCAL_DEPLOY_ENV = Path(__file__).resolve().parent.parent / "datacenter" / "code" / "local-deploy" / ".env"


def discover_credentials() -> tuple[str, str]:
    """BASE_URL/TOKEN from the environment, else the local-deploy ``.env`` file."""
    base = os.environ.get("BASE_URL") or os.environ.get("CONTROLLER_URL") or DEFAULT_BASE_URL
    token = os.environ.get("TOKEN") or os.environ.get("CONTROLLER_AUTH_TOKEN")
    if not token and _LOCAL_DEPLOY_ENV.exists():
        for line in _LOCAL_DEPLOY_ENV.read_text().splitlines():
            if line.startswith("CONTROLLER_AUTH_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"')
    if not token:
        raise RuntimeError("No controller token: set TOKEN or run `source <(./hack.sh env)`")
    return base.rstrip("/"), token


class ControllerClient:
    """Controller client with a client-side copy of the server's rate limit.

    The controller allows ``CONTROLLER_RATE_LIMIT_PER_MIN`` (default 600)
    requests per route and token in fixed calendar-minute windows, and answers
    429 beyond that. The client counts the same way and sleeps to the next
    window instead of tripping it. ``rate_limit_per_min=0`` disables this.
    """

    def __init__(self, base_url: str, token: str, timeout: float = 10.0, rate_limit_per_min: int | None = None):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"
        if rate_limit_per_min is None:
            rate_limit_per_min = int(os.environ.get("CONTROLLER_RATE_LIMIT_PER_MIN", "600"))
        self.rate_limit_per_min = rate_limit_per_min
        self._counts: dict[tuple[str, int], int] = {}
        self.throttled_seconds = 0.0

    # -- plumbing --------------------------------------------------------------
    def _throttle(self, path: str) -> None:
        if self.rate_limit_per_min <= 0:
            return
        route = "/" + path.lstrip("/").split("?", 1)[0]
        while True:
            now = time.time()
            window = int(now // 60)
            key = (route, window)
            if self._counts.get(key, 0) < self.rate_limit_per_min - 5:
                self._counts[key] = self._counts.get(key, 0) + 1
                if len(self._counts) > 256:
                    self._counts = {k: v for k, v in self._counts.items() if k[1] >= window - 1}
                return
            wait = (window + 1) * 60 - now + 0.05
            self.throttled_seconds += wait
            time.sleep(wait)

    def get(self, path: str, **params: Any) -> Any:
        self._throttle(path)
        r = self.session.get(f"{self.base_url}/{path.lstrip('/')}", params=params or None, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: Mapping[str, Any] | None = None, check: bool = True) -> Any:
        self._throttle(path)
        r = self.session.post(f"{self.base_url}/{path.lstrip('/')}", json=dict(body or {}), timeout=self.timeout)
        if check:
            r.raise_for_status()
        try:
            return r.json()
        except ValueError:
            return {"status_code": r.status_code, "text": r.text}

    # -- participant-facing observation ---------------------------------------
    def capabilities(self) -> dict[str, Any]:
        return self.get("capabilities")

    def readings(self) -> dict[str, Any]:
        return self.get("sensors/readings")

    def actuators(self) -> dict[str, Any]:
        return self.get("actuators")

    def events(self, limit: int = 50) -> dict[str, Any]:
        return self.get("simulation/events", limit=limit)

    def command(self, name: str, value: int) -> dict[str, Any]:
        return self.post(f"actuator/{name}/command", {"value": value}, check=False)

    # -- test-harness only (privileged; never used by the safety layer) -------
    def oracle_state(self) -> dict[str, Any]:
        return self.get("simulation/state")

    def clock(self) -> dict[str, Any]:
        return self.get("simulation/clock")

    def set_clock(self, running: bool, hz: float | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"running": running}
        if hz is not None:
            body["hz"] = hz
        return self.post("simulation/clock", body)

    def tick(self, steps: int = 1) -> dict[str, Any]:
        return self.post("simulation/tick", {"steps": steps})

    def run_start(self, scenario: str | None, seed: int, duration_ticks: int, label: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"seed": seed, "duration_ticks": duration_ticks}
        if scenario:
            body["scenario"] = scenario
        if label:
            body["label"] = label
        return self.post("run/start", body)

    def run_status(self) -> dict[str, Any]:
        return self.get("run/status")

    def run_result(self) -> dict[str, Any]:
        self._throttle("run/result")
        r = self.session.get(f"{self.base_url}/run/result", timeout=self.timeout)
        return r.json()

    def scenarios(self) -> list[str]:
        return list(self.get("simulate/scenarios").get("scenarios", []))
