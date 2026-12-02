# Offline printed-text OCR with the OCR engine BUILT INTO WINDOWS (Windows.Media.Ocr):
# no download, no Python package. Called by ocr_local.py.
#   powershell -NoProfile -ExecutionPolicy Bypass -File ocr_windows.ps1 <image path> <language tag>
# Output: one JSON object {"lines": [{"text", "x", "y", "w", "h"}], "language": "..."}
param([string]$Path, [string]$Lang = "en-US")
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Wait-WinRt($op, [Type]$type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    $null = $task.Wait(-1)
    $task.Result
}
$file = Wait-WinRt ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
$stream = Wait-WinRt ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Wait-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Wait-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new($Lang))
if ($null -eq $engine) { throw "no OCR engine for $Lang" }
$result = Wait-WinRt ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$lines = @()
foreach ($line in $result.Lines) {
    $xs = $line.Words | ForEach-Object { $_.BoundingRect.X }
    $ys = $line.Words | ForEach-Object { $_.BoundingRect.Y }
    $x2 = $line.Words | ForEach-Object { $_.BoundingRect.X + $_.BoundingRect.Width }
    $y2 = $line.Words | ForEach-Object { $_.BoundingRect.Y + $_.BoundingRect.Height }
    $minX = ($xs | Measure-Object -Minimum).Minimum
    $minY = ($ys | Measure-Object -Minimum).Minimum
    $lines += [pscustomobject]@{
        text = $line.Text
        x = [int]$minX; y = [int]$minY
        w = [int](($x2 | Measure-Object -Maximum).Maximum - $minX)
        h = [int](($y2 | Measure-Object -Maximum).Maximum - $minY)
    }
}
$stream.Dispose()
[pscustomobject]@{ lines = $lines; language = $Lang; width = $bitmap.PixelWidth; height = $bitmap.PixelHeight } |
    ConvertTo-Json -Depth 4 -Compress
