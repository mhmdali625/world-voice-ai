# ============================================================
# World Voice AI - ONE script to (re)start everything and PROVE which code runs.
#
#   powershell -ExecutionPolicy Bypass -File "C:\Multimedia Labs\Project\start_all.ps1"
#   ... -NoDashboard      do not start the dashboard dev server
#   ... -Stop             stop everything and exit
#
# APK #8 audit (M1): the phone test ran against a backend started BEFORE the round's changes.
# This script stops every old process on the backend / local AI / dashboard ports, starts the
# current code, then reads /health from the PHONE-FACING LAN address and compares the running
# build id with the id of the code on disk. It fails loudly if they differ.
# ============================================================
param([switch]$NoDashboard, [switch]$Stop)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$backend = Join-Path $root "backend"
$python = Join-Path $backend ".venv\Scripts\python.exe"
# Full paths: works even from shells whose PATH lacks System32.
$taskkill = Join-Path $env:SystemRoot "System32\taskkill.exe"
$pwsh = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"

function Stop-Port([int]$port, [string]$what) {
    $pids = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
              Select-Object -ExpandProperty OwningProcess -Unique)
    foreach ($procId in $pids) {
        if ($procId -le 4) { continue }
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
        if ($p) {
            Write-Host "  stopping $what (pid $procId, started $($p.CreationDate))"
            # uvicorn runs as a parent + worker: stop the whole tree.
            & $taskkill /PID $procId /T /F | Out-Null
            if ($p.ParentProcessId -and (Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)" -ErrorAction SilentlyContinue |
                    Where-Object { $_.CommandLine -match "uvicorn|vite|node" })) {
                & $taskkill /PID $p.ParentProcessId /T /F 2>$null | Out-Null
            }
        }
    }
    for ($i = 0; $i -lt 20; $i++) {
        if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { return }
        Start-Sleep -Milliseconds 250
    }
    throw "Port $port is still in use after stopping $what."
}

Write-Host "== stopping old processes"
Stop-Port 8000 "backend"
if (-not $NoDashboard -or $Stop) { Stop-Port 5173 "dashboard"; Stop-Port 5174 "dashboard (old manual start)" }
& (Join-Path $backend "start_local_ai.ps1") -Stop
if ($Stop) { Write-Host "Everything stopped."; exit 0 }

Write-Host "== starting local AI (Qwen 0.8B, faster-whisper, Piper)"
& (Join-Path $backend "start_local_ai.ps1")

Write-Host "== starting backend (own window: keep it open)"
$expected = (& $python (Join-Path $backend "build_info.py")).Trim()
Start-Process $pwsh -WorkingDirectory $backend -ArgumentList @(
    "-NoExit", "-Command",
    "`$host.UI.RawUI.WindowTitle = 'World Voice AI backend $expected'; & '$python' -m uvicorn main:app --host 0.0.0.0 --port 8000")

if (-not $NoDashboard) {
    Write-Host "== starting dashboard (own window)"
    Start-Process $pwsh -WorkingDirectory (Join-Path $root "dashboard") -ArgumentList @(
        "-NoExit", "-Command", "`$host.UI.RawUI.WindowTitle = 'World Voice AI dashboard'; npm run dev -- --host 127.0.0.1 --port 5173 --strictPort")
}

# The address the phone uses (default-route IPv4, as backend/network.py recommends).
$lan = $null
try {
    $udp = New-Object System.Net.Sockets.UdpClient
    $udp.Connect("10.255.255.255", 1)
    $lan = $udp.Client.LocalEndPoint.Address.ToString()
    $udp.Close()
} catch { }
if (-not $lan) { $lan = "127.0.0.1" }

Write-Host "== waiting for the backend on the phone-facing address http://${lan}:8000"
$health = $null
for ($i = 0; $i -lt 90; $i++) {
    try {
        $health = Invoke-RestMethod -Uri "http://${lan}:8000/health" -TimeoutSec 2
        break
    } catch { Start-Sleep -Seconds 1 }
}
if (-not $health) { throw "The backend did not answer on http://${lan}:8000/health within 90 s (see its window)." }

$listener = Get-NetTCPConnection -LocalPort 8000 -State Listen | Select-Object -First 1
$proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
Write-Host ""
Write-Host "  code on disk      : $expected"
Write-Host "  running (LAN)     : $($health.build)  started $($health.started)"
Write-Host "  port 8000 process : pid $($proc.ProcessId) started $($proc.CreationDate)"
if ($health.build -ne $expected) {
    throw "VERSION MISMATCH: the backend on port 8000 is not the code on disk. Do not test the phone."
}
if (-not $NoDashboard) {
    # Real HTTP check (APK #9: Vite listened on IPv6 ::1 only -> 127.0.0.1:5173 refused).
    $dash = $false
    for ($i = 0; $i -lt 40 -and -not $dash; $i++) {
        try { $dash = (Invoke-WebRequest "http://127.0.0.1:5173" -UseBasicParsing -TimeoutSec 2).StatusCode -eq 200 }
        catch { Start-Sleep -Seconds 1 }
    }
    if (-not $dash) { throw "The dashboard did not answer on http://127.0.0.1:5173 (see its window)." }
    Write-Host "  dashboard         : http://127.0.0.1:5173 (HTTP 200; laptop only, not on the LAN)"
}
Write-Host ""
Write-Host "OK - phone: Settings shows 'Laptop backend: build $expected'. Server address: http://${lan}:8000"
