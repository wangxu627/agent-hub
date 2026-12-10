$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
Push-Location $RootDir
try {
    if (-not $env:AGENTHUB_HOST) { $env:AGENTHUB_HOST = "0.0.0.0" }
    if (-not $env:AGENTHUB_PORT) { $env:AGENTHUB_PORT = "8765" }

    $venvPy = Join-Path $RootDir ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) {
        & $venvPy -c "import aiohttp, yaml" 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Error "[AgentHub] Required packages aiohttp and pyyaml are missing in .venv. Run: uv sync"
            exit 1
        }
        & $venvPy (Join-Path $RootDir "scripts\_win_runner.py")
        exit $LASTEXITCODE
    }

    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv run python (Join-Path $RootDir "scripts\_win_runner.py")
        exit $LASTEXITCODE
    }

    $pyCmd = Get-Command python, py, python3 -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $pyCmd) {
        Write-Error "[AgentHub] Python 3 not found. Run 'uv sync' first."
        exit 1
    }

    & $pyCmd.Source (Join-Path $RootDir "scripts\_win_runner.py")
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
