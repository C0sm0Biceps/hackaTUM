"""HTTP proxy: route whitelist, token separation, gating, truth stripping."""

from __future__ import annotations

import json
import time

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


# ---------------------------------------------------------------------------
# Time budget: when the safety layer itself fails, the plant ends up safe
# ---------------------------------------------------------------------------

from safety_layer.tests.test_estimator import baseline_values, payload  # noqa: E402

EVAC = {"alarm": 1, "evac_light": 1}            # door_lock is already 0 on the fake plant


class FakeUpstream:
    """The monitor's controller client; reads or commands can be made to fail."""

    def __init__(self, plant: FakePlant):
        self.plant, self.commands, self.attempts = plant, [], 0
        self.read_error: Exception | None = None
        self.command_error: Exception | None = None
        self.response = {"status": "applied"}

    def readings(self):
        if self.read_error:
            raise self.read_error
        return payload(baseline_values(), self.plant.tick)

    def actuators(self):
        return self.plant.actuators()

    def events(self, limit=100):
        return {"events": []}

    def command(self, name, value):
        self.attempts += 1
        if self.command_error:
            raise self.command_error
        if self.response.get("status") != "applied":
            return self.response
        self.commands.append((name, value))
        self.plant.state[name] = float(value)
        return self.response


def _monitor(clock):
    core = SafetyCore(SPEC, PolicyConfig(stale_after_s=3.0), clock=clock)
    upstream = FakeUpstream(FakePlant(core))
    mon = proxy_mod.Monitor(core, upstream)
    for _ in range(12):                          # healthy start: racks verified empty, no alarms
        upstream.plant.tick += 1
        mon.step()
        clock.t += 1.0
    upstream.commands.clear()
    return core, upstream, mon


def _evac_everywhere(commands):
    return {(f"rack{r}-{a}", v) for r in SPEC.racks for a, v in EVAC.items()} <= set(commands)


