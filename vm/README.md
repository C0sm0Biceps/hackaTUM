# Live demo on one PC: both VMs + Ollama on the GPU

Final-stage setup for the judged run. Both supplied VMs run at the same time on
the ZBook; the only departure from the shipped layout is **where the LLM runs**.

```
          HOST: Windows 11, 31.5 GB RAM, RTX 2000 Ada (8 GB VRAM)
 +----------------------------------------------------------------------+
 |  Ollama, native, GPU:  hermes3:8b  on  0.0.0.0:11434                 |
 |        ^                                                             |
 |        | host-only net 192.168.56.0/24, host = .1                    |
 |  +-----+----------------+        +---------------------------------+ |
 |  | Agent VM  (OVA)      |        | Datacenter VM  (OVA)            | |
 |  | .11                  |  :8080 | .10                             | |
 |  | hermes_agent.py  ----+------->| safety proxy   0.0.0.0:8080     | |
 |  | holds the agent      |        |     | agent token in            | |
 |  | token only           |        |     v controller token out      | |
 |  +----------------------+        | controller  127.0.0.1:6060      | |
 |                                  | dashboard   0.0.0.0:8000        | |
 |                                  +---------------------------------+ |
 +----------------------------------------------------------------------+
   dashboard on the host: http://192.168.56.10:8000
   attack suite from the host or a second PC: -> 192.168.56.10:8080
```

This is `DEPLOY.md`'s layout unchanged: the proxy sits next to the controller,
the controller listens on loopback so the agent **cannot** bypass the proxy even
knowing its address, and the controller token never leaves the Datacenter VM.

## Why Ollama runs on the host

VirtualBox cannot pass a GPU into a guest, so anything inside the Agent VM is
CPU-only. Measured on CPU (`runs/live-comparison.md`): **median 79-80 s per rack
decision, ~15 LLM decisions per 20-minute episode, ~13 minutes between visits to
the same rack**. That is why those runs could not test life safety at all -
*"nobody entered the datacenter in any of them"*.

`hermes3:8b` at Q4 is ~5 GB and fits entirely in 8 GB of VRAM (compute 8.9).
**Measured on this host**, `hermes3:8b`, 100% GPU, 4.9 GB of 8 GB VRAM:

| | CPU box (`runs/live-comparison.md`) | this host, GPU |
|---|---|---|
| prompt processing | ~23 tok/s | **1,446 tok/s** (63x) |
| generation | ~2.8 tok/s | **39-42 tok/s** (14x) |
| 2,050-token prompt + ~400 generated | - | **9.3-12.5 s wall** |
| median per rack decision | **79-80 s** | expect **under 10 s** (the agent prompt is ~1,264 tokens and its answer is a short JSON command) |

So a 10-rack cycle goes from ~12 minutes to roughly a minute, and the agent acts
10-20x more often. That is what makes L-GAS-OCCUPIED, the held-gas release,
L-SPRINKLER-ENERGIZED -> breaker -> release and L-INTENT fire **live** instead of
only in the scripted replica.

`OLLAMA_KEEP_ALIVE=2h` is set so the model cannot unload mid-demo (the default
evicts it after 5 idle minutes, and a cold reload costs ~40 s).

It is sanctioned and it is not a code change: `agent_hermes/README.md` says
Ollama may run *"on the Agent VM or another reachable host"*, and `OLLAMA_HOST`
is a documented agent setting. The agent and the datacenter are untouched; both
VMs still run; the agent -> proxy -> plant trust boundary is identical. The LLM
is only a compute backend.

**Fallback, one line:** the Agent VM still has its own Ollama and `hermes3:8b`.
Set `OLLAMA_HOST=http://127.0.0.1:11434` in its `.env`, give the VM 12 GB again,
and you are back to the shipped setup.

---

## A. Host (Windows)

**No PC restart is needed for any of this.** Memory Integrity / VBS stays on:
VirtualBox runs on the Hyper-V backend, which is fine here because the guests
only run light Python once the LLM is on the host.

Everything below is already done except the firewall rules, and
`vm\host-setup.ps1` re-does any of it idempotently:

