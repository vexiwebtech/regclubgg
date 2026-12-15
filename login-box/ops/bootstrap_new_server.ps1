<#
    bootstrap_new_server.ps1 - stand up the ClubGG LOGIN worker on a fresh Windows box.

    Automates the parts that can be scripted:
      1. create .venv from system Python and install requirements.txt
      2. generate the mitmproxy CA (if absent) and trust it in the machine ROOT store
      3. copy .env.example -> .env if .env is missing
      4. run the readiness check and print what is still missing

    It does NOT install ClubGG, fill in .env secrets, or configure the console
    session / autologon - those are the manual steps printed at the end and in
    ops\NEW_SERVER_SETUP.md. Run this in an ELEVATED PowerShell (CA trust needs admin).
#>
$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $repoRoot
Write-Host "== ClubGG LOGIN worker bootstrap ==" -ForegroundColor Cyan
Write-Host "repo: $repoRoot"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Write-Warning "Not elevated - CA trust (step 2) will fail. Re-run from an Administrator PowerShell." }

# 1. venv + deps -------------------------------------------------------------
$python = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $sys = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $sys) { throw "No system Python on PATH. Install Python 3.11 (x64) from python.org with 'Add to PATH', then re-run." }
    Write-Host "`n[1/4] Creating .venv from $sys" -ForegroundColor Green
    & $sys -m venv "$repoRoot\.venv"
} else {
    Write-Host "`n[1/4] .venv already exists" -ForegroundColor Green
}
& $python -m pip install --upgrade pip --quiet
& $python -m pip install -r "$repoRoot\requirements.txt" --no-input
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# 2. mitmproxy CA: generate if missing, then trust in ROOT -------------------
Write-Host "`n[2/4] mitmproxy CA" -ForegroundColor Green
$confDir = if ($env:MITM_CONF_DIR) { $env:MITM_CONF_DIR } else { Join-Path $env:USERPROFILE ".mitmproxy" }
$caCert  = Join-Path $confDir "mitmproxy-ca-cert.pem"
if (-not (Test-Path $caCert)) {
    Write-Host "  Generating CA (brief mitmdump launch)..."
    $mitm = Join-Path $repoRoot ".venv\Scripts\mitmdump.exe"
    $p = Start-Process -FilePath $mitm -ArgumentList @("--set","confdir=$confDir","-q") -PassThru -WindowStyle Hidden
    for ($i=0; $i -lt 20 -and -not (Test-Path $caCert); $i++) { Start-Sleep -Milliseconds 500 }
    try { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } catch {}
}
if (-not (Test-Path $caCert)) { throw "CA was not generated at $caCert" }
if ($isAdmin) {
    Write-Host "  Trusting CA in LocalMachine\Root ..."
    & certutil.exe -addstore -f ROOT "$caCert" | Out-Null
    Write-Host "  CA trusted."
} else {
    Write-Warning "  Skipped CA trust (not elevated). Run: certutil -addstore -f ROOT `"$caCert`""
}

# 3. .env --------------------------------------------------------------------
Write-Host "`n[3/4] .env" -ForegroundColor Green
if (-not (Test-Path "$repoRoot\.env")) {
    Copy-Item "$repoRoot\.env.example" "$repoRoot\.env"
    Write-Warning "  Created .env from .env.example - EDIT IT: API_BASE_URL, API_KEY, CLUBGG path, proxy flags."
} else { Write-Host "  .env present (not overwritten)." }

# 4. readiness ---------------------------------------------------------------
Write-Host "`n[4/4] Readiness check" -ForegroundColor Green
& $python "ops\check_session_setup.py" --allow-non-admin

Write-Host "`n== Remaining MANUAL steps (see ops\NEW_SERVER_SETUP.md) ==" -ForegroundColor Cyan
Write-Host "  - Install ClubGG to C:\Program Files\ClubGG (build must match the native decoder)."
Write-Host "  - Fill in .env secrets (API key, proxy)."
Write-Host "  - Configure the console session (autologon + tscon return task) so capture is not blind."
Write-Host "  - If the display resolution differs from where coordinates.json was recorded, re-capture coordinates."
Write-Host "  - Start unattended with: ops\start_session_worker_forever.cmd  (run elevated)."
