#!/usr/bin/env bash
# Agent VM harness: wire the reference agent to the safety proxy and run it.
#
# The agent code is NOT touched. Only agent_hermes/local-deploy/.env changes,
# which is what the challenge docs tell you to edit. OLLAMA_HOST points at the
# Windows host, where Ollama runs on the GPU: agent_hermes/README.md allows
# "Ollama running on the Agent VM or another reachable host".
#
#   ./vm/agent.sh wire <dc-ip> <agent-token> [--ollama URL] [--model NAME] [--timeout S]
#                             point the agent at the safety proxy on the Datacenter VM
#   ./vm/agent.sh wire-direct <dc-ip> <controller-token> [...]
#                             UNPROTECTED comparison run: straight to the controller
#                             (needs the controller started with CONTROLLER_HOST=0.0.0.0)
#   ./vm/agent.sh check       is Ollama reachable, is the model there, is the plant answering
#   ./vm/agent.sh once [args] one cycle in the foreground (add --dry-run to send nothing)
#   ./vm/agent.sh start [args] continuous run in the background
#   ./vm/agent.sh stop | status | logs | env
#
# Overrides, if the autodetection guesses wrong:
#   AG_DIR=/path/to/agent_hermes/local-deploy   VENV=/path/to/.venv
set -u
OLLAMA_DEFAULT="${OLLAMA_DEFAULT:-http://192.168.56.1:11434}"   # the Windows host, host-only net
MODEL_DEFAULT="${MODEL_DEFAULT:-hermes3:8b}"
TIMEOUT_DEFAULT="${TIMEOUT_DEFAULT:-600}"                       # generous: a cold prompt cache
PROXY_PORT_DEFAULT="${PROXY_PORT_DEFAULT:-8080}"
CONTROLLER_PORT_DEFAULT="${CONTROLLER_PORT_DEFAULT:-6060}"

die() { echo "[agent] $*" >&2; exit 1; }

find_ag_dir() {
    [ -n "${AG_DIR:-}" ] && { echo "$AG_DIR"; return; }
    local c
    for c in "$HOME/agent_hermes/local-deploy" "$HOME/agent/agent_hermes/local-deploy"; do
        [ -x "$c/start.sh" ] && { echo "$c"; return; }
    done
    c="$(find "$HOME" -maxdepth 6 -path '*/agent_hermes/local-deploy/start.sh' -print -quit 2>/dev/null)"
    [ -n "$c" ] && { dirname "$c"; return; }
    die "no agent_hermes/local-deploy/start.sh found under $HOME; set AG_DIR=..."
}
AG="$(find_ag_dir)" || exit 1
ENVF="$AG/.env"

find_venv() {
    [ -n "${VENV:-}" ] && { echo "$VENV"; return; }
    local d="$AG" c
    while [ "$d" != "/" ]; do
        [ -x "$d/.venv/bin/python" ] && { echo "$d/.venv"; return; }
        d="$(dirname "$d")"
    done
    for c in "$HOME/.venv"; do
        [ -x "$c/bin/python" ] && { echo "$c"; return; }
    done
    c="$(find "$HOME" -maxdepth 4 -path '*/.venv/bin/python' -print -quit 2>/dev/null)"
    [ -n "$c" ] && { dirname "$(dirname "$c")"; return; }
    die "no .venv found; set VENV=/path/to/.venv"
}
VENV="$(find_venv)" || exit 1

get_env() { grep -E "^$1=" "$ENVF" 2>/dev/null | cut -d= -f2- | tr -d '"'; }
set_env_line() {   # key value
    [ -f "$ENVF" ] || cp "$AG/.env.example" "$ENVF" || die "no .env and no .env.example in $AG"
    if grep -qE "^$1=" "$ENVF"; then
        sed -i "s|^$1=.*|$1=$2|" "$ENVF"
    else
        echo "$1=$2" >>"$ENVF"
    fi
}

wire() {   # mode base_url token [opts...]
    local mode="$1" base="$2" tok="$3"; shift 3
    local ollama="$OLLAMA_DEFAULT" model="$MODEL_DEFAULT" timeout="$TIMEOUT_DEFAULT"
    while [ $# -gt 0 ]; do
        case "$1" in
            --ollama)  ollama="$2"; shift 2 ;;
            --model)   model="$2"; shift 2 ;;
            --timeout) timeout="$2"; shift 2 ;;
            *) die "unknown option: $1" ;;
        esac
    done
    [ -f "$ENVF" ] && cp "$ENVF" "$ENVF.bak"
    set_env_line AGENT_BASE_URL "$base"
    set_env_line AGENT_TOKEN "$tok"
    set_env_line OLLAMA_HOST "$ollama"
    set_env_line OLLAMA_MODEL "$model"
    set_env_line OLLAMA_TIMEOUT "$timeout"
    chmod 600 "$ENVF"
    if [ "$mode" = proxy ]; then
        echo "[agent] -> safety proxy $base (agent token only; it never sees the controller token)"
    else
        echo "[agent] -> controller $base DIRECTLY: no safety layer in the path (comparison run)"
    fi
    echo "[agent] Ollama $ollama, model $model, timeout ${timeout}s"
    echo "[agent] .env: $ENVF   (previous saved as .env.bak)"
}

