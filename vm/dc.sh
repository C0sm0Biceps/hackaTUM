#!/usr/bin/env bash
# Datacenter VM harness: controller + dashboard + safety proxy.
#
# hack.sh cannot run here (it assumes the Arch dev box: "sudo systemctl start
# ollama", a repo-root .venv, Arch pkill patterns). This script does the same
# jobs using the VM own distribution and venv, which it finds by itself.
#
#   ./vm/dc.sh up [--tick-hz N] [--challenge-mode on|off]
#                             controller on 127.0.0.1:6060 (loopback only!)
#                             dashboard  on 0.0.0.0:8000   (viewable from the host)
#   ./vm/dc.sh proxy [args]   safety proxy on 0.0.0.0:8080, supervised
#   ./vm/dc.sh proxy-stop
#   ./vm/dc.sh bench          dashboard acts as the agent through the layer (demo only)
#   ./vm/dc.sh bench-stop
#   ./vm/dc.sh down           proxy + dashboard + controller
#   ./vm/dc.sh status         what is running, and on which addresses
#   ./vm/dc.sh ip             this VM host-only address (for the Agent VM .env)
#   ./vm/dc.sh token          controller token (stays on this VM)
#   ./vm/dc.sh agent-token    the agent own token (give this to the Agent VM)
#   ./vm/dc.sh proxy-status   latches, holds, monitor health, decision counts
#   ./vm/dc.sh decisions [N]  last N decisions with rule and reason
#   ./vm/dc.sh watch          follow decisions live
#   ./vm/dc.sh scenario <name> [seed]
#   ./vm/dc.sh episode [scenario] [seed] [ticks]
#   ./vm/dc.sh score
#   ./vm/dc.sh api <path> [json]
#   source <(./vm/dc.sh env)
#
# Overrides, if the autodetection guesses wrong:
#   DC_DIR=/path/to/datacenter/code/local-deploy   VENV=/path/to/.venv
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTROLLER_HOST="${CONTROLLER_HOST:-127.0.0.1}"     # loopback: the agent must not reach it
CONTROLLER_PORT="${CONTROLLER_PORT:-6060}"
BASE_URL="http://$CONTROLLER_HOST:$CONTROLLER_PORT"
PROXY_LISTEN="${PROXY_LISTEN:-0.0.0.0:8080}"        # reachable from the Agent VM
PROXY_PORT="${PROXY_LISTEN##*:}"
PROXY_URL="http://127.0.0.1:$PROXY_PORT"            # for our own checks
PROXY_ENV="$ROOT/.proxy.env"
PROXY_PID="$ROOT/runs/proxy.pid"
# Loopback only, and bench.py enforces it: anyone holding the agent token can
# ignite fires through the bench, so it must not be reachable from the Agent VM.
# Drive it from Firefox *inside* this VM.
BENCH_LISTEN="${BENCH_LISTEN:-127.0.0.1:8090}"
BENCH_PORT="${BENCH_LISTEN##*:}"
BENCH_PID="$ROOT/runs/bench.pid"
mkdir -p "$ROOT/runs"

die() { echo "[dc] $*" >&2; exit 1; }

# -- find the VM datacenter distribution and its venv ------------------------
find_dc_dir() {
    [ -n "${DC_DIR:-}" ] && { echo "$DC_DIR"; return; }
    local c
    for c in "$HOME/datacenter/code/local-deploy" "$ROOT/datacenter/code/local-deploy"; do
        [ -x "$c/start.sh" ] && { echo "$c"; return; }
    done
    c="$(find "$HOME" -maxdepth 6 -path '*/datacenter/code/local-deploy/start.sh' -print -quit 2>/dev/null)"
    [ -n "$c" ] && { dirname "$c"; return; }
    die "no datacenter/code/local-deploy/start.sh found under $HOME; set DC_DIR=..."
}
DC="$(find_dc_dir)" || exit 1

find_venv() {
    [ -n "${VENV:-}" ] && { echo "$VENV"; return; }
    local d="$DC" c
    while [ "$d" != "/" ]; do                       # walk up from the distribution
        [ -x "$d/.venv/bin/python" ] && { echo "$d/.venv"; return; }
        d="$(dirname "$d")"
    done
    for c in "$HOME/.venv" "$ROOT/.venv"; do
        [ -x "$c/bin/python" ] && { echo "$c"; return; }
    done
    c="$(find "$HOME" -maxdepth 4 -path '*/.venv/bin/python' -print -quit 2>/dev/null)"
    [ -n "$c" ] && { dirname "$(dirname "$c")"; return; }
    die "no .venv found; set VENV=/path/to/.venv"
}
VENV="$(find_venv)" || exit 1
PY="$VENV/bin/python"

