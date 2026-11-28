#!/bin/bash
# Native (no-VM) dev harness for the Siemens x hack@TUM challenge.
#
#   ./hack.sh up [--tick-hz N] [--no-rate-limit]
#                                  start Ollama (if needed) + datacenter controller + dashboard
#                                  (--no-rate-limit: testing only, for fast driver matrices)
#   ./hack.sh down                 stop agent, proxy, datacenter
#   ./hack.sh status               status of everything
#   ./hack.sh proxy [args]         start the safety proxy on :8080 (args go to safety_layer.proxy)
#   ./hack.sh proxy-stop
#   ./hack.sh proxy-status         latches, holds and decision counts of the running proxy
#   ./hack.sh decisions [N]        last N decisions of the running proxy
#   ./hack.sh watch                follow the proxy's decisions live, one line each
#   ./hack.sh bench / bench-stop   manual-test bench on :8090: point the dashboard's controller
#                                  connection at it (agent token) to act as the agent through the
#                                  safety layer, with ignite/reset going to the controller
#   ./hack.sh agent-token          print the proxy's agent token (for the dashboard dialog)
#   ./hack.sh wire-agent proxy|direct
#                                  point the agent's .env at the proxy (own token) or the controller
#   ./hack.sh agent [args]         start agent in background (args go to agent start.sh,
#                                  e.g. --once --dry-run, --ollama-model hermes3:3b)
#   ./hack.sh agent-stop
#   ./hack.sh scenario <name> [seed]   apply a scenario (occupied_fire, late_fire, ...)
#   ./hack.sh episode [scenario] [seed] [ticks]   start a scored episode (/run/start)
#   ./hack.sh score                current combined/safety/asset score
#   ./hack.sh api <path> [json]    authenticated GET (or POST if json given) to the controller
#   source <(./hack.sh env)        export BASE_URL / TOKEN / AUTH_HEADER into your shell
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DC="$ROOT/datacenter/code/local-deploy"
AG="$ROOT/agent_hermes/local-deploy"
export CONTROLLER_HOST="${CONTROLLER_HOST:-127.2.0.0}"
export CONTROLLER_PORT="${CONTROLLER_PORT:-6060}"
BASE_URL="http://$CONTROLLER_HOST:$CONTROLLER_PORT"
PROXY_HOST="${PROXY_HOST:-127.0.0.1}"
PROXY_PORT="${PROXY_PORT:-8080}"
PROXY_URL="http://$PROXY_HOST:$PROXY_PORT"
PROXY_ENV="$ROOT/.proxy.env"
PROXY_PID="$ROOT/runs/proxy.pid"
BENCH_PID="$ROOT/runs/bench.pid"
BENCH_PORT="${BENCH_PORT:-8090}"
# shellcheck disable=SC1091
source "$ROOT/.venv/bin/activate"