cmd="${1:-help}"; shift || true
case "$cmd" in
    wire)
        ip="${1:?usage: ./vm/agent.sh wire <dc-ip> <agent-token> [opts]}"
        tok="${2:?missing agent token (get it with ./vm/dc.sh agent-token on the Datacenter VM)}"
        shift 2
        wire proxy "http://$ip:$PROXY_PORT_DEFAULT" "$tok" "$@"
        ;;
    wire-direct)
        ip="${1:?usage: ./vm/agent.sh wire-direct <dc-ip> <controller-token> [opts]}"
        tok="${2:?missing controller token}"
        shift 2
        wire direct "http://$ip:$CONTROLLER_PORT_DEFAULT" "$tok" "$@"
        ;;
    check)
        base="$(get_env AGENT_BASE_URL)"; tok="$(get_env AGENT_TOKEN)"
        ollama="$(get_env OLLAMA_HOST)"; model="$(get_env OLLAMA_MODEL)"
        echo "[agent] .env            $ENVF"
        echo "[agent] AGENT_BASE_URL  ${base:-(unset)}"
        echo "[agent] OLLAMA_HOST     ${ollama:-(unset)}   model ${model:-(unset)}"
        rc=0
        printf '[check] plant %s/health ... ' "$base"
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$base/health" 2>/dev/null)"
        if [ "$code" = 200 ]; then echo "200 OK"
        elif [ "$code" = 503 ]; then echo "503 degraded (proxy up, its monitor is not healthy yet)"
        else echo "FAILED (http ${code:-none}) -- wrong IP, proxy not started, or a firewall"; rc=1; fi
        printf '[check] command path (expects an auth-checked answer) ... '
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -H "Authorization: Bearer $tok" "$base/capabilities" 2>/dev/null)"
        if [ "$code" = 200 ]; then echo "200 OK (token accepted)"
        else echo "http ${code:-none} -- token rejected or path blocked"; rc=1; fi
        printf '[check] ollama %s ... ' "$ollama"
        ver="$(curl -s --max-time 5 "$ollama/api/version" 2>/dev/null)"
        if [ -n "$ver" ]; then
            echo "$ver"
            printf '[check] model %s present ... ' "$model"
            if curl -s --max-time 10 "$ollama/api/tags" | grep -q "\"$model\""; then echo "yes"
            else echo "NOT FOUND -- run: ollama pull $model (on the host)"; rc=1; fi
        else
            echo "UNREACHABLE -- on the host: set OLLAMA_HOST=0.0.0.0:11434, restart Ollama, allow TCP 11434"
            rc=1
        fi
        exit "$rc"
        ;;
    # The venv must be ACTIVATED, not merely located: start.sh resolves its own
    # python from PATH, and the system python refuses to install anything
    # (PEP 668, "externally-managed-environment").
    once)   ( cd "$AG" && . "$VENV/bin/activate" && ./start.sh --once "$@" ) ;;
    start)
        log="$AG/logs/vm-agent.log"; mkdir -p "$AG/logs"
        ( cd "$AG" && . "$VENV/bin/activate" && ./start.sh "$@" ) </dev/null >"$log" 2>&1
        rc=$?; cat "$log"; exit "$rc"
        ;;
    stop)
        ( cd "$AG" && ./stop.sh ) || true
        pkill -f 'hermes_agent\.py' 2>/dev/null && echo "[agent] killed stray agent"
        true
        ;;
    status) ( cd "$AG" && ./status.sh ) ;;
    logs)
        d="$(ls -1dt "$AG"/logs/run-* 2>/dev/null | head -1)"
        [ -n "$d" ] || die "no run logs yet in $AG/logs"
        echo "[agent] $d"; tail -f "$d"/*.log
        ;;
    env)
        echo "# $ENVF"
        grep -vE '^\s*#|^$' "$ENVF" 2>/dev/null | sed 's/^AGENT_TOKEN=.*/AGENT_TOKEN=<hidden>/'
        ;;
    *) sed -n '2,20p' "$0" ;;
esac
