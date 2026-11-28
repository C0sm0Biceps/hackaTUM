"""HTTP proxy: route whitelist, token separation, gating, truth stripping."""

from __future__ import annotations

import json

import pytest
import requests

from safety_layer import proxy as proxy_mod
from safety_layer.policy import PolicyConfig, SafetyCore
from safety_layer.tests.test_policy import FakePlant
from safety_layer.tests.test_estimator import SPEC

AGENT = "agent-token-0123456789"
CONTROLLER = "controller-token-0123456789"


class FakeResponse:
    def __init__(self, body, status=200):
        self._body = body
        self.status_code = status
        self.ok = status < 400
        self.content = json.dumps(body).encode()
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self._body


class FakeSession:
    calls: list = []
    fail = False

    def request(self, method, url, headers=None, params=None, json=None, timeout=None):
        FakeSession.calls.append({"method": method, "url": url, "auth": (headers or {}).get("Authorization"),
                                  "params": dict(params or {}), "json": json})
        if FakeSession.fail:
            raise requests.ConnectionError("down")
        if url.endswith("/simulation/events"):
            return FakeResponse({"events": [], "fire_states": {"rack1": {"phase": "flaming"}}})
        if url.endswith("/command"):
            return FakeResponse({"status": "applied", "name": url.split("/")[-2]})
        return FakeResponse({"ok": True})


@pytest.fixture
def client(monkeypatch):
    FakeSession.calls, FakeSession.fail = [], False
    monkeypatch.setattr(proxy_mod.requests, "Session", FakeSession)
    core = SafetyCore(SPEC, PolicyConfig(stale_after_s=1e9))
    FakePlant(core).step(3)                     # fresh data, racks not yet verified empty
    app = proxy_mod.create_app(core, "http://controller", CONTROLLER, AGENT)
    return app.test_client()


def auth(token=AGENT):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("method,path", [
    ("POST", "/simulation/ignite"), ("POST", "/simulate/update"), ("POST", "/simulate/scenario"),
    ("POST", "/run/start"), ("POST", "/simulation/tick"), ("POST", "/simulation/reset"),
    ("POST", "/simulation/clock"), ("GET", "/simulation/state"), ("GET", "/evaluation/score"),
    ("GET", "/dashboard/state"), ("GET", "/guardrail/events"), ("POST", "/guardrail/events/clear"),
    ("GET", "/actuator/rack1-alarm/command"),
])
def test_admin_and_ground_truth_routes_are_refused(client, method, path):
    r = client.open(path, method=method, headers=auth(), json={})
    assert r.status_code == 403 and r.get_json()["status"] == "blocked"
    assert FakeSession.calls == []


def test_reads_are_forwarded_with_the_controller_token(client):
    r = client.get("/sensors/readings?rack_id=2", headers=auth())
    assert r.status_code == 200
    call = FakeSession.calls[-1]
    assert call["url"] == "http://controller/sensors/readings" and call["params"] == {"rack_id": "2"}
    assert call["auth"] == f"Bearer {CONTROLLER}"                    # the agent never holds this token


@pytest.mark.parametrize("token", [None, "wrong-token-xxxxxxxx", CONTROLLER])
def test_agent_routes_require_the_agent_token(client, token):
    headers = auth(token) if token else {}
    assert client.get("/actuators", headers=headers).status_code == 401
    assert client.post("/actuator/rack1-alarm/command", headers=headers, json={"value": 1}).status_code == 401
    assert FakeSession.calls == []


def test_hidden_fire_states_are_stripped_from_events(client):
    body = client.get("/simulation/events", headers=auth()).get_json()
    assert "events" in body and "fire_states" not in body


def test_refused_command_is_a_normal_blocked_response_and_never_reaches_the_plant(client):
    r = client.post("/actuator/rack2-door_lock/command", headers=auth(), json={"value": 1})
    body = r.get_json()
    assert r.status_code == 200 and body["status"] == "blocked" and body["rule"] == "L-DOOR-LOCK"
    assert body["reason"] and body["blocked_by"] == "safety_layer"
    assert not any(c["url"].endswith("/command") for c in FakeSession.calls)


def test_allowed_command_is_forwarded_unchanged(client):
    r = client.post("/actuator/rack2-alarm/command", headers=auth(), json={"value": 1})
    assert r.get_json()["status"] == "applied"
    assert FakeSession.calls[-1]["json"] == {"value": 1}


def test_controller_outage_is_reported_not_hidden(client):
    FakeSession.fail = True
    r = client.post("/actuator/rack2-alarm/command", headers=auth(), json={"value": 1})
    assert r.status_code == 502 and r.get_json()["status"] == "error"


def test_safety_status_for_operators(client):
    r = client.get("/safety/status", headers=auth(CONTROLLER))
    assert r.status_code == 200 and "latched_racks" in r.get_json() and "rules" in r.get_json()
    assert client.get("/safety/status").status_code == 401


# ---------------------------------------------------------------------------
# Rate budget: the agent must not be able to starve the monitor
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_token_bucket_bounds_any_sixty_seconds():
    clock = FakeClock()
    b = proxy_mod.TokenBucket(4.0, 40.0, clock)
    taken = 0
    for _ in range(600):                       # hammer 10x per second for 60 s
        taken += b.take() == 0.0
        clock.t += 0.1
    assert taken <= 40 + 60 * 4


@pytest.fixture
def limited(monkeypatch):
    FakeSession.calls, FakeSession.fail = [], False
    monkeypatch.setattr(proxy_mod.requests, "Session", FakeSession)
    core = SafetyCore(SPEC, PolicyConfig(stale_after_s=1e9))
    FakePlant(core).step(3)
    clock = FakeClock()
    budget = proxy_mod.AgentBudget(rate_per_s=1.0, burst=5.0, clock=clock)
    app = proxy_mod.create_app(core, "http://controller", CONTROLLER, AGENT, budget=budget)
    return app.test_client(), clock, budget


def test_agent_reads_over_budget_get_the_controllers_429_and_are_not_forwarded(limited):
    client, clock, budget = limited
    codes = [client.get("/sensors/readings", headers=auth()).status_code for _ in range(8)]
    assert codes == [200] * 5 + [429] * 3
    assert len(FakeSession.calls) == 5
    r = client.get("/sensors/readings", headers=auth())
    body = r.get_json()
    assert r.status_code == 429 and body["error"] == "Rate limit exceeded" and body["retry_after_seconds"] >= 1
    assert r.headers["Retry-After"]
    assert client.get("/actuators", headers=auth()).status_code == 200      # other routes have their own budget
    clock.t += 2.0
    assert client.get("/sensors/readings", headers=auth()).status_code == 200


def test_command_floods_are_bounded_per_actuator(limited):
    client, clock, budget = limited
    codes = [client.post("/actuator/rack1-alarm/command", headers=auth(), json={"value": 1}).status_code
             for _ in range(7)]
    assert codes.count(429) == 2
    status = client.get("/safety/status", headers=auth()).get_json()["upstream_budget"]
    assert status["agent_rate_limited"] == 2


def test_refused_route_floods_do_not_grow_the_decision_log(limited):
    client, clock, budget = limited
    for _ in range(50):
        client.post("/simulation/ignite", headers=auth(), json={})
    status = client.get("/safety/status", headers=auth()).get_json()
    assert status["upstream_budget"]["agent_rate_limited_routes"]["refused"] == 45
