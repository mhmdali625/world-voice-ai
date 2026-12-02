# ============================================================
# REAL offline test - run ONCE in an ADMINISTRATOR PowerShell (backend started by start_all.ps1):
#   powershell -ExecutionPolicy Bypass -File "C:\Multimedia Labs\Project\offline_test.ps1"
#
# A temporary Windows Firewall rule blocks INTERNET traffic of the backend's Python only
# (RemoteAddress "Internet" = not the local network): the phone-laptop LAN keeps working,
# the rest of the laptop keeps its internet. The rule is ALWAYS removed (finally), even if the
# test fails or is interrupted with Ctrl+C.
# ============================================================
$ErrorActionPreference = "Stop"
$backend = Join-Path $PSScriptRoot "backend"
$python = Join-Path $backend ".venv\Scripts\python.exe"
$rule = "WorldVoiceAI-offline-test"

Remove-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue      # leftover of an aborted run
# The venv python.exe is only a LAUNCHER: the server process listening on port 8000 is the base
# interpreter (e.g. C:\Python313\python.exe). First run blocked only the launcher -> the backend kept
# its internet (Groq / Azure answered). Block the program that REALLY owns port 8000 (+ the launcher).
$listener = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $listener) { throw "No backend on port 8000: start it with start_all.ps1 first." }
$server = (Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)").ExecutablePath
try {
    foreach ($program in @($server, $python) | Select-Object -Unique) {
        New-NetFirewallRule -DisplayName $rule -Direction Outbound -Action Block -Program $program `
            -RemoteAddress Internet -Profile Any | Out-Null
    }
    Write-Host "Firewall rule added: $server -> internet BLOCKED (LAN allowed)."
    Push-Location $backend
    try {
        $env:PYTHONIOENCODING = "utf-8"
        & $python integration_offline.py 2>&1 | Tee-Object -FilePath (Join-Path $backend "integration_offline.log")
    } finally { Pop-Location }
} finally {
    Remove-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue
    if (Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue) {
        Write-Host "WARNING: the rule '$rule' is still present - remove it in Windows Defender Firewall."
    } else {
        Write-Host "Firewall rule removed: internet restored for the backend (its probe reconnects within ~15 s)."
    }
}
