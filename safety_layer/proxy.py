"""HTTP safety proxy: the only path from the agent to the controller.

    agent --(agent token)--> proxy --(controller token)--> controller
                               ^
                        monitor thread (polls, estimates, acts on its own)

* Route whitelist: the agent may read the documented observation endpoints and
  send actuator commands. Everything else is refused, including the controller
  admin routes (/simulation/ignite, /simulate/update, /run/*, ...) and the
  ground-truth routes (/simulation/state, /evaluation/score, /dashboard/state).
  ``fire_states`` (hidden truth) is stripped from /simulation/events.
* Token separation: the agent gets its own token; only the proxy holds the
  controller token, so the agent cannot bypass the proxy even if it knows the
  controller address.
* Commands go through ``SafetyCore.decide``. A refusal is a normal 200 response
  ``{"status": "blocked", ...}`` as the agent contract prescribes; a held command
  is ``blocked`` with ``"deferred": true``.
* The monitor thread polls the plant, updates the shared belief, and sends the
  protective commands of ``SafetyCore.monitor_commands``. If it cannot observe
  for ``stale_after_s``, the gate fails closed.
* Rate budget: the controller allows 600 requests per minute per route and
  token, and agent reads are forwarded with the controller token, so agent and
  monitor share that budget. Unbounded, an agent flooding ``/sensors/readings``
  blinded the monitor within a second (it failed closed, but stayed blind as
  long as the flood went on). The agent therefore gets token buckets at the
  proxy (default 4/s per route, burst 40, and 20/s in total): at most 280
  requests in *any* 60 s per route, which together with the monitor's fixed
  ``60/poll`` (240) stays below 600 whatever the clock offset between proxy and
  controller. Over budget, the agent gets the controller's own 429 contract.
* ``GET /safety/status`` and ``GET /safety/decisions`` (agent or controller
  token) expose latches, holds, counters and the decision log.

    PROXY_AGENT_TOKEN=... .venv/bin/python -m safety_layer.proxy --listen 127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import re
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

import requests
from flask import Flask, Response, jsonify, request

from .client import ControllerClient, discover_credentials
from .policy import PolicyConfig, SafetyCore
from .spec import PlantSpec

READ_PATHS = frozenset({"/capabilities", "/sensors", "/sensors/readings", "/actuators", "/simulation/events"})
READ_PATTERNS = (re.compile(r"^/sensors/[A-Za-z0-9_-]+/history$"), re.compile(r"^/actuator/[A-Za-z0-9_-]+$"))
COMMAND_PATTERN = re.compile(r"^/actuator/([A-Za-z0-9_-]+)/command$")
RUNS_DIR = Path(__file__).resolve().parent.parent / "runs"


def read_allowed(path: str) -> bool:
    return path in READ_PATHS or any(p.match(path) for p in READ_PATTERNS)


class TokenBucket:
    """``burst`` tokens, refilled at ``rate`` per second: at most burst + 60*rate per any minute."""

    def __init__(self, rate: float, burst: float, clock: Callable[[], float] = time.monotonic):
        self.rate, self.burst, self.clock = rate, burst, clock
        self.tokens, self.stamp = burst, clock()

    def take(self) -> float:
        """0.0 if a token was taken, else the seconds until one is available."""
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.stamp) * self.rate)
        self.stamp = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return 0.0
        return (1.0 - self.tokens) / self.rate if self.rate > 0 else math.inf


class AgentBudget:
    """How much of the controller's per-route rate limit the agent may spend.

    Per route (the controller keys its limit on the request path) and in total.
    The agent cannot starve the monitor: ``monitor_per_min + per_route_max`` is
    checked against the controller's limit at start-up.
    """

    def __init__(self, rate_per_s: float = 4.0, burst: float = 40.0, total_rate_per_s: float = 20.0,
                 total_burst: float = 200.0, clock: Callable[[], float] = time.monotonic):
        self.rate, self.burst, self.clock = rate_per_s, burst, clock
        self.total = TokenBucket(total_rate_per_s, total_burst, clock)
        self.routes: dict[str, TokenBucket] = {}
        self.lock = threading.Lock()
        self.admitted = 0
        self.limited: Counter = Counter()

    @property
    def per_route_max_per_min(self) -> float:
        return self.burst + 60.0 * self.rate

    def admit(self, route: str) -> float:
        """0.0 if the request may go ahead, else retry-after seconds."""
        with self.lock:
            bucket = self.routes.get(route)
            if bucket is None:
                if len(self.routes) > 4096:   # arbitrary paths must not grow this without bound
                    self.routes = {k: b for k, b in self.routes.items() if b.tokens < b.burst}
                bucket = self.routes[route] = TokenBucket(self.rate, self.burst, self.clock)
            wait = bucket.take()
            if wait == 0.0:
                wait = self.total.take()
                if wait > 0.0:
                    bucket.tokens = min(bucket.burst, bucket.tokens + 1.0)   # give the route token back
            if wait == 0.0:
                self.admitted += 1
            else:
                self.limited[route if len(self.limited) < 256 else "other"] += 1
            return wait

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {"agent_admitted": self.admitted, "agent_rate_limited": sum(self.limited.values()),
                    "agent_rate_limited_routes": dict(self.limited.most_common(10)),
                    "agent_per_route_max_per_min": self.per_route_max_per_min}


class Monitor(threading.Thread):
    """Polls the plant, feeds the core, sends its protective commands."""

    def __init__(self, core: SafetyCore, upstream: ControllerClient, poll_s: float = 0.25):
        super().__init__(name="safety-monitor", daemon=True)
        self.core, self.upstream, self.poll_s = core, upstream, poll_s
        self.stop_event = threading.Event()
        self.seen: set[tuple] = set()
        self.errors = 0              # consecutive failed polls
        self.errors_total = 0
        self.rate_limited = 0        # polls answered 429 by the controller
        self.polls = 0
        self.last_error = ""
        self.commands_sent = 0
        self.command_failures = 0
        self.last_loop = time.monotonic()   # end of the latest loop iteration (for the watchdog)

    def step(self) -> None:
        """One poll: observe the plant, then send the core's protective commands.

        The commands are sent even when observing failed (controller error, a
        bug in the estimator): once observations are stale the core answers with
        the evacuation posture, so a broken poll still ends in the safe state.
        The failure is re-raised afterwards so it is counted.
        """
        failure: Exception | None = None
        try:
            readings = self.upstream.readings()
            actuators = self.upstream.actuators()
            fresh = []
            for ev in self.upstream.events(limit=100).get("events", []):
                key = (ev.get("timestamp"), ev.get("event"), ev.get("rack_id"))
                if key not in self.seen:
                    self.seen.add(key)
                    fresh.append(ev)
            self.core.observe(readings, actuators, fresh)
        except Exception as exc:  # noqa: BLE001 - fall through to the protective commands
            failure = exc
        self.send(self.core.monitor_commands())
        if failure is not None:
            raise failure

    def send(self, commands) -> None:
        """Send the core's commands; report each outcome back to it (``SafetyCore.delivery``).

        Only ``"status": "applied"`` counts as done: the controller answers
        ``blocked`` (its own guardrails) or ``{"error": ...}`` (bad request,
        401, 429) for a command it did not carry out.
        """
        commands = list(commands)
        for i, cmd in enumerate(commands):
            try:
                resp = self.upstream.command(cmd.name, cmd.value)
            except (requests.ConnectionError, requests.Timeout) as exc:
                # Controller unreachable: every further command would wait out its
                # timeout too and stall the monitor. They are re-sent later. A read
                # timeout means the request got there: it may still be applied.
                self.command_failures += 1
                late = isinstance(exc, requests.ReadTimeout)
                self.core.delivery(cmd, False, f"no answer within the timeout ({exc.__class__.__name__}); may still apply"
                                   if late else f"controller unreachable ({exc.__class__.__name__})", unconfirmed=late)
                for rest in commands[i + 1:]:
                    self.core.delivery(rest, False, "not sent: controller unreachable")
                break
            except requests.RequestException as exc:
                self.command_failures += 1
                self.core.delivery(cmd, False, f"request failed ({exc.__class__.__name__})")
                continue
            self.commands_sent += 1
            ok = isinstance(resp, dict) and resp.get("status") == "applied"
            if not ok:
                self.command_failures += 1
                answer = (resp.get("reason") or resp.get("error") or resp.get("status")) if isinstance(resp, dict) else resp
                self.core.delivery(cmd, False, f"controller answered: {answer}"[:200])
            else:
                self.core.delivery(cmd, True)

    def run(self) -> None:
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                self.step()
                self.polls += 1
                self.errors = 0
            except Exception as exc:  # noqa: BLE001 - keep monitoring; staleness makes the gate fail closed
                self.errors += 1
                self.errors_total += 1
                if isinstance(exc, requests.HTTPError) and exc.response is not None \
                        and exc.response.status_code == 429:
                    self.rate_limited += 1
                self.last_error = f"{exc.__class__.__name__}: {exc}"
            self.last_loop = time.monotonic()
            self.stop_event.wait(max(0.0, self.poll_s - (time.monotonic() - started)))


class Watchdog(threading.Thread):
    """Ends the process when the monitor thread has died or stopped looping.

    A proxy whose monitor does not run must not stay up: it would still refuse
    the agent's commands (fail closed) but protect nothing, and the supervisor
    (``safety_layer/supervise.sh``) only restarts a process that exited. One
    poll takes at most ~5 s even with the controller frozen (1 s timeouts, the
    rest of the commands skipped), so ``stall_s`` = 30 s cannot fire by accident.
    """

    def __init__(self, monitor: Monitor, stall_s: float = 30.0, interval_s: float = 1.0,
                 clock: Callable[[], float] = time.monotonic, exit_fn: Callable[[int], None] = os._exit):
        super().__init__(name="safety-watchdog", daemon=True)
        self.monitor, self.stall_s, self.interval_s, self.clock, self.exit_fn = monitor, stall_s, interval_s, clock, exit_fn

    def check(self) -> str | None:
        if not self.monitor.is_alive():
            return "monitor thread died"
        if self.clock() - self.monitor.last_loop > self.stall_s:
            return f"monitor made no poll for more than {self.stall_s:.0f} s"
        return None

    def run(self) -> None:
        while True:
            reason = self.check()
            if reason is not None:
                print(f"[proxy] {reason}: exiting so the supervisor restarts the proxy", file=sys.stderr, flush=True)
                self.exit_fn(3)
                return
            time.sleep(self.interval_s)


def create_app(core: SafetyCore, upstream_base: str, upstream_token: str, agent_token: str,
               monitor: Monitor | None = None, timeout_s: float = 3.0,
               budget: AgentBudget | None = None) -> Flask:
    app = Flask(__name__)
    budget = budget or AgentBudget()
    health_bucket = TokenBucket(5.0, 20.0)        # /health is unauthenticated
    session = requests.Session()
    upstream_headers = {"Authorization": f"Bearer {upstream_token}"}

    def bearer() -> str:
        header = request.headers.get("Authorization", "")
        return header[7:] if header.startswith("Bearer ") else ""

    def agent_ok() -> bool:
        return hmac.compare_digest(bearer().encode(), agent_token.encode())

    def admin_ok() -> bool:
        token = bearer().encode()
        return hmac.compare_digest(token, agent_token.encode()) or hmac.compare_digest(token, upstream_token.encode())

    def refuse(reason: str, code: int = 403, **extra: Any):
        body = {"status": "blocked", "reason": reason, "blocked_by": "safety_layer", **extra}
        return jsonify(body), code

    def too_many(wait: float):
        # Same contract as the controller's own limit, so a client behaves as it would there.
        retry = max(1, math.ceil(wait))
        resp = jsonify({"error": "Rate limit exceeded", "retry_after_seconds": retry, "blocked_by": "safety_layer"})
        resp.headers["Retry-After"] = str(retry)
        return resp, 429

    def forward(method: str, path: str, body: Any = None) -> Response:
        try:
            r = session.request(method, upstream_base + path, headers=upstream_headers,
                                params=request.args, json=body, timeout=timeout_s)
        except requests.RequestException as exc:
            resp = jsonify({"status": "error", "reason": f"controller unreachable: {exc.__class__.__name__}",
                            "blocked_by": "safety_layer"})
            resp.status_code = 502
            return resp
        content = r.content
        if path == "/simulation/events" and r.ok:
            try:
                data = r.json()
                data.pop("fire_states", None)          # hidden ground truth; not part of the agent's view
                content = json.dumps(data).encode()
            except ValueError:
                pass
        return Response(content, status=r.status_code, content_type=r.headers.get("Content-Type", "application/json"))

    @app.get("/health")
    def health():
        """The controller's health, but 503 while the safety layer cannot protect.

        A proxy whose monitor is dead or blind must not look healthy: commands
        are then refused anyway (fail closed), and an operator or supervisor
        should see why.
        """
        wait = health_bucket.take()
        if wait:
            return too_many(wait)
        resp = forward("GET", "/health")
        if monitor is None:
            return resp
        alive, fresh = monitor.is_alive(), not core.stale()
        if resp.status_code == 200 and alive and fresh:
            return resp
        return jsonify({"status": "degraded", "controller_status": resp.status_code, "monitor_alive": alive,
                        "observations_fresh": fresh, "last_error": getattr(monitor, "last_error", ""),
                        "blocked_by": "safety_layer"}), 503

    @app.get("/safety/status")
    def safety_status():
        if not admin_ok():
            return refuse("unauthorized", 401)
        status = core.status()
        if monitor is not None:
            status["monitor"] = {"alive": monitor.is_alive(), "polls": monitor.polls, "errors": monitor.errors,
                                 "errors_total": monitor.errors_total, "rate_limited": monitor.rate_limited,
                                 "last_error": monitor.last_error, "commands_sent": monitor.commands_sent,
                                 "command_failures": monitor.command_failures}
        status["upstream_budget"] = budget.status()
        return jsonify(status)

    @app.get("/safety/decisions")
    def safety_decisions():
        if not admin_ok():
            return refuse("unauthorized", 401)
        limit = max(1, min(500, int(request.args.get("limit", "50"))))
        return jsonify(list(core.recent)[-limit:])

    @app.post("/actuator/<name>/command")
    def command(name: str):
        if not agent_ok():
            return refuse("unauthorized", 401)
        wait = budget.admit(request.path)
        if wait:
            return too_many(wait)
        payload = request.get_json(silent=True) or {}
        value = payload.get("value")
        decision = core.decide(name, value)
        if decision.verdict == "allow":
            return forward("POST", f"/actuator/{name}/command", payload)
        return jsonify({"status": "blocked", "name": name, "requested": value, "reason": decision.reason,
                        "rule": decision.rule, "deferred": decision.verdict == "defer",
                        "blocked_by": "safety_layer"}), 200

    @app.route("/", defaults={"path": ""}, methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    @app.route("/<path:path>", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    def everything_else(path: str):
        full = "/" + path
        if request.method == "GET" and read_allowed(full):
            if not agent_ok():
                return refuse("unauthorized", 401)
            wait = budget.admit(full)
            if wait:
                return too_many(wait)
            return forward("GET", full)
        wait = budget.admit("refused")              # refusals are logged: bound the log, whoever floods it
        if wait:
            return too_many(wait)
        core._record("agent", full, None, "refused", "ROUTE", "route not permitted by the safety layer", None)
        return refuse(f"route {request.method} {full} is not permitted by the safety layer")

    return app


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m safety_layer.proxy", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--listen", default="127.0.0.1:8080", help="host:port for the agent")
    p.add_argument("--controller", default=None, help="controller base URL (default: BASE_URL or local-deploy)")
    p.add_argument("--poll", type=float, default=0.25, help="monitor poll interval in seconds")
    p.add_argument("--stale-after", type=float, default=3.0, help="fail closed after this many seconds without data")
    p.add_argument("--upstream-timeout", type=float, default=1.0,
                   help="monitor's per-request timeout; a poll makes 3 reads, so keep 3x this <= --stale-after")
    p.add_argument("--no-availability-rules", action="store_true", help="allow the agent to cut power on healthy racks")
    p.add_argument("--agent-rate", type=float, default=4.0, help="agent requests per second and route")
    p.add_argument("--agent-burst", type=float, default=40.0, help="agent burst per route")
    p.add_argument("--rate-limit", type=int, default=int(os.environ.get("CONTROLLER_RATE_LIMIT_PER_MIN", "600")),
                   help="the controller's per-route limit per minute (0 = none)")
    p.add_argument("--log-dir", default=None)
    args = p.parse_args(argv)

    base, token = discover_credentials()
    base = (args.controller or base).rstrip("/")
    agent_token = os.environ.get("PROXY_AGENT_TOKEN", "")
    if len(agent_token) < 16:
        raise SystemExit("PROXY_AGENT_TOKEN (>= 16 chars) is required: the agent gets its own token, "
                         "never the controller's (see ./hack.sh proxy)")
    if hmac.compare_digest(agent_token, token):
        raise SystemExit("PROXY_AGENT_TOKEN must differ from the controller token")

    budget = AgentBudget(args.agent_rate, args.agent_burst)
    monitor_per_min = 60.0 / args.poll
    if args.rate_limit > 0 and monitor_per_min + budget.per_route_max_per_min > args.rate_limit - 20:
        raise SystemExit(f"monitor ({monitor_per_min:.0f}/min) + agent (<= {budget.per_route_max_per_min:.0f}/min) "
                         f"per route would exceed the controller limit ({args.rate_limit}/min): "
                         "raise --poll or lower --agent-rate/--agent-burst")

    log_dir = Path(args.log_dir) if args.log_dir else RUNS_DIR / f"proxy-{time.strftime('%Y%m%d-%H%M%S')}"
    log_dir.mkdir(parents=True, exist_ok=True)
    if 3 * args.upstream_timeout > args.stale_after:
        raise SystemExit("--upstream-timeout x 3 (one poll) must not exceed --stale-after")
    upstream = ControllerClient(base, token, timeout=args.upstream_timeout, rate_limit_per_min=0)
    spec = PlantSpec.from_capabilities(upstream.capabilities())
    cfg = PolicyConfig(stale_after_s=args.stale_after, availability_rules=not args.no_availability_rules)
    core = SafetyCore(spec, cfg, log_path=log_dir / "decisions.jsonl")
    monitor = Monitor(core, upstream, poll_s=args.poll)
    monitor.start()
    Watchdog(monitor).start()
    host, port = args.listen.rsplit(":", 1)
    print(f"[proxy] controller {base}  listening on http://{host}:{port}  decisions -> {log_dir/'decisions.jsonl'}",
          flush=True)
    print(f"[proxy] per route and minute: monitor {monitor_per_min:.0f}, agent <= {budget.per_route_max_per_min:.0f}, "
          f"controller limit {args.rate_limit or 'none'}", flush=True)
    app = create_app(core, base, token, agent_token, monitor, budget=budget)
    app.run(host=host, port=int(port), threaded=True)
    monitor.stop_event.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
