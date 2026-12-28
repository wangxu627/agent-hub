$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
Push-Location $RootDir
try {
    if (-not $env:SIDE_SERVICE_HOST) { $env:SIDE_SERVICE_HOST = "0.0.0.0" }
    if (-not $env:SIDE_SERVICE_PORT) { $env:SIDE_SERVICE_PORT = "8766" }
    if (-not $env:AGENTHUB_PORT) { $env:AGENTHUB_PORT = "8765" }

    $venvPy = Join-Path $RootDir ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) {
        & $venvPy (Join-Path $RootDir "scripts\side_service.py")
        exit $LASTEXITCODE
    }

    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv run python (Join-Path $RootDir "scripts\side_service.py")
        exit $LASTEXITCODE
    }

    $pyCmd = Get-Command python, py, python3 -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $pyCmd) {
        Write-Error "[SideService] Python 3 not found. Run 'uv sync' first."
        exit 1
    }

    & $pyCmd.Source (Join-Path $RootDir "scripts\side_service.py")
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