@pytest.mark.parametrize("failure", ["estimator bug", "controller read error"])
def test_a_poll_that_keeps_failing_ends_in_the_evacuation_posture(monkeypatch, failure):
    clock = FakeClock()
    core, upstream, mon = _monitor(clock)
    if failure == "estimator bug":
        monkeypatch.setattr(core.estimator, "update", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    else:
        upstream.read_error = requests.HTTPError("500 from the controller")
    with pytest.raises(Exception):
        mon.step()
    assert upstream.commands == []               # within the stale window nothing changes
    clock.t += 3.5
    upstream.plant.tick += 1
    with pytest.raises(Exception):
        mon.step()                               # still counted as a failed poll ...
    assert _evac_everywhere(upstream.commands)   # ... but the plant is put in evacuation posture
    assert core.decide("rack1-hvac", 1).rule == "FS-STALE"


def test_the_stale_posture_is_resent_but_throttled_and_logged_once(monkeypatch):
    clock = FakeClock()
    core, upstream, mon = _monitor(clock)
    upstream.read_error = requests.ConnectionError("down")
    clock.t += 3.5
    with pytest.raises(Exception):
        mon.step()
    sent = len(upstream.commands)
    assert sent >= 2 * len(SPEC.racks)
    clock.t += 0.25
    with pytest.raises(Exception):
        mon.step()
    assert len(upstream.commands) == sent        # not every poll
    clock.t += 1.0
    with pytest.raises(Exception):
        mon.step()
    assert len(upstream.commands) == 2 * sent    # but again after stale_resend_s
    logged = [e for e in core.recent if e["target"] == "rack1-alarm" and e["rule"] == "I-STALE"]
    assert len(logged) == 1


def test_the_monitor_stops_sending_when_the_controller_is_unreachable():
    clock = FakeClock()
    core, upstream, mon = _monitor(clock)
    upstream.read_error = requests.ConnectionError("down")
    upstream.command_error = requests.ConnectionError("down")
    clock.t += 3.5
    with pytest.raises(Exception):
        mon.step()
    assert upstream.attempts == 1                # one timeout, not one per command


class FakeMonitor:
    def __init__(self, alive=True):
        self.alive, self.last_error = alive, ""

    def is_alive(self):
        return self.alive


@pytest.mark.parametrize("alive,stale,down,code", [(True, False, False, 200), (True, True, False, 503),
                                                   (False, False, False, 503), (True, True, True, 503)])
def test_health_is_503_while_the_safety_layer_cannot_protect(monkeypatch, alive, stale, down, code):
    FakeSession.calls, FakeSession.fail = [], down
    monkeypatch.setattr(proxy_mod.requests, "Session", FakeSession)
    clock = FakeClock()
    core = SafetyCore(SPEC, PolicyConfig(stale_after_s=3.0), clock=clock)
    FakePlant(core).step(3)
    if stale:   # (down: the controller itself is unreachable as well)
        clock.t += 10.0
    app = proxy_mod.create_app(core, "http://controller", CONTROLLER, AGENT, monitor=FakeMonitor(alive))
    r = app.test_client().get("/health")
    assert r.status_code == code
    if code == 503:
        body = r.get_json()
        assert body["status"] == "degraded" and body["monitor_alive"] == alive and body["observations_fresh"] == (not stale)


class LoopingMonitor(FakeMonitor):
    def __init__(self, alive=True, last_loop=0.0):
        super().__init__(alive)
        self.last_loop = last_loop


@pytest.mark.parametrize("alive,age,expect", [(True, 2.0, None), (False, 2.0, "died"), (True, 31.0, "no poll")])
def test_the_watchdog_ends_the_process_when_the_monitor_dies_or_stalls(alive, age, expect):
    clock = FakeClock()
    exits = []
    dog = proxy_mod.Watchdog(LoopingMonitor(alive, last_loop=clock.t - age), clock=clock,
                             exit_fn=exits.append, interval_s=0.0)
    reason = dog.check()
    if expect is None:
        assert reason is None
    else:
        assert expect in reason
        dog.run()                                # returns after asking to exit
        assert exits == [3]


def test_a_live_monitor_thread_keeps_the_watchdog_quiet():
    clock = FakeClock()
    _, _, mon = _monitor(clock)
    mon.poll_s = 0.01
    mon.start()
    try:
        time.sleep(0.1)
        assert proxy_mod.Watchdog(mon).check() is None
    finally:
        mon.stop_event.set()
        mon.join(1.0)
    assert "died" in proxy_mod.Watchdog(mon).check()



def _entries(core, verdict):
    return [e for e in core.recent if e["verdict"] == verdict]


def test_commands_that_never_reached_the_plant_are_logged_as_undelivered():
    clock = FakeClock()
    core, upstream, mon = _monitor(clock)
    upstream.read_error = requests.ConnectionError("down")
    upstream.command_error = requests.ConnectionError("down")
    clock.t += 3.5
    with pytest.raises(Exception):
        mon.step()
    decided = {e["target"] for e in core.recent if e["verdict"] == "command" and e["rule"] == "I-STALE"}
    undelivered = _entries(core, "undelivered")
    assert decided and {e["target"] for e in undelivered} == decided          # every decided command
    assert upstream.attempts == 1                                            # but only one was tried
    assert "not sent" in undelivered[-1]["reason"] and "unreachable" in undelivered[0]["reason"]
    clock.t += 1.1
    with pytest.raises(Exception):
        mon.step()
    assert len(_entries(core, "undelivered")) == len(undelivered)            # logged once, not per poll
    upstream.command_error = None                                            # controller accepts again
    clock.t += 1.1
    with pytest.raises(Exception):
        mon.step()
    assert {e["target"] for e in _entries(core, "delivered")} == decided
    assert core.status()["undelivered"] == []


@pytest.mark.parametrize("answer", [{"error": "Rate limit exceeded", "retry_after_seconds": 60},
                                    {"status": "blocked", "reason": "guardrail GR-03"}])
def test_a_command_the_controller_refused_is_not_counted_as_done(answer):
    clock = FakeClock()
    core, upstream, mon = _monitor(clock)
    upstream.read_error = requests.ConnectionError("down")
    upstream.response = answer
    clock.t += 3.5
    with pytest.raises(Exception):
        mon.step()
    entries = _entries(core, "undelivered")
    assert entries and all("controller answered" in e["reason"] for e in entries)
    assert mon.command_failures == len(entries) and upstream.commands == []



def test_an_unanswered_command_is_unconfirmed_until_the_plant_shows_it():
    clock = FakeClock()
    core, upstream, mon = _monitor(clock)
    upstream.read_error = requests.ConnectionError("down")
    upstream.command_error = requests.ReadTimeout("no answer")
    clock.t += 3.5
    with pytest.raises(Exception):
        mon.step()
    first = _entries(core, "unconfirmed")
    assert len(first) == 1 and "may still apply" in first[0]["reason"]
    late = first[0]["target"]
    upstream.plant.state[late] = 1.0                 # the controller applied it after all
    upstream.read_error = upstream.command_error = None
    upstream.plant.tick += 1
    clock.t += 0.3
    mon.step()                                       # fresh data again
    assert [e["target"] for e in _entries(core, "delivered")] == [late]
    dropped = {e["target"] for e in _entries(core, "dropped")}
    assert dropped and late not in dropped           # the never-sent rest is no longer needed
    assert core.status()["undelivered"] == []
