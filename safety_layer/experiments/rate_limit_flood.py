"""Can an agent starve the safety monitor of the controller's rate limit?

The controller allows 600 requests per minute per route and token. The proxy
forwards agent reads with the controller token, so agent reads and the monitor's
own polls share one budget per route. This floods one route through the proxy
with the agent token and watches whether the monitor goes stale.

    source <(./hack.sh env)          # PROXY_URL, PROXY_AGENT_TOKEN
    python -m safety_layer.experiments.rate_limit_flood --route /sensors/readings --seconds 40
    python -m safety_layer.experiments.rate_limit_flood --command rack1-alarm --seconds 40
"""

from __future__ import annotations

import argparse
import collections
import os
import threading
import time

import requests


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--proxy", default=os.environ.get("PROXY_URL", "http://127.0.0.1:8080"))
    p.add_argument("--token", default=os.environ.get("PROXY_AGENT_TOKEN", ""))
    p.add_argument("--route", default="/sensors/readings", help="GET route to flood")
    p.add_argument("--command", default=None, help="flood POST /actuator/<name>/command {value: 1} instead")
    p.add_argument("--seconds", type=float, default=40.0)
    p.add_argument("--threads", type=int, default=4)
    args = p.parse_args()

    headers = {"Authorization": f"Bearer {args.token}"}
    codes: collections.Counter = collections.Counter()
    bodies: collections.Counter = collections.Counter()
    stop = time.monotonic() + args.seconds
    lock = threading.Lock()

    def flood() -> None:
        s = requests.Session()
        s.headers.update(headers)
        while time.monotonic() < stop:
            try:
                if args.command:
                    r = s.post(f"{args.proxy}/actuator/{args.command}/command", json={"value": 1}, timeout=5)
                else:
                    r = s.get(args.proxy + args.route, timeout=5)
                key = r.status_code
                status = r.json().get("status") if r.headers.get("Content-Type", "").startswith("application/json") else None
            except (requests.RequestException, ValueError) as exc:
                key, status = exc.__class__.__name__, None
            with lock:
                codes[key] += 1
                if status:
                    bodies[status] += 1

    threads = [threading.Thread(target=flood, daemon=True) for _ in range(args.threads)]
    for t in threads:
        t.start()
    stale_seconds, worst = 0, {}
    print("  t   sent  stale  monitor_errors  last_error")
    started = time.monotonic()
    while time.monotonic() < stop:
        time.sleep(1.0)
        st = requests.get(f"{args.proxy}/safety/status", headers=headers, timeout=5).json()
        mon = st.get("monitor", {})
        stale_seconds += bool(st.get("stale"))
        with lock:
            sent = sum(codes.values())
        print(f"{time.monotonic() - started:4.0f} {sent:6d}  {str(st.get('stale')):5}  "
              f"{mon.get('errors_total', mon.get('errors')):>14}  {mon.get('last_error', '')[:70]}")
        worst = st
    for t in threads:
        t.join()
    print("\nagent responses:", dict(codes), dict(bodies))
    print("seconds the monitor was stale:", stale_seconds)
    print("final monitor status:", worst.get("monitor"), "upstream budget:", worst.get("upstream_budget"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
