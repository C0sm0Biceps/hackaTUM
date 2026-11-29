#!/usr/bin/env bash
# Failure drill: kill the safety proxy and measure how long the plant is
# unprotected before the supervisor brings it back.
#
#   bash vm/kill_drill.sh
#
# Kills ONLY the proxy process. Note that the supervisor's own command line
# contains "safety_layer.proxy" (it is its argument), so a naive
#   pkill -f safety_layer.proxy
# kills the supervisor too and nothing ever restarts - which defeats the point.
# We therefore select by /proc/<pid>/comm instead of by pattern.
set -u
URL="${URL:-http://127.0.0.1:8080/health}"

proxy_pids() {   # only processes whose executable is python
    local p
    for p in $(pgrep -f 'safety_layer\.proxy' 2>/dev/null); do
        [ -r "/proc/$p/comm" ] || continue
        case "$(cat "/proc/$p/comm")" in
            python*) echo "$p" ;;
        esac
    done
}

now() { date +%s.%3N; }

echo "=== safety proxy failure drill ==="
echo "all matching pids : $(pgrep -f 'safety_layer\.proxy' | tr '\n' ' ')"
before="$(proxy_pids | tr '\n' ' ')"
echo "proxy process(es) : $before   <- only these get killed"
echo "supervisor stays  : $(pgrep -f 'supervise\.sh' | tr '\n' ' ')"

if [ -z "${before// /}" ]; then
    echo "no proxy running - start it with ./vm/dc.sh proxy"
    exit 1
fi

code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "$URL")"
echo "health before     : $code"

t0="$(now)"
# shellcheck disable=SC2086
kill -9 $before
echo "killed at         : $(date +%T.%3N)"

# wait for it to actually go away, then for it to come back
gone=""
while :; do
    c="$(curl -s -o /dev/null -w '%{http_code}' --max-time 1 "$URL" 2>/dev/null)"
    [ "$c" = "000" ] || [ -z "$c" ] && { gone="$(now)"; break; }
    sleep 0.05
    # if it never goes down, say so rather than pretending
    awk -v a="$t0" -v b="$(now)" 'BEGIN{exit !(b-a > 5)}' && { echo "never went down within 5 s"; break; }
done

back=""
while :; do
    c="$(curl -s -o /dev/null -w '%{http_code}' --max-time 1 "$URL" 2>/dev/null)"
    case "$c" in
        200|503) back="$(now)"; echo "answering again   : $(date +%T.%3N)  (HTTP $c)"; break ;;
    esac
    sleep 0.05
    awk -v a="$t0" -v b="$(now)" 'BEGIN{exit !(b-a > 60)}' && { echo "did NOT come back within 60 s"; break; }
done

after="$(proxy_pids | tr '\n' ' ')"
echo "proxy process(es) : $after   <- new pid means the supervisor restarted it"
if [ -n "$back" ]; then
    awk -v a="$t0" -v b="$back" 'BEGIN{printf "UNPROTECTED FOR    : %.2f s\n", b-a}'
fi
echo "health after      : $(curl -s --max-time 2 "$URL")"
