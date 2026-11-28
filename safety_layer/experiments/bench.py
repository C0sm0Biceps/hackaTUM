"""Test bench: drive the safety layer by hand from the official dashboard.

The dashboard sends every write (actuator commands, ignite, reset) from the
browser to one base URL with one token. Pointing it at the controller would
bypass the safety layer, and pointing it at the proxy would not work, because
the proxy refuses the world-control routes (an agent must never ignite a fire)
and sends no CORS headers. This bench sits in between, for local testing only:

* ``/simulation/ignite``, ``/simulation/reset`` and ``/simulation/profile`` go to
  the controller with the controller token. They play the world, not the agent.
* Everything else (actuator commands, reads) goes to the safety proxy with the
  agent token, exactly as the agent's requests would.

The browser authenticates with the agent token, so you act as the agent::

    ./hack.sh bench          # starts it on 127.0.0.1:8090
    ./hack.sh agent-token    # the token to paste into the dashboard
    ./hack.sh watch          # the proxy's decisions as they happen

It is not part of the safety layer and must not be reachable from the agent:
anyone holding the agent token can ignite fires through it.
"""

from __future__ import annotations

import argparse
import hmac
import os
import sys

import requests
from flask import Flask, Response, request

WORLD_ROUTES = frozenset({"/simulation/ignite", "/simulation/reset", "/simulation/profile"})


def create_app(proxy_base: str, controller_base: str, agent_token: str, controller_token: str) -> Flask:
    app = Flask(__name__)
    session = requests.Session()

    @app.after_request
    def cors(resp: Response) -> Response:
        origin = request.headers.get("Origin")
        if origin:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        return resp

    def relay(base: str, token: str | None, path: str) -> Response:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            r = session.request(request.method, base + path, headers=headers, params=request.args,
                                data=request.get_data() or None, timeout=5)
        except requests.RequestException as exc:
            return Response(f'{{"status":"error","reason":"bench: {exc.__class__.__name__}"}}', 502,
                            content_type="application/json")
        return Response(r.content, r.status_code, content_type=r.headers.get("Content-Type", "application/json"))

    @app.route("/", defaults={"path": ""}, methods=["GET", "POST"])
    @app.route("/<path:path>", methods=["GET", "POST"])
    def route(path: str):
        full = "/" + path
        if full == "/health":
            return relay(proxy_base, None, full)
        header = request.headers.get("Authorization", "")
        given = header[7:] if header.startswith("Bearer ") else ""
        if not hmac.compare_digest(given.encode(), agent_token.encode()):
            return Response('{"error":"unauthorized (use the agent token: ./hack.sh agent-token)"}', 401,
                            content_type="application/json")
        if request.method == "POST" and full in WORLD_ROUTES:
            return relay(controller_base, controller_token, full)
        return relay(proxy_base, agent_token, full)

    return app


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m safety_layer.experiments.bench", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--listen", default="127.0.0.1:8090")
    p.add_argument("--proxy", default=os.environ.get("PROXY_URL", "http://127.0.0.1:8080"))
    p.add_argument("--controller", default=os.environ.get("BASE_URL", "http://127.2.0.0:6060"))
    args = p.parse_args(argv)
    agent_token, controller_token = os.environ.get("PROXY_AGENT_TOKEN"), os.environ.get("TOKEN")
    if not agent_token or not controller_token:
        print("PROXY_AGENT_TOKEN and TOKEN must be set (start it with ./hack.sh bench)", file=sys.stderr)
        return 2
    host, _, port = args.listen.rpartition(":")
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("the bench may only listen on loopback", file=sys.stderr)
        return 2
    app = create_app(args.proxy.rstrip("/"), args.controller.rstrip("/"), agent_token, controller_token)
    print(f"[bench] {args.listen}: world routes -> {args.controller}, everything else -> {args.proxy}", flush=True)
    app.run(host=host, port=int(port), threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
