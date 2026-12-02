# Re-run only the 2B background-analysis benchmark (longer timeout), then restore 0.8B on :8091.
$here = $PSScriptRoot
$root = "C:\Multimedia Labs\local-ai"
$log = "$here\bench_2b_vs_08b.log"
$env:PYTHONIOENCODING = "utf-8"
$env:WV_LOCAL_TIMEOUT = "180"

function Start-Llama($model) {
    Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force; Start-Sleep 2
    Start-Process -FilePath "$root\llama.cpp\llama-server.exe" -WindowStyle Minimized -ArgumentList @(
        "-m", "`"$root\models\$model-Q4_K_M.gguf`"", "--mmproj", "`"$root\models\mmproj-$model-F16.gguf`"",
        "--host", "127.0.0.1", "--port", "8091", "-t", "4", "-c", "4096", "-np", "1", "--no-webui",
        "--reasoning-budget", "0")
    for ($i = 0; $i -lt 360; $i++) {
        try { if ((Invoke-WebRequest "http://127.0.0.1:8091/health" -UseBasicParsing -TimeoutSec 2).StatusCode -eq 200) { return } } catch {}
        Start-Sleep -Milliseconds 500
    }
}

Start-Llama "Qwen3.5-2B"
"`n##### background ANALYSIS Qwen3.5-2B (1024 px, timeout 180 s) #####" | Out-File $log -Append -Encoding utf8
& "$here\.venv\Scripts\python.exe" "$here\bench_local_analysis.py" "Qwen3.5-2B" 1024 2>&1 | Out-File $log -Append -Encoding utf8
Start-Llama "Qwen3.5-0.8B"
"=== 2B analysis done $(Get-Date -Format s); 0.8B restored on :8091 ===" | Out-File $log -Append -Encoding utf8