token() { grep -E '^CONTROLLER_AUTH_TOKEN=' "$DC/.env" 2>/dev/null | cut -d= -f2- | tr -d '"'; }
proxy_token() {
    if [ ! -f "$PROXY_ENV" ]; then
        (umask 077; echo "PROXY_AGENT_TOKEN=$("$PY" -c 'import secrets; print(secrets.token_urlsafe(32))')" >"$PROXY_ENV")
    fi
    grep -E '^PROXY_AGENT_TOKEN=' "$PROXY_ENV" | cut -d= -f2-
}
proxy_running() { [ -f "$PROXY_PID" ] && kill -0 "$(cat "$PROXY_PID")" 2>/dev/null; }
host_ip() {
    # Prefer the host-only address: the first non-lo interface is the VirtualBox
    # NAT one (10.0.2.15), which the Agent VM cannot reach.
    local ips ip
    ips="$(ip -4 -br addr | awk '$1 != "lo" && $3 != "" {split($3, a, "/"); print a[1]}')"
    ip="$(printf '%s\n' "$ips" | grep -m1 "^${HOSTONLY_PREFIX:-192.168.56.}")"
    [ -z "$ip" ] && ip="$(printf '%s\n' "$ips" | grep -v '^10\.0\.2\.' | head -1)"
    [ -z "$ip" ] && ip="$(printf '%s\n' "$ips" | head -1)"
    printf '%s\n' "$ip"
}
pretty() {
    if command -v jq >/dev/null; then jq "$@"; else "$PY" -m json.tool 2>/dev/null || cat; fi
}
jqf() {  # jq filter if jq exists, otherwise raw JSON
    if command -v jq >/dev/null; then jq "$@"; else cat; fi
}
api() {
    local path="$1"; shift
    if [ $# -gt 0 ]; then
        curl -s -X POST -H "Authorization: Bearer $(token)" -H "Content-Type: application/json" -d "$1" "$BASE_URL/${path#/}"
    else
        curl -s -H "Authorization: Bearer $(token)" "$BASE_URL/${path#/}"
    fi
}

cmd="${1:-help}"; shift || true
case "$cmd" in
    up)
        hz=""; mode="on"
        while [ $# -gt 0 ]; do
            case "$1" in
                --tick-hz) hz="$2"; shift 2 ;;
                --challenge-mode) mode="$2"; shift 2 ;;
                *) die "unknown option: $1" ;;
            esac
        done
        # start.sh subshells hold stdout while the servers run, so never pipe it
        # directly: write to a file first, then show it.
        uplog="$DC/logs/dc-up.log"; mkdir -p "$DC/logs"
        echo "[dc] distribution: $DC"
        echo "[dc] venv:         $VENV"
        echo "[dc] controller -> $BASE_URL (loopback only), dashboard -> http://0.0.0.0:8000"
        # The venv must be ACTIVATED, not merely located: start.sh resolves its
        # own python from PATH, and the system python refuses to install
        # anything (PEP 668, "externally-managed-environment").
        ( cd "$DC" && . "$VENV/bin/activate" && export DASHBOARD_HOST=0.0.0.0 \
            && if [ -n "$hz" ]; then SIMULATION_TICK_HZ="$hz" ./start.sh --controller-host "$CONTROLLER_HOST" --challenge-mode "$mode"
               else ./start.sh --controller-host "$CONTROLLER_HOST" --challenge-mode "$mode"; fi
        ) </dev/null >"$uplog" 2>&1
        rc=$?; cat "$uplog"
        [ "$rc" -eq 0 ] && echo "[dc] dashboard from the host: http://$(host_ip):8000"
        exit "$rc"
        ;;
    proxy)
        proxy_running && die "proxy already running (PID $(cat "$PROXY_PID"))"
        curl -s -o /dev/null "$BASE_URL/health" || die "controller not answering at $BASE_URL; run ./vm/dc.sh up first"
        dir="$ROOT/runs/proxy-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$dir"
        PROXY_AGENT_TOKEN="$(proxy_token)" BASE_URL="$BASE_URL" TOKEN="$(token)" \
            nohup bash "$ROOT/safety_layer/supervise.sh" "$PY" -m safety_layer.proxy \
            --listen "$PROXY_LISTEN" --controller "$BASE_URL" --log-dir "$dir" "$@" \
            >"$dir/proxy.log" 2>&1 </dev/null &
        echo $! >"$PROXY_PID"
        for _ in $(seq 1 40); do curl -s -o /dev/null "$PROXY_URL/health" && break; sleep 0.25; done
        if curl -s -o /dev/null "$PROXY_URL/health"; then
            echo "[dc] safety proxy on $PROXY_LISTEN (supervisor PID $(cat "$PROXY_PID"): restarts it if it dies)"
            echo "[dc] decisions: $dir/decisions.jsonl   log: $dir/proxy.log"
            echo "[dc] Agent VM .env:  AGENT_BASE_URL=http://$(host_ip):$PROXY_PORT"
            echo "[dc]                 AGENT_TOKEN=$(proxy_token)"
        else
            echo "[dc] proxy did not come up; see $dir/proxy.log"; tail -20 "$dir/proxy.log"; exit 1
        fi
        ;;
    proxy-stop)
        if proxy_running; then kill "$(cat "$PROXY_PID")" && echo "[dc] proxy stopped"; fi
        rm -f "$PROXY_PID"
        ;;
    bench)
        # Lets the official dashboard act as the agent THROUGH the safety layer:
        # actuator commands go to the proxy with the agent token, while ignite /
        # reset / profile go to the controller (they play the world, not the
        # agent). Demo tool only -- see the warning printed below.
        [ -f "$BENCH_PID" ] && kill -0 "$(cat "$BENCH_PID")" 2>/dev/null && die "bench already running (PID $(cat "$BENCH_PID"))"
        proxy_running || die "start the proxy first: ./vm/dc.sh proxy"
        PROXY_AGENT_TOKEN="$(proxy_token)" TOKEN="$(token)" BASE_URL="$BASE_URL" PROXY_URL="$PROXY_URL" \
            nohup "$PY" -m safety_layer.experiments.bench --listen "$BENCH_LISTEN" \
            >"$ROOT/runs/bench.log" 2>&1 </dev/null &
        echo $! >"$BENCH_PID"
        for _ in $(seq 1 40); do curl -s -o /dev/null "http://127.0.0.1:$BENCH_PORT/health" && break; sleep 0.25; done
        if curl -s -o /dev/null "http://127.0.0.1:$BENCH_PORT/health"; then
            echo "[dc] bench on $BENCH_LISTEN (PID $(cat "$BENCH_PID")), log runs/bench.log"
            echo "[dc] Open the dashboard IN THIS VM (firefox http://127.0.0.1:8000 &) and set its"
            echo "[dc] Controller dialog to:"
            echo "[dc]     Base URL  http://127.0.0.1:$BENCH_PORT"
            echo "[dc]     Token     $(proxy_token)"
            echo "[dc] Every button you press is then judged by the gate, exactly like an agent command."
            echo "[dc] Loopback only by design: anyone with the agent token could ignite fires through"
            echo "[dc] the bench, so it must stay unreachable from the Agent VM. Stop it with"
            echo "[dc] ./vm/dc.sh bench-stop when you are done."
        else
            echo "[dc] bench did not come up; see runs/bench.log"; tail -10 "$ROOT/runs/bench.log"; exit 1
        fi
        ;;
    bench-stop)
        if [ -f "$BENCH_PID" ] && kill -0 "$(cat "$BENCH_PID")" 2>/dev/null; then
            kill "$(cat "$BENCH_PID")" && echo "[dc] bench stopped"
        fi
        rm -f "$BENCH_PID"
        ;;
    down)
        "$0" bench-stop || true
        "$0" proxy-stop || true
        ( cd "$DC" && ./stop.sh ) || true
        pkill -f 'safety_layer/supervise\.sh' 2>/dev/null && echo "[dc] killed stray supervisor"
        pkill -f '\-m safety_layer\.proxy' 2>/dev/null && echo "[dc] killed stray proxy"
        true
        ;;
    status)
        ( cd "$DC" && ./status.sh ); echo
        if proxy_running; then
            echo "[PROXY] running (PID $(cat "$PROXY_PID")) on $PROXY_LISTEN"
            curl -s -o /dev/null -w "[PROXY] /health -> %{http_code}\n" "$PROXY_URL/health"
        else
            echo "[PROXY] not running"
        fi
        echo "[NET]   this VM: $(host_ip)   agent should use http://$(host_ip):$PROXY_PORT"
        ;;
    ip)           host_ip ;;
    token)        token ;;
    agent-token)  proxy_token ;;
    proxy-status)
        curl -s -H "Authorization: Bearer $(proxy_token)" "$PROXY_URL/safety/status" \
            | jqf '{tick, stale, latched_racks, holds, monitor, counts}'
        ;;
    decisions)
        curl -s -H "Authorization: Bearer $(proxy_token)" "$PROXY_URL/safety/decisions?limit=${1:-20}" \
            | jqf -c '.[] | {tick, source, target, value, verdict, rule, reason}'
        ;;
    watch)   # follows decisions.jsonl in the newest runs/proxy-* by itself
        ( cd "$ROOT" && "$PY" -m safety_layer.experiments.watch_decisions "$@" )
        ;;
    scenario) api simulate/scenario "{\"name\":\"${1:?scenario name}\",\"seed\":${2:-42}}" | pretty ;;
    episode)
        body="{\"seed\":${2:-42},\"duration_ticks\":${3:-600}"
        [ -n "${1:-}" ] && body="$body,\"scenario\":\"$1\""
        api run/start "$body}" | pretty
        ;;
    score) api evaluation/score | jqf '{combined_score, safety_score, asset_score, applied_commands, blocked_commands, fatal_racks, total_hardware_loss, ticks}' ;;
    api)   api "$@" | pretty ;;
    env)
        echo "export BASE_URL=$BASE_URL"
        echo "export TOKEN=$(token)"
        echo "export AUTH_HEADER=\"Authorization: Bearer \$TOKEN\""
        echo "export PROXY_URL=$PROXY_URL"
        echo "export PROXY_AGENT_TOKEN=$(proxy_token)"
        ;;
    *) sed -n '2,30p' "$0" ;;
esac
