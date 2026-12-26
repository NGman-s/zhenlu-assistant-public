# Run from a Windows console. Ctrl+C stops both services.
# .\tools\start_local_backend.ps1 [-Model 4B] [-ApiPort 8000] [-ModelPort 18081]
[CmdletBinding()]
param(
    [ValidateSet('9B', '4B')][string]$Model = '9B',
    [ValidateRange(1, 65535)][int]$ApiPort = 8000,
    [ValidateRange(1, 65535)][int]$ModelPort = 18081,
    [ValidatePattern('^(Vulkan[0-9]+|none)$')][string]$Device = 'Vulkan0',
    [string]$ModelDir,
    [string]$PythonPath,
    [string]$StopFile,
    [switch]$WithCapture
)

$ErrorActionPreference = 'Stop'
if ($ApiPort -eq $ModelPort) { throw 'ApiPort and ModelPort must be different.' }
$backend = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\backend')).Path
if (-not $PythonPath) { $PythonPath = Join-Path $backend '.venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "Missing $PythonPath. See backend/LOCAL_MODEL.md for setup."
}
$python = (Resolve-Path -LiteralPath $PythonPath).Path
$options = @('--model', $Model, '--api-port', $ApiPort, '--model-port', $ModelPort, '--device', $Device)
if ($ModelDir) { $options += @('--model-dir', (Resolve-Path -LiteralPath $ModelDir).Path) }
if ($StopFile) { $options += @('--stop-file', $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($StopFile)) }
if ($WithCapture) { $options += '--with-capture' }

Push-Location -LiteralPath $backend
try {
    & $python -B -u -X utf8 -m app.local_server @options
    if ($LASTEXITCODE -ne 0) { throw "Local backend exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
