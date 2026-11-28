# Deploying the safety layer on the Siemens VMs

The safety proxy runs on the **Datacenter VM**, next to the controller. The
agent on the **Agent VM** talks only to the proxy. The controller token never
leaves the Datacenter VM.

    Agent VM                      Datacenter VM
    hermes agent  ---- :8080 ---> safety proxy ---- 127.0.0.1:6060 ---> controller
                  (agent token)                (controller token)

## 1. Datacenter VM

Get the repo and start the controller **on localhost only**, so nothing
outside this VM can reach it directly:

    git clone <this repo> ~/team && cd ~/team
    source ~/.venv/bin/activate          # the VM's existing venv (flask, requests)
    cd datacenter/code/local-deploy
    ./start.sh --controller-host 127.0.0.1
    cd ~/team

Start the proxy, reachable from the Agent VM:

    export TOKEN=$(grep CONTROLLER_AUTH_TOKEN datacenter/code/local-deploy/.env | cut -d= -f2)
    export PROXY_AGENT_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
    echo "agent token: $PROXY_AGENT_TOKEN"     # copy this to the Agent VM
    python -m safety_layer.proxy --listen 0.0.0.0:8080 \
        --controller http://127.0.0.1:6060 --log-dir runs/proxy

Check it from the same VM:

    curl http://127.0.0.1:8080/health

Every decision is logged to `runs/proxy/decisions.jsonl`.

## 2. Agent VM

In `agent_hermes/local-deploy/.env`:

    AGENT_BASE_URL=http://<DATACENTER-VM-IP>:8080
    AGENT_TOKEN=<agent token from step 1>

Check, then start the agent as usual:

    curl http://<DATACENTER-VM-IP>:8080/health

## Why this layout

- The agent can only reach the proxy. Even with the controller's address it
  cannot connect (the controller listens on localhost only), and it never
  sees the controller token.
- Admin and ground-truth routes are refused by the proxy, and the agent has
  its own rate limit, so it cannot use up the safety monitor's budget.
- If the proxy loses contact with the plant for 3 s, it fails closed: only
  protective commands (alarm on, evacuation light on, unlock, gas off) pass.

## Notes

- Port 8080 must be open between the two VMs.
- If you need the dashboard on the Datacenter VM, start it as usual; it does
  not change the agent's path.
- Tested with the local deployment (controller, proxy and attack suite on one
  machine). The VM steps use the same commands with the VM's IP address.