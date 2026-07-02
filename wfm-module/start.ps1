# ============================================================
# WFM - Script de demarrage propre (backend + frontend)
# Usage: .\start.ps1
# ============================================================

$BackendDir  = "$PSScriptRoot\backend"
$FrontendDir = "$PSScriptRoot\frontend"
$BackendPort = 8002
$FrontendPort = 5173

# --- 1. Stopper tous les anciens processus uvicorn ---
Write-Host "[1/4] Nettoyage des anciens processus uvicorn..." -ForegroundColor Yellow
$oldProcs = Get-CimInstance Win32_Process |
    Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'uvicorn\s+app\.main:app' }
if ($oldProcs) {
    foreach ($p in $oldProcs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Write-Host "  -> $($oldProcs.Count) processus uvicorn termines." -ForegroundColor Green
} else {
    Write-Host "  -> Aucun processus uvicorn actif." -ForegroundColor Gray
}

# Laisser le port se liberer
Start-Sleep -Seconds 2

# Verifier que le port est libre
$occupied = Get-NetTCPConnection -LocalPort $BackendPort -State Listen -ErrorAction SilentlyContinue
if ($occupied) {
    Write-Host "[!] Port $BackendPort encore occupe par PID $($occupied.OwningProcess). Tentative de liberation..." -ForegroundColor Red
    # Utiliser wmic qui est moins restreint
    cmd /c "wmic process where processid=$($occupied.OwningProcess) delete 2>&1" 2>&1 | Out-Null
    if ($LASTEXITCODE -eq 0) {
        Start-Sleep -Seconds 2
        Write-Host "  -> Processus termine." -ForegroundColor Green
    } else {
        Write-Host "  -> Impossible de tuer le processus (verifier les permissions)." -ForegroundColor Yellow
    }
}

# --- 2. Vider le pycache ---
Write-Host "[2/4] Suppression du pycache backend..." -ForegroundColor Yellow
$pycache = "$BackendDir\app\__pycache__"
if (Test-Path $pycache) {
    Remove-Item $pycache -Recurse -Force
    Write-Host "  -> pycache supprime." -ForegroundColor Green
}

# --- 3. Demarrer le backend ---
Write-Host "[3/4] Demarrage du backend (port $BackendPort)..." -ForegroundColor Yellow
$backendJob = Start-Process python -ArgumentList "-m", "uvicorn", "app.main:app", "--app-dir", ".", "--port", $BackendPort -WorkingDirectory $BackendDir -PassThru -WindowStyle Normal
Write-Host "  -> Backend demarre (PID $($backendJob.Id))." -ForegroundColor Green

# Attendre que l'API reponde
$maxWait = 30
$waited = 0
$backendUp = $false
Write-Host "  -> Attente que l'API reponde..." -ForegroundColor Gray
while ($waited -lt $maxWait) {
    Start-Sleep -Seconds 2
    $waited += 2
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$BackendPort/health" -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
        if ([int]$resp.StatusCode -eq 200) {
            $backendUp = $true
            Write-Host "  -> API disponible apres ${waited}s." -ForegroundColor Green
            break
        }
    } catch { }
}
if (-not $backendUp) {
    Write-Host "  [!] API non disponible apres ${maxWait}s. Verifiez les logs Python." -ForegroundColor Red
}

# --- 4. Redemarrer le frontend ---
Write-Host "[4/4] Demarrage du frontend (port $FrontendPort)..." -ForegroundColor Yellow
$frontendOccupied = Get-NetTCPConnection -LocalPort $FrontendPort -State Listen -ErrorAction SilentlyContinue
if ($frontendOccupied) {
    Write-Host "  -> Frontend detecte sur le port $FrontendPort (PID $($frontendOccupied.OwningProcess)). Redemarrage..." -ForegroundColor Gray
    Stop-Process -Id $frontendOccupied.OwningProcess -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
}

$frontendJob = Start-Process npm.cmd -ArgumentList "run", "dev" -WorkingDirectory $FrontendDir -PassThru -WindowStyle Normal
Write-Host "  -> Frontend demarre (PID $($frontendJob.Id))." -ForegroundColor Green

$maxFrontendWait = 20
$frontendWaited = 0
$frontendUp = $false
Write-Host "  -> Attente que le frontend reponde..." -ForegroundColor Gray
while ($frontendWaited -lt $maxFrontendWait) {
    Start-Sleep -Seconds 2
    $frontendWaited += 2
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$FrontendPort/" -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
        if ([int]$resp.StatusCode -eq 200) {
            $frontendUp = $true
            Write-Host "  -> Frontend disponible apres ${frontendWaited}s." -ForegroundColor Green
            break
        }
    } catch { }
}

if (-not $frontendUp) {
    Write-Host "  [!] Frontend non disponible apres ${maxFrontendWait}s. Verifiez la fenetre Vite." -ForegroundColor Red
}

Write-Host ""
Write-Host "====================================================" -ForegroundColor Cyan
Write-Host " Backend  : http://127.0.0.1:$BackendPort"            -ForegroundColor Cyan
Write-Host " API docs : http://127.0.0.1:$BackendPort/docs"       -ForegroundColor Cyan
Write-Host " Frontend : http://127.0.0.1:$FrontendPort"           -ForegroundColor Cyan
Write-Host "====================================================" -ForegroundColor Cyan