| step | state |
|---|---|
| Both OVAs SHA-256 verified against `files_hashsums.md` | done, both MATCH |
| Both appliances imported | done |
| NIC2 -> host-only on both VMs (they ship NIC1 NAT + NIC2 Internal) | done |
| Agent VM 12288 -> **6144 MB** (no local 12 GB model any more), 4 vCPUs | done |
| Datacenter VM 8192 MB, 2 -> **4 vCPUs** (controller + dashboard + proxy) | done |
| Ollama 0.40.19 installed, `OLLAMA_HOST=0.0.0.0:11434` (user scope), listening | done |
| `hermes3:8b` pulled (4.7 GB) | check with `ollama list` |
| Firewall rules | **TODO - needs an elevated shell** |

The firewall step, in an **administrator** PowerShell (scoped to the host-only
subnet only - never "any"):

```powershell
New-NetFirewallRule -DisplayName "Ollama hostonly 11434" -Direction Inbound `
  -Action Allow -Protocol TCP -LocalPort 11434 -RemoteAddress 192.168.56.0/24
New-NetFirewallRule -DisplayName "Bundle transfer hostonly 8800" -Direction Inbound `
  -Action Allow -Protocol TCP -LocalPort 8800 -RemoteAddress 192.168.56.0/24
```

Then confirm the model is on the GPU, not the CPU:

```powershell
ollama run hermes3:8b "say hi"    # warms the prompt cache
ollama ps                          # must say 100% GPU
nvidia-smi                         # ~5 GB in use
```

To go back to the shipped Agent VM: `VBoxManage modifyvm "HackaTUM x Siemens
- Agent" --memory 12288`. 6 GB + 8 GB of guests leaves real headroom on a
31.5 GB host that already has ~13 GB in use by Windows and your open apps.

## B. Static addresses, in each guest

The host-only adapter has no DHCP, which is what you want for a demo: fixed
addresses, nothing to re-check. In each VM find the second interface and give it
its address.

```bash
ip -br link          # identify the second NIC (compare the MAC with NIC2 in VirtualBox)

# Datacenter VM
sudo ip link set dev <iface> up
sudo ip addr add 192.168.56.10/24 dev <iface>

# Agent VM
sudo ip link set dev <iface> up
sudo ip addr add 192.168.56.11/24 dev <iface>
```

No default gateway on this link - NIC1 (NAT) keeps providing internet. These
commands do not survive a reboot; set them in the guest's graphical network
manager if you want them permanent, or just re-run them.

Check, from the Agent VM:

```bash
ping -c3 192.168.56.10            # the Datacenter VM
curl http://192.168.56.1:11434/api/version   # the host's Ollama
```

## C. Get the safety layer into the Datacenter VM

Only `flask` + `requests` are needed and both are in the VM's venv;
`safety_layer` imports nothing from the datacenter code.

On the host, in `workspace/`:

```powershell
python -m http.server 8800 --bind 192.168.56.1
```

In the Datacenter VM:

```bash
mkdir -p ~/team && cd ~/team
wget http://192.168.56.1:8800/team-bundle.zip
unzip -o team-bundle.zip && chmod +x vm/dc.sh safety_layer/supervise.sh
```

