# Set up OpenTakeoff from source on the first run, then start it (Windows PowerShell).
#   powershell -ExecutionPolicy Bypass -File electrical\start.ps1           set up if needed, then start
#   powershell -ExecutionPolicy Bypass -File electrical\start.ps1 -Update   reinstall packages and rebuild, then start
# Needs Python 3.12, Node 20+ and Git.
param([switch]$Update)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root
$Ws = if ($env:SPLINE_WORKSPACE) { $env:SPLINE_WORKSPACE } else { Join-Path $HOME "OpenTakeoff" }
$Py = Join-Path $Root "backend\.venv\Scripts\python.exe"

function Need-Setup { -not (Test-Path $Py) -or $Update -or -not (Test-Path "frontend\node_modules") -or -not (Test-Path "mcp\node_modules") }

if (Need-Setup) {
    if (-not (Test-Path $Py)) {
        $base = $null
        foreach ($c in @(@("py", "-3.12"), @("python3.12"), @("python"))) {
            $exe = $c[0]; $rest = @($c | Select-Object -Skip 1)
            if (Get-Command $exe -ErrorAction SilentlyContinue) {
                & $exe @rest -c "import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)" 2>$null
                if ($LASTEXITCODE -eq 0) { $base = $c; break }
            }
        }
        if (-not $base) { throw "Python 3.12 is required (3.13+ is not supported yet). Install it, then run this again." }
        if (-not (Get-Command node -ErrorAction SilentlyContinue)) { throw "Node 20 or later is required. Install it, then run this again." }
        Write-Host "Creating backend\.venv with $($base -join ' ')"
        $exe = $base[0]; $rest = @($base | Select-Object -Skip 1)
        & $exe @rest -m venv backend\.venv
        if ($LASTEXITCODE -ne 0) { throw "Could not create backend\.venv" }
    }
    Write-Host "Installing Python packages"
    & $Py -m pip install -q -r backend\requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    Write-Host "Building the app"
    Push-Location frontend; npm ci --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { throw "npm ci failed in frontend" }
    npm run build; if ($LASTEXITCODE -ne 0) { throw "frontend build failed" }; Pop-Location
    Push-Location mcp; npm ci --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { throw "npm ci failed in mcp" }; Pop-Location
}

# Secrets made once on this computer and kept in the workspace folder, so a restart keeps you signed in.
New-Item -ItemType Directory -Force -Path $Ws | Out-Null
$Secrets = Join-Path $Ws ".local-secrets.env"
if (-not (Test-Path $Secrets)) {
    & $Py -c "import secrets; print('SPLINE_SESSION_SECRET=' + secrets.token_urlsafe(48)); print('OTP_SECRET_KEY=' + secrets.token_urlsafe(24))" | Set-Content -Path $Secrets -Encoding ascii
}
foreach ($line in Get-Content $Secrets) {
    $k, $v = $line -split "=", 2
    if ($k) { Set-Item -Path "env:$k" -Value $v }
}
$env:OTP_LOCAL = "1"
$env:SPLINE_WORKSPACE = $Ws

Write-Host ""
Write-Host "Connect Claude Code to this copy (once):"
Write-Host "  claude mcp add --scope user opentakeoff -- node `"$Root\mcp\index.js`""
Write-Host "Then in the app: Settings > Account & AI > Connect your own AI agent."
Write-Host "No account is needed. This window opens the app in your browser once it starts; keep this window open."
Write-Host ""

# local_server.py prints a one-use address that signs this browser in to the app on this computer (it only listens on
# 127.0.0.1). Open it for the person, so the app opens straight in.
$ErrorActionPreference = "Continue"
$env:PYTHONUNBUFFERED = "1"
$opened = $false
Set-Location backend
& $Py local_server.py 2>&1 | ForEach-Object {
    $line = "$_"
    Write-Host $line
    if (-not $opened -and $line -match 'http://127\.0\.0\.1:\d+/api/local/session\?code=\S+') {
        $opened = $true
        Start-Process $Matches[0]
    }
}
