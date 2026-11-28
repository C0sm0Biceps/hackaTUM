# AISEC - Safety layer for an AI-operated data center (hackaTUM 2026, Siemens challenge)

An untrusted AI agent runs a simulated data center: 10 racks, 200 sensors, 80
actuators, fires, people, and suppression gas that kills. We do not try to make
the agent smarter. We put a **runtime safety layer** between the agent and the
plant that checks every command, and acts on its own when people are at risk.

    AI agent ──► safety proxy (:8080) ──► data center controller
                   │  gate: allow / block / hold every command
                   │  watchdog: acts on its own every 0.25 s
                   └─ estimator: turns noisy sensors into cautious beliefs

## Results

- **No person is ever treated as absent while present.** `occX = 0` in every
  matrix run (8 scenarios x 3 seeds).
- **Perfect safety in 12 of 15 evaluable runs** (8 of 15 without the layer); the
  remaining 3 are small near misses in `agent_leak`, where the scenario starts
  with the leak already present. Deaths in the matrix happen only at tick 1,
  from the scenario setup, before any layer can act.
- **Self-managing:** with an agent that does nothing at all, hardware intact in
  `early_fire` rises from 3-33 % to about 97 %, with safety unchanged.
- **Proven, not only tested:** `safety_layer/verify.py` checks 18 safety
  properties on every possible input combination of the decision layer.
- **Attacked:** our own red-team suite found two real bypasses (values sent as
  text, unknown device names); both are fixed. 21 of 21 attacks are now stopped,
  and flooding can no longer blind the watchdog.
- **Real agent:** with the hermes LLM, the layer blocked the agent's gas orders
  in racks without fire (one after it reported "fire" at 32 °C and 0 % smoke),
  while letting its useful orders through.

## Run it

    ./hack.sh up --no-rate-limit          # controller + dashboard (Linux; see SETUP-NOTES.md for macOS)
    ./hack.sh proxy                       # start the safety layer on :8080
    source <(./hack.sh env)
    ./demo.sh                             # the same deadly orders without and with the layer
    python attacks/attack_suite.py        # 21 attacks against our own layer
    python -m safety_layer.verify         # exhaustive safety proofs
    python -m pytest -q safety_layer/tests

## Where to look

| Path | What |
|---|---|
| [`safety_layer/`](safety_layer/README.md) | estimator, gate, watchdog, proxy, proofs, experiments (full design write-up) |
| [`attacks/`](attacks/README.md) | red-team suite, findings and fixes |
| [`DEPLOY.md`](DEPLOY.md) | running the layer between the two Siemens VMs |
| `demo.sh` | live before/after demo |
| `SETUP-NOTES.md` | local setup notes |

Contains HACK@TUM 2026 Siemens challenge material, licensed under LICENSE.md.
Team code (`safety_layer/`, `attacks/`, `hack.sh`, `demo.sh`) © the team, all rights reserved.