# Qwen3.5 2B vs 0.8B, same questions, same machine, one after the other (no cloud).
#   powershell -ExecutionPolicy Bypass -File bench_2b_vs_08b.ps1
# Output: bench_2b_vs_08b.log. Leaves the 0.8B server running on :8091 at the end
# (0.8B stays the active model until the user decides).

$ErrorActionPreference = "Continue"
$here = $PSScriptRoot
$root = "C:\Multimedia Labs\local-ai"
$py = "$here\.venv\Scripts\python.exe"
$log = "$here\bench_2b_vs_08b.log"
$env:PYTHONIOENCODING = "utf-8"
"=== Qwen3.5 2B vs 0.8B  $(Get-Date -Format s) ===" | Out-File $log -Encoding utf8

function Stop-Llama { Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force; Start-Sleep 2 }

function Start-Llama($model) {
    Start-Process -FilePath "$root\llama.cpp\llama-server.exe" -WindowStyle Minimized -ArgumentList @(
        "-m", "`"$root\models\$model-Q4_K_M.gguf`"", "--mmproj", "`"$root\models\mmproj-$model-F16.gguf`"",
        "--host", "127.0.0.1", "--port", "8091", "-t", "4", "-c", "4096", "-np", "1", "--no-webui",
        "--reasoning-budget", "0")
    for ($i = 0; $i -lt 360; $i++) {
        try { if ((Invoke-WebRequest "http://127.0.0.1:8091/health" -UseBasicParsing -TimeoutSec 2).StatusCode -eq 200) { return } } catch {}
        Start-Sleep -Milliseconds 500
    }
}

foreach ($m in "Qwen3.5-0.8B", "Qwen3.5-2B") {
    Stop-Llama
    "`n##### Q&A $m (512 px) #####" | Out-File $log -Append -Encoding utf8
    & $py "$here\bench_local_vlm.py" "$root\models\$m-Q4_K_M.gguf" "$root\models\mmproj-$m-F16.gguf" 2>&1 |
        Out-File $log -Append -Encoding utf8
    Stop-Llama
    Start-Llama $m
    "`n##### background ANALYSIS $m (1024 px) #####" | Out-File $log -Append -Encoding utf8
    & $py "$here\bench_local_analysis.py" $m 1024 2>&1 | Out-File $log -Append -Encoding utf8
}
Stop-Llama
Start-Llama "Qwen3.5-0.8B"
"`n=== done $(Get-Date -Format s); 0.8B restored on :8091 ===" | Out-File $log -Append -Encoding utf8
