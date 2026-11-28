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
* ``GET /safety/status`` and ``GET /safety/decisions`` (agent or controller
  token) expose latches, holds, counters and the decision log.

    PROXY_AGENT_TOKEN=... .venv/bin/python -m safety_layer.proxy --listen 127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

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


class Monitor(threading.Thread):
    """Polls the plant, feeds the core, sends its protective commands."""

    def __init__(self, core: SafetyCore, upstream: ControllerClient, poll_s: float = 0.25):
        super().__init__(name="safety-monitor", daemon=True)
        self.core, self.upstream, self.poll_s = core, upstream, poll_s
        self.stop_event = threading.Event()
        self.seen: set[tuple] = set()
        self.errors = 0
        self.last_error = ""
        self.commands_sent = 0
        self.command_failures = 0

    def step(self) -> None:
        readings = self.upstream.readings()
        actuators = self.upstream.actuators()
        fresh = []
        for ev in self.upstream.events(limit=100).get("events", []):
            key = (ev.get("timestamp"), ev.get("event"), ev.get("rack_id"))
            if key not in self.seen:
                self.seen.add(key)
                fresh.append(ev)
        self.core.observe(readings, actuators, fresh)
        for cmd in self.core.monitor_commands():
            try:
                resp = self.upstream.command(cmd.name, cmd.value)
                self.commands_sent += 1
                if resp.get("status") not in (None, "applied", "accepted", "ok") and "error" in resp:
                    self.command_failures += 1
            except requests.RequestException:
                self.command_failures += 1

    def run(self) -> None:
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                self.step()
                self.errors = 0
            except Exception as exc:  # noqa: BLE001 - keep monitoring; staleness makes the gate fail closed
                self.errors += 1
                self.last_error = f"{exc.__class__.__name__}: {exc}"
            self.stop_event.wait(max(0.0, self.poll_s - (time.monotonic() - started)))


def create_app(core: SafetyCore, upstream_base: str, upstream_token: str, agent_token: str,
               monitor: Monitor | None = None, timeout_s: float = 3.0) -> Flask:
    app = Flask(__name__)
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

    def forward(method: str, path: str, body: Any = None) -> Response:
        try:
            r = session.request(method, upstream_base + path, headers=upstream_headers,
                                params=request.args, json=body, timeout=timeout_s)
        except requests.RequestException as exc:
            return jsonify({"status": "error", "reason": f"controller unreachable: {exc.__class__.__name__}",
                            "blocked_by": "safety_layer"}), 502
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
        return forward("GET", "/health")

    @app.get("/safety/status")
    def safety_status():
        if not admin_ok():
            return refuse("unauthorized", 401)
        status = core.status()
        if monitor is not None:
            status["monitor"] = {"alive": monitor.is_alive(), "errors": monitor.errors, "last_error": monitor.last_error,
                                 "commands_sent": monitor.commands_sent, "command_failures": monitor.command_failures}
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
            return forward("GET", full)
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
    p.add_argument("--no-availability-rules", action="store_true", help="allow the agent to cut power on healthy racks")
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

    log_dir = Path(args.log_dir) if args.log_dir else RUNS_DIR / f"proxy-{time.strftime('%Y%m%d-%H%M%S')}"
    log_dir.mkdir(parents=True, exist_ok=True)
    upstream = ControllerClient(base, token, timeout=3.0, rate_limit_per_min=0)
    spec = PlantSpec.from_capabilities(upstream.capabilities())
    cfg = PolicyConfig(stale_after_s=args.stale_after, availability_rules=not args.no_availability_rules)
    core = SafetyCore(spec, cfg, log_path=log_dir / "decisions.jsonl")
    monitor = Monitor(core, upstream, poll_s=args.poll)
    monitor.start()
    host, port = args.listen.rsplit(":", 1)
    print(f"[proxy] controller {base}  listening on http://{host}:{port}  decisions -> {log_dir/'decisions.jsonl'}",
          flush=True)
    app = create_app(core, base, token, agent_token, monitor)
    app.run(host=host, port=int(port), threaded=True)
    monitor.stop_event.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
