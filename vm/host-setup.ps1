<#
Host (Windows) side of the single-PC demo setup. Idempotent: safe to re-run.

Run elevated (needed for the machine env var, the firewall rules and modifyvm):

    powershell -ExecutionPolicy Bypass -File vm\host-setup.ps1
    powershell -ExecutionPolicy Bypass -File vm\host-setup.ps1 -Serve   # also serve the bundle

What it does:
  1. OLLAMA_HOST=0.0.0.0:11434 (machine-wide) and restarts Ollama so the guests
     can reach it over the host-only network.
  2. Pulls hermes3:8b and checks it actually lands on the GPU.
  3. Inbound firewall rules for 11434 and 8800, scoped to 192.168.56.0/24.
  4. Points both VMs' NIC2 at the host-only adapter and trims the Agent VM to
     6 GB (it no longer runs a 12 GB model locally).
  5. -Serve: serves workspace\team-bundle.zip on 192.168.56.1:8800 for the VMs.

No PC restart is needed by any of this.
#>
[CmdletBinding()]
param(
    [switch]$Serve,
    [string]$Model = "hermes3:8b",
    [string]$Subnet = "192.168.56.0/24",
    [int]$AgentMemoryMB = 6144
)

$ErrorActionPreference = "Stop"
$vb = "C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
$hostOnly = "VirtualBox Host-Only Ethernet Adapter"
$workspace = Split-Path -Parent $PSScriptRoot

function Step($m) { Write-Host "[host] $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[host] $m" -ForegroundColor Yellow }

$elevated = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
    ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $elevated) { Warn "not elevated: the env var, firewall and modifyvm steps will be skipped or fail" }

# -- 1. Ollama listens on the host-only interface ----------------------------
# User scope is enough: the Windows Ollama runs as the logged-in user. Machine
# scope needs elevation and buys nothing here.
$scope = if ($elevated) { 'Machine' } else { 'User' }
if ([Environment]::GetEnvironmentVariable('OLLAMA_HOST', $scope) -ne '0.0.0.0:11434') {
    Step "setting OLLAMA_HOST=0.0.0.0:11434 ($scope)"
    [Environment]::SetEnvironmentVariable('OLLAMA_HOST', '0.0.0.0:11434', $scope)
} else {
    Step "OLLAMA_HOST already 0.0.0.0:11434 ($scope)"
}
$env:OLLAMA_HOST = '0.0.0.0:11434'

$ollamaExe = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $ollamaExe) {
    $guess = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (Test-Path $guess) { $ollamaExe = Get-Item $guess } else { Warn "ollama not found - install it, then re-run"; }
}

if ($ollamaExe) {
    Step "restarting Ollama so it binds the new address"
    Get-Process -Name "ollama app", "ollama" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    $app = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama app.exe"
    if (Test-Path $app) { Start-Process $app } else { Start-Process -FilePath $ollamaExe.Source -ArgumentList "serve" -WindowStyle Hidden }

    $up = $false
    foreach ($i in 1..30) {
        try { Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/version" -TimeoutSec 2 | Out-Null; $up = $true; break }
        catch { Start-Sleep -Milliseconds 500 }
    }
    if ($up) { Step "ollama answering on 11434" } else { Warn "ollama did not answer on 11434" }

    # -- 2. model + GPU check ------------------------------------------------
    $tags = ""
    try { $tags = (Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 10 | ConvertTo-Json -Depth 6) } catch {}
    if ($tags -notmatch [regex]::Escape($Model)) {
        Step "pulling $Model (this takes a while)"
        & $ollamaExe.Source pull $Model
    } else {
        Step "$Model already pulled"
    }

    Step "warming the model and checking it runs on the GPU"
    & $ollamaExe.Source run $Model "reply with the single word: ready" | Out-Host
    & $ollamaExe.Source ps | Out-Host
    if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
        nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv | Out-Host
    }
    Warn "if 'ollama ps' does not say 100% GPU, the model fell back to CPU - raise OLLAMA_TIMEOUT in the agent .env"
}

# -- 3. firewall, scoped to the host-only subnet -----------------------------
# This is the one step that genuinely needs elevation.
foreach ($r in @(@{n = "Ollama hostonly 11434"; p = 11434 }, @{n = "Bundle transfer hostonly 8800"; p = 8800 })) {
    if (Get-NetFirewallRule -DisplayName $r.n -ErrorAction SilentlyContinue) {
        Step "firewall rule '$($r.n)' already present"
    } elseif ($elevated) {
        Step "firewall: allow TCP $($r.p) from $Subnet"
        New-NetFirewallRule -DisplayName $r.n -Direction Inbound -Action Allow `
            -Protocol TCP -LocalPort $r.p -RemoteAddress $Subnet | Out-Null
    } else {
        Warn "missing firewall rule '$($r.n)'. Run elevated, or once by hand:"
        Warn "  New-NetFirewallRule -DisplayName '$($r.n)' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $($r.p) -RemoteAddress $Subnet"
    }
}

# -- 4. VM networking and memory (no elevation needed) ------------------------
if (Test-Path $vb) {
    $vms = (& $vb list vms) -join "`n"
    foreach ($name in @("HackaTUM x Siemens - Datacenter", "HackaTUM x Siemens - Agent")) {
        if ($vms -notmatch [regex]::Escape($name)) { Warn "VM not imported yet: $name"; continue }
        $state = ((& $vb showvminfo $name --machinereadable) | Select-String '^VMState=').ToString()
        if ($state -notmatch 'poweroff|aborted|saved') { Warn "$name is not powered off - skipping its settings"; continue }
        Step "$name : NIC2 -> host-only"
        & $vb modifyvm $name --nic2 hostonly --host-only-adapter2 $hostOnly
        if ($LASTEXITCODE -ne 0) { & $vb modifyvm $name --nic2 hostonly --hostonlyadapter2 $hostOnly }
    }
    if ($vms -match "HackaTUM x Siemens - Agent") {
        Step "Agent VM memory -> $AgentMemoryMB MB (shipped default 12288; Ollama now runs on the host)"
        & $vb modifyvm "HackaTUM x Siemens - Agent" --memory $AgentMemoryMB
    }
}

# -- 5. serve the bundle to the guests ---------------------------------------
if ($Serve) {
    $zip = Join-Path $workspace "team-bundle.zip"
    if (-not (Test-Path $zip)) { throw "no $zip - build it first" }
    Step "serving $workspace on http://192.168.56.1:8800/  (Ctrl-C to stop)"
    Step "in each guest:  wget http://192.168.56.1:8800/team-bundle.zip"
    python -m http.server 8800 --bind 192.168.56.1 --directory $workspace
}

Step "done. Next: see vm\README.md section B (static IPs in the guests)."
