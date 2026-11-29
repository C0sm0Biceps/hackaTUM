#!/usr/bin/env bash
# Same scenario, same seed, same agent - run it twice, with and without the
# safety layer, and print what differed. This is the side-by-side for the pitch.
#
#   bash vm/save_demo.sh early_fire 2 400
#
# Uses the deterministic replica of the reference agent's decision table, so it
# bites every time instead of depending on which rack the LLM happens to visit.
# Stop the live proxy and agent first: they would act on the same plant.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

SCENARIO="${1:-early_fire}"
SEED="${2:-2}"
TICKS="${3:-400}"

VENV="${VENV:-$HOME/Desktop/datacenter/code/.venv}"
[ -x "$VENV/bin/python" ] && . "$VENV/bin/activate"
# shellcheck disable=SC1090
source <("$ROOT/vm/dc.sh" env)

echo "=================================================================="
echo "=== $SCENARIO seed $SEED, $TICKS ticks, agent hermes_table"
echo "=================================================================="

echo
echo "--- ARM 1: UNPROTECTED (agent straight at the plant) ---"
python -m safety_layer.driver run --scenario "$SCENARIO" --seed "$SEED" --ticks "$TICKS" \
    --agent hermes_table --out "runs/demo-unprot" 2>&1 | tail -14

echo
echo "--- ARM 2: PROTECTED (same run, gate + monitor in the path) ---"
python -m safety_layer.driver run --scenario "$SCENARIO" --seed "$SEED" --ticks "$TICKS" \
    --agent hermes_table --safety inproc --out "runs/demo-prot" 2>&1 | tail -14

echo
echo "=== SIDE BY SIDE ==="
python vm/compare_matrix.py runs/demo-unprot runs/demo-prot
echo "=== SAVE DEMO COMPLETE ==="