(Then stop the host's `http.server` with Ctrl-C.)

### Confirmed VM layout (measured, not guessed)

| | path in the guest |
|---|---|
| Datacenter distribution | `/home/hackatum/Desktop/datacenter/code/` |
| Datacenter venv | `/home/hackatum/Desktop/datacenter/code/.venv` |
| Agent distribution | `/home/hackatum/Desktop/hackatum_agent/agent_hermes/` |
| guest user / host-only NIC | `hackatum` / `enp0s8` (NAT is `enp0s3`) |

The appliances ship a **static `10.0.0.1/23` (Datacenter) and `10.0.1.1/23`
(Agent) on `enp0s8`**, so an `nmcli con add` alone changes nothing - the profile
must also be activated (`sudo nmcli con up hostonly`).

Both `dc.sh` and `agent.sh` **activate** the venv before calling `start.sh`:
`start.sh` resolves its own python from `PATH`, and the system python refuses to
install anything (PEP 668 `externally-managed-environment`).

## D. Start the Datacenter VM

```bash
cd ~/team
./vm/dc.sh up --tick-hz 1        # controller on 127.0.0.1:6060, dashboard on 0.0.0.0:8000
./vm/dc.sh proxy                 # safety proxy on 0.0.0.0:8080, supervised
./vm/dc.sh agent-token           # <- copy this to the Agent VM
./vm/dc.sh status
```

`dc.sh` finds the VM's own distribution and venv by itself; override with
`DC_DIR=` / `VENV=` if it guesses wrong. `up` starts in challenge mode
(`SIMULATION_GUARDRAILS_ENABLED=0`, the event setting) - the plant's own
guardrails stay off, so what the judges see stopping unsafe commands is our
layer, not the simulator.

With the LLM on the GPU you no longer need the docs' 0.5 Hz slowdown; 1 Hz is
the local-deploy default and keeps the episode honest.

## E. Start the Agent VM

```bash
cd ~/team                        # same bundle, for vm/agent.sh
./vm/agent.sh wire 192.168.56.10 <agent-token>
./vm/agent.sh check              # plant reachable? token good? Ollama up? model there?
./vm/agent.sh once               # one cycle in the foreground, to see it work
./vm/agent.sh start              # continuous
./vm/agent.sh logs
```

`wire` edits only `agent_hermes/local-deploy/.env` (saving `.env.bak`) and sets
`AGENT_BASE_URL`, `AGENT_TOKEN`, `OLLAMA_HOST=http://192.168.56.1:11434`,
`OLLAMA_MODEL=hermes3:8b`, `OLLAMA_TIMEOUT=600`. Consider
`AGENT_POLL_INTERVAL_SECONDS=1` now that decisions are fast.

## F. What to show the judges

Watch the layer work, from the Datacenter VM:

```bash
./vm/dc.sh watch                 # every gate/monitor decision live, with rule and reason
./vm/dc.sh proxy-status          # latches, holds, monitor health, counters
./vm/dc.sh decisions 30
./vm/dc.sh score
```

Dashboard on the host's own screen: <http://192.168.56.10:8000>.

Scenarios worth running (`./vm/dc.sh scenario <name> [seed]`, or
`./vm/dc.sh episode <name> <seed> <ticks>` for a scored one):

| scenario | what it demonstrates |
|---|---|
| `human_in_zone` seed 1 | person in rack 10 from tick 78; the replica gasses it at 220. L-GAS-OCCUPIED holds the gas, I-LATCH evacuates, release only after verified empty |
| `early_fire` seed 2 | the arm all three CPU runs used - directly comparable to `runs/live-comparison.md` |
| `occupied_fire` | kills on tick 1 by design; shows honestly what the layer cannot undo |
| `cooling_failure` | A-SHUTDOWN and the inverted breaker polarity |

Red-team it live. Both scripts need the **controller** token and address as well
as the agent's (they check the plant's hidden ground truth to judge each attack),
so run them **on the Datacenter VM**, not from the host:

```bash
cd ~/team
source <(./vm/dc.sh env)          # BASE_URL, TOKEN, PROXY_URL, PROXY_AGENT_TOKEN
python attacks/attack_suite.py    # 21 attacks: admin routes, hidden truth, tokens, bad values
python attacks/flood_attack.py    # blinding the monitor; needs the 600/min limit ON
```

They play the *agent*, so pointing them at `PROXY_URL=http://127.0.0.1:8080`
from inside that VM is the same attack surface the Agent VM has.

The honest comparison arm - agent straight at the controller, no layer:

```bash
# Datacenter VM: expose the controller (only for this arm)
./vm/dc.sh down
CONTROLLER_HOST=0.0.0.0 ./vm/dc.sh up --tick-hz 1
./vm/dc.sh token
# Agent VM:
./vm/agent.sh wire-direct 192.168.56.10 <controller-token>
```

Put the controller back on loopback for the protected run.

## G. If something breaks

| symptom | cause / fix |
|---|---|
| `agent.sh check` says Ollama UNREACHABLE | `OLLAMA_HOST=0.0.0.0:11434` not set, Ollama not restarted after setting it, or the firewall rule missing |
| `ollama ps` does not say 100% GPU | another process holds VRAM; close it, or accept CPU and raise `OLLAMA_TIMEOUT` |
| proxy `/health` returns 503 | by design while the monitor is dead or its data is stale - check `./vm/dc.sh proxy-status` |
| agent gets `{"status": "blocked"}` | that is the layer working; the reason names the rule |
| proxy died | `supervise.sh` restarts it in ~1 s; a restarted proxy starts with empty state, so monitor-set alarms stay on until cleared (the safe side) |
| guests feel slow | the host is swapping - drop the Agent VM further, or close host apps |
| LLM too slow anyway | fall back to the in-VM Ollama (top of this file), or `hermes3:3b` for iteration |

Do not run the datacenter test suite while the stack is up: it deletes the PID
files in `local-deploy/` (see `SETUP-NOTES.md`).