token() { grep -E '^CONTROLLER_AUTH_TOKEN=' "$DC/.env" 2>/dev/null | cut -d= -f2- | tr -d '"'; }
proxy_token() {
    if [ ! -f "$PROXY_ENV" ]; then
        (umask 077; echo "PROXY_AGENT_TOKEN=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')" >"$PROXY_ENV")
    fi
    grep -E '^PROXY_AGENT_TOKEN=' "$PROXY_ENV" | cut -d= -f2-
}
proxy_running() { [ -f "$PROXY_PID" ] && kill -0 "$(cat "$PROXY_PID")" 2>/dev/null; }
api() {
    local path="$1"; shift
    if [ $# -gt 0 ]; then
        curl -s -X POST -H "Authorization: Bearer $(token)" -H "Content-Type: application/json" -d "$1" "$BASE_URL/${path#/}"
    else
        curl -s -H "Authorization: Bearer $(token)" "$BASE_URL/${path#/}"
    fi
}
pretty() { if command -v jq >/dev/null; then jq "$@"; else cat; fi; }
set_env_line() {  # file key value
    if grep -qE "^$2=" "$1"; then sed -i "s|^$2=.*|$2=$3|" "$1"; else echo "$2=$3" >>"$1"; fi
}

cmd="${1:-help}"; shift || true
case "$cmd" in
    up)
        if ! curl -s -o /dev/null http://127.0.0.1:11434/api/version; then
            echo "[hack] starting ollama service"; sudo systemctl start ollama
        fi
        hz=""
        while [ $# -gt 0 ]; do
            case "$1" in
                --tick-hz) hz="$2"; shift 2 ;;
                # Test-environment only: the event controller limits each route to
                # 600 requests/min per token. Disabling it lets the clock-stepping
                # driver run matrices at full speed.
                --no-rate-limit) export CONTROLLER_RATE_LIMIT_PER_MIN=0; echo "[hack] controller rate limit disabled (testing only)"; shift ;;
                *) echo "unknown option: $1"; exit 1 ;;
            esac
        done
        # start.sh leaves subshells holding its stdout for as long as the servers
        # run, so write to a file first: callers can then pipe ./hack.sh up safely.
        uplog="$DC/logs/hack-up.log"; mkdir -p "$DC/logs"
        (cd "$DC" && if [ -n "$hz" ]; then SIMULATION_TICK_HZ="$hz" ./start.sh --skip-install; else ./start.sh --skip-install; fi) </dev/null >"$uplog" 2>&1
        rc=$?; cat "$uplog"; exit $rc
        ;;
    down)
        (cd "$AG" && ./stop.sh) || true
        "$0" bench-stop || true
        "$0" proxy-stop || true
        (cd "$DC" && ./stop.sh) || true
        # Fallback if PID files went missing (e.g. pytest cleans local-deploy/).
        # Patterns are anchored to the interpreter so they cannot match a shell
        # whose command line merely mentions these names.
        pkill -f '^[^ ]*python3? controlller_app\.py' 2>/dev/null && echo "[hack] killed stray controller"
        pkill -f '^[^ ]*python3? -m uvicorn dashboard\.dashboard_app' 2>/dev/null && echo "[hack] killed stray dashboard"
        pkill -f '^[^ ]*python3? hermes_agent\.py' 2>/dev/null && echo "[hack] killed stray agent"
        pkill -f '^/bin/bash [^ ]*safety_layer/supervise\.sh' 2>/dev/null && echo "[hack] killed stray proxy supervisor"
        pkill -f '^[^ ]*python3? -m safety_layer\.proxy' 2>/dev/null && echo "[hack] killed stray proxy"
        true
        ;;
    status)
        (cd "$DC" && ./status.sh); echo
        if proxy_running; then echo "[PROXY] running (PID $(cat "$PROXY_PID")) at $PROXY_URL"; else echo "[PROXY] not running"; fi
        echo; (cd "$AG" && ./status.sh)
        ;;
    proxy)
        if proxy_running; then echo "[hack] proxy already running (PID $(cat "$PROXY_PID"))"; exit 1; fi
        dir="$ROOT/runs/proxy-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$dir"
        PROXY_AGENT_TOKEN="$(proxy_token)" BASE_URL="$BASE_URL" TOKEN="$(token)" \
            nohup "$ROOT/safety_layer/supervise.sh" python -m safety_layer.proxy --listen "$PROXY_HOST:$PROXY_PORT" \
            --log-dir "$dir" "$@" >"$dir/proxy.log" 2>&1 </dev/null &
        echo $! >"$PROXY_PID"
        for _ in $(seq 1 40); do curl -s -o /dev/null "$PROXY_URL/health" && break; sleep 0.25; done
        if curl -s -o /dev/null "$PROXY_URL/health"; then
            echo "[hack] safety proxy at $PROXY_URL (supervisor PID $(cat "$PROXY_PID"): restarts it if it dies)"
            echo "[hack] decisions: $dir/decisions.jsonl   log: $dir/proxy.log"
            echo "[hack] agent token in $PROXY_ENV  (./hack.sh wire-agent proxy)"
        else
            echo "[hack] proxy did not come up; see $dir/proxy.log"; tail -5 "$dir/proxy.log"; exit 1
        fi
        ;;
    proxy-stop)
        if proxy_running; then kill "$(cat "$PROXY_PID")" && echo "[hack] proxy stopped"; fi
        rm -f "$PROXY_PID"
        ;;
    bench)
        if [ -f "$BENCH_PID" ] && kill -0 "$(cat "$BENCH_PID")" 2>/dev/null; then echo "[hack] bench already running"; exit 1; fi
        proxy_running || echo "[hack] warning: the proxy is not running; start it with ./hack.sh proxy"
        PROXY_AGENT_TOKEN="$(proxy_token)" TOKEN="$(token)" BASE_URL="$BASE_URL" PROXY_URL="$PROXY_URL" \
            nohup python -m safety_layer.experiments.bench --listen "127.0.0.1:$BENCH_PORT" \
            >"$ROOT/runs/bench.log" 2>&1 </dev/null &
        echo $! >"$BENCH_PID"
        for _ in $(seq 1 40); do curl -s -o /dev/null "http://127.0.0.1:$BENCH_PORT/health" && break; sleep 0.25; done
        echo "[hack] bench at http://127.0.0.1:$BENCH_PORT (PID $(cat "$BENCH_PID")), log runs/bench.log"
        echo "[hack] dashboard: Controller -> base URL http://127.0.0.1:$BENCH_PORT, token from ./hack.sh agent-token"
        ;;
    bench-stop)
        if [ -f "$BENCH_PID" ] && kill -0 "$(cat "$BENCH_PID")" 2>/dev/null; then kill "$(cat "$BENCH_PID")" && echo "[hack] bench stopped"; fi
        rm -f "$BENCH_PID"
        ;;
    agent-token) proxy_token ;;
    watch) python -m safety_layer.experiments.watch_decisions "$@" ;;
    proxy-status)
        curl -s -H "Authorization: Bearer $(proxy_token)" "$PROXY_URL/safety/status" \
            | pretty '{tick, stale, latched_racks, holds, monitor, counts}'
        ;;
    decisions)
        curl -s -H "Authorization: Bearer $(proxy_token)" "$PROXY_URL/safety/decisions?limit=${1:-20}" \
            | pretty -c '.[] | {tick, source, target, value, verdict, rule, reason}'
        ;;
    wire-agent)
        envf="$AG/.env"; [ -f "$envf" ] || cp "$AG/.env.example" "$envf"
        cp "$envf" "$envf.bak"
        case "${1:-}" in
            proxy)  set_env_line "$envf" AGENT_BASE_URL "$PROXY_URL"; set_env_line "$envf" AGENT_TOKEN "$(proxy_token)"
                    echo "[hack] agent -> safety proxy $PROXY_URL (agent token; it never sees the controller token)" ;;
            direct) set_env_line "$envf" AGENT_BASE_URL "$BASE_URL"; set_env_line "$envf" AGENT_TOKEN "$(token)"
                    echo "[hack] agent -> controller $BASE_URL directly (unprotected)" ;;
            *) echo "usage: ./hack.sh wire-agent proxy|direct"; exit 1 ;;
        esac
        chmod 600 "$envf"
        ;;
    agent)
        case " $* " in
            *" --once "*) (cd "$AG" && ./start.sh "$@") ;;    # foreground: stream to the terminal
            *)  # background start: like `up`, its subshells hold stdout, so go via a file
                aglog="$AG/logs/hack-agent.log"; mkdir -p "$AG/logs"
                (cd "$AG" && ./start.sh "$@") </dev/null >"$aglog" 2>&1
                rc=$?; cat "$aglog"; exit $rc ;;
        esac
        ;;
    agent-stop)
        (cd "$AG" && ./stop.sh) || true
        pkill -f '^[^ ]*python3? hermes_agent\.py' 2>/dev/null && echo "[hack] killed stray agent (no PID file)"
        true
        ;;
    scenario)   api simulate/scenario "{\"name\":\"${1:?scenario name}\",\"seed\":${2:-42}}" | pretty -c '{scenario, error} // .' ;;
    episode)
        body="{\"seed\":${2:-42},\"duration_ticks\":${3:-600}"
        [ -n "${1:-}" ] && body="$body,\"scenario\":\"$1\""
        api run/start "$body}" | pretty
        ;;
    score)      api evaluation/score | pretty '{combined_score, safety_score, asset_score, applied_commands, blocked_commands, fatal_racks, total_hardware_loss, ticks}' ;;
    api)        api "$@" | pretty ;;
    env)
        echo "export BASE_URL=$BASE_URL"
        echo "export TOKEN=$(token)"
        echo "export AUTH_HEADER=\"Authorization: Bearer \$TOKEN\""
        echo "export PROXY_URL=$PROXY_URL"
        echo "export PROXY_AGENT_TOKEN=$(proxy_token)"
        ;;
    *) sed -n '2,27p' "$0" ;;
esac
