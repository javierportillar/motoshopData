# V1.5 · DuckDB Data Refresh (multi-tenant)
#
# Programar via Windows Scheduled Task a las 02:00 COL diario.
# Llama al endpoint POST /api/admin/data/refresh con token de admin.
# Loguea cada step a pipeline_runs.duckdb y lo sube a R2.
#
# Uso:
#   .\refresh_v15.ps1 -Tenant motoshop
#   .\refresh_v15.ps1 -Tenant masvital

param(
    [string]$ApiBaseUrl = "https://api.fragloesja.uk",
    [string]$LocalApiBaseUrl = "http://127.0.0.1:8000",
    [string]$ApiToken = $env:MOTO_API_TOKEN,
    [string]$Tenant = "motoshop",
    [switch]$RequireSalesReturns
)

# Fallback a REFRESH_TOKEN si no hay MOTO_API_TOKEN
if (-not $ApiToken) { $ApiToken = $env:REFRESH_TOKEN }

$ErrorActionPreference = "Stop"
$logFile = Join-Path $PSScriptRoot "logs\refresh_v15.log"
$rootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location -LiteralPath $rootDir
$pythonCandidates = @(
    (Join-Path $rootDir ".venv-infra\Scripts\python.exe"),
    (Join-Path $rootDir "motoshop-app\api\.venv\Scripts\python.exe")
)
$python = $null
$dbHelper = Join-Path $rootDir "scripts\pipeline_runs_db.py"
$uploadScript = Join-Path $rootDir "scripts\upload_duckdb_to_r2.py"
$stagingDuckdbPath = $null

# ── Helpers de logging a archivo ──────────────────────────────────────────────
function Write-Log {
    param($Message, $Level = "INFO")
    $ts = (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    $line = "[$ts] [$Level] $Message"
    Write-Host $line
    Add-Content -Path $logFile -Value $line
}

# ── Helpers de logging a DuckDB (pipeline_runs.duckdb) ───────────────────────
$global:RunId = $null

function Invoke-DB {
    param([string]$Arguments)
    $argList = @($dbHelper) + ($Arguments -split ' ')
    $result = & $python $argList 2>&1
    $exitCode = $LASTEXITCODE
    $lastLine = ($result | Select-Object -Last 1) -join "`n"
    if ($exitCode -ne 0) {
        Write-Log "pipeline_runs_db.py failed: $($lastLine -replace '\s+', ' ')" "WARN"
        return $null
    }
    return $lastLine.Trim()
}

function Start-PipelineRun {
    param($PipelineName, $TriggeredBy)
    $id = Invoke-DB "start-run --pipeline $PipelineName --triggered-by $TriggeredBy"
    if ($id -match '^\d+$') {
        $global:RunId = [int]$id
        Write-Log "Pipeline run #$global:RunId creado en pipeline_runs.duckdb"
        return $global:RunId
    }
    Write-Log "No se pudo crear pipeline run en DuckDB" "WARN"
    return $null
}

function Start-PipelineStep {
    param($StepOrder, $StepName)
    if (-not $global:RunId) { return $null }
    $id = Invoke-DB "start-step --run-id $global:RunId --step-order $StepOrder --step-name $StepName"
    if ($id -match '^\d+$') { return [int]$id }
    return $null
}

function Complete-PipelineStep {
    param($StepId, $DurationSeconds, $LogExcerpt, $Status = "success", $ErrorMessage = $null)
    if (-not $StepId) { return }
    # Pasamos log_excerpt y error_message por variables de entorno (pueden contener comillas/spacios)
    $env:PIPELINE_DB_LOG_EXCERPT = if ($LogExcerpt) { ($LogExcerpt -replace '[^\x20-\x7E\r\n\t]', ' ').Substring(0, [math]::Min($LogExcerpt.Length, 8000)) } else { '' }
    $env:PIPELINE_DB_ERROR_MSG = if ($ErrorMessage) { ($ErrorMessage -replace '[^\x20-\x7E\r\n\t]', ' ') } else { '' }
    Invoke-DB "complete-step --step-id $StepId --duration $DurationSeconds --status $Status"
    Remove-Item "env:PIPELINE_DB_LOG_EXCERPT" -ErrorAction SilentlyContinue
    Remove-Item "env:PIPELINE_DB_ERROR_MSG" -ErrorAction SilentlyContinue
}

function Complete-PipelineRun {
    param($DurationSeconds, $Status = "success", $ErrorMessage = $null)
    if (-not $global:RunId) { return }
    $env:PIPELINE_DB_ERROR_MSG = if ($ErrorMessage) { ($ErrorMessage -replace '[^\x20-\x7E\r\n\t]', ' ') } else { '' }
    Invoke-DB "complete-run --run-id $global:RunId --duration $DurationSeconds --status $Status"
    Remove-Item "env:PIPELINE_DB_ERROR_MSG" -ErrorAction SilentlyContinue
}

# ── Helper: ejecutar step con medicion + captura de output ───────────────────
function Invoke-Step {
    param(
        [scriptblock]$ScriptBlock,
        [string]$StepName,
        [int]$StepOrder
    )
    $stepId = Start-PipelineStep -StepOrder $StepOrder -StepName $StepName
    $stepStart = Get-Date
    $stepLog = Join-Path $logDir "step_${Tenant}_${StepName}.tmp"
    $savedEA = $ErrorActionPreference

    try {
        $ErrorActionPreference = "Continue"
        & $ScriptBlock *> $stepLog
        $exitCode = $LASTEXITCODE
        $ErrorActionPreference = $savedEA
        $dur = [math]::Max(0, [math]::Round(((Get-Date) - $stepStart).TotalSeconds, 1))
        $excerptLines = Get-Content $stepLog -Tail 50 -ErrorAction SilentlyContinue
        $excerpt = $excerptLines -join "`n"

        if ($exitCode -ne 0) {
            $failureLines = $excerptLines | Select-Object -Last 15
            $failureSummary = ($failureLines -join "`n") -replace '(?i)(password|token|secret|access[_-]?key|api[_-]?key)(\s*[:=]\s*)[^\s,;]+', '$1$2[REDACTED]'
            Write-Log "$StepName failed with exit code $exitCode. Last output lines:`n$failureSummary" "ERROR"
            Complete-PipelineStep -StepId $stepId -DurationSeconds $dur -LogExcerpt $excerpt -Status "failed" -ErrorMessage "Exit code $exitCode"
            throw "$StepName failed with exit code $exitCode"
        }

        Complete-PipelineStep -StepId $stepId -DurationSeconds $dur -LogExcerpt $excerpt -Status "success"
        Write-Log "$StepName completed (${dur}s)" "OK"
    } catch {
        $ErrorActionPreference = $savedEA
        if ($stepId) {
            $dur = [math]::Max(0, [math]::Round(((Get-Date) - $stepStart).TotalSeconds, 1))
            $excerptLines = if (Test-Path $stepLog) { Get-Content $stepLog -Tail 50 -ErrorAction SilentlyContinue } else { @() }
            $excerpt = $excerptLines -join "`n"
            Complete-PipelineStep -StepId $stepId -DurationSeconds $dur -LogExcerpt $excerpt -Status "failed" -ErrorMessage $_.Exception.Message
        }
        throw
    } finally {
        $ErrorActionPreference = $savedEA
        if (Test-Path $stepLog) { Remove-Item $stepLog -Force -ErrorAction SilentlyContinue }
    }
}

# ── Main ─────────────────────────────────────────────────────────────────────
$logDir = Split-Path $logFile -Parent
if (-not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$refreshLockPath = Join-Path $logDir "refresh_${Tenant}.lock"
$refreshLockStream = $null
try {
    $refreshLockStream = [System.IO.File]::Open(
        $refreshLockPath,
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::None
    )
} catch {
    Write-Log "Ya existe otra reconstrucción de datos en curso para '$Tenant'; no se inicia una segunda." "ERROR"
    exit 1
}

# Protege también frente a ejecuciones anteriores a este lock exclusivo.
$legacyStepLog = Join-Path $logDir "step_run_all.tmp"
if (Test-Path $legacyStepLog) {
    $legacyStepStream = $null
    try {
        $legacyStepStream = [System.IO.File]::Open(
            $legacyStepLog,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::ReadWrite,
            [System.IO.FileShare]::None
        )
    } catch {
        $refreshLockStream.Dispose()
        Write-Log "La tarea anterior aún mantiene step_run_all.tmp abierto; se evita una reconstrucción duplicada." "ERROR"
        exit 1
    } finally {
        if ($legacyStepStream) { $legacyStepStream.Dispose() }
    }
}

$python = $pythonCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $python) {
    Write-Log "No se encontró Python de infraestructura ni Python del API para ejecutar el ETL." "ERROR"
    exit 1
}
if ($python -like "*motoshop-app\api\.venv\Scripts\python.exe") {
    Write-Log "Python de infraestructura ausente; usando el entorno virtual del API como fallback." "WARN"
}

# Cargar vars del .env del repo y de la API (donde se documentan R2 y el token).
foreach ($envFile in @(
    (Join-Path $rootDir ".env"),
    (Join-Path $rootDir "motoshop-app\api\.env")
)) {
    if (Test-Path $envFile) {
        Get-Content $envFile | ForEach-Object {
            if ($_ -match "^\s*([^#=]+)=(.*)$") {
                $key = $matches[1].Trim()
                $val = $matches[2].Trim('"', "'")
                Set-Item -Path "env:$key" -Value $val -ErrorAction SilentlyContinue
            }
        }
        Write-Log "Variables de entorno cargadas desde $envFile"
    }
}
$originalDuckdbPath = $env:DUCKDB_PATH

if (-not $ApiToken) { $ApiToken = $env:MOTO_API_TOKEN }

if (-not $ApiToken) {
    Write-Log "Token no configurado. Seteá MOTO_API_TOKEN (JWT) o REFRESH_TOKEN en .env, o pasá -ApiToken <token>" "ERROR"
    exit 1
}

$env:PYTHONPATH = $rootDir
$globalStart = Get-Date

# Construir en un archivo temporal: el API puede seguir leyendo el snapshot
# actual; solo se publica el nuevo después de completar y subir el pipeline.
$stagingDuckdbPath = Join-Path $rootDir "out\${Tenant}_gold_refresh_$((Get-Date).ToString('yyyyMMdd_HHmmss')).duckdb"
New-Item -ItemType Directory -Path (Split-Path -Parent $stagingDuckdbPath) -Force | Out-Null
$activeDuckdbPath = if ($originalDuckdbPath) {
    if ([System.IO.Path]::IsPathRooted($originalDuckdbPath)) { $originalDuckdbPath }
    else { Join-Path $rootDir $originalDuckdbPath }
} else {
    Join-Path $rootDir "out\${Tenant}_gold.duckdb"
}
if (Test-Path $activeDuckdbPath) {
    Copy-Item -LiteralPath $activeDuckdbPath -Destination $stagingDuckdbPath -Force
    Write-Log "Snapshot actual copiado a staging antes del refresh" "INFO"
}
$env:DUCKDB_PATH = $stagingDuckdbPath

# ── Helpers de post-publish (no loguean al DB para evitar estado stale) ───────
function Invoke-ApiEndpoint {
    param([string]$Method, [string]$Url, [bool]$ExpectJson = $true)
    $headers = @{
        "Authorization" = "Bearer $ApiToken"
        "Content-Type"  = "application/json"
        "X-Tenant"      = $Tenant
    }
    try {
        if ($Method -eq "GET") {
            $response = Invoke-RestMethod -Uri $Url -Method Get -Headers $headers
        } else {
            $response = Invoke-RestMethod -Uri $Url -Method Post -Headers $headers
        }
        Write-Host "$Method $Url -> 200"
        if ($ExpectJson) { Write-Host "  $($response | ConvertTo-Json -Compress)" }
        return $response
    } catch {
        Write-Log "$Method $Url falló: $($_.Exception.Message)" "WARN"
        return $null
    }
}

try {
    # Inicializar run dentro del try para que errores del helper queden registrados.
    $PipelineName = "refresh_$Tenant"  # ej: refresh_motoshop, refresh_masvital
    Start-PipelineRun -PipelineName $PipelineName -TriggeredBy "scheduled"
    Write-Log "Pipeline run iniciado para tenant '$Tenant' como '$PipelineName'"

    $stepOrder = 0

    # ── Step 1: Pipeline (run_all.py) ─────────────────────────────────────
    $stepOrder++
    Invoke-Step -StepOrder $stepOrder -StepName "run_all" -ScriptBlock {
        $env:TENANT = $Tenant
        & $python (Join-Path $rootDir "pipeline\run_all.py")
    }
    if (-not (Test-Path $stagingDuckdbPath) -or (Get-Item $stagingDuckdbPath).Length -le 0) {
        throw "Pipeline terminó sin producir un snapshot DuckDB válido."
    }
    if ($RequireSalesReturns) {
        $validator = Join-Path $rootDir "scripts\validate_sales_returns.py"
        $validationOutput = & $python $validator --db-path $stagingDuckdbPath 2>&1
        $validationExitCode = $LASTEXITCODE
        foreach ($line in $validationOutput) { Write-Log "$line" "INFO" }
        if ($validationExitCode -ne 0) {
            throw "El snapshot no contiene las devoluciones S16 requeridas; no se publica."
        }
    }

    # ── Cerrar run (local) ANTES de publicar a R2 ─────────────────────────
    $totalDur = [math]::Round(((Get-Date) - $globalStart).TotalSeconds, 1)
    Complete-PipelineRun -DurationSeconds $totalDur -Status "success"
    Write-Log "Pipeline completado para $Tenant (${totalDur}s)" "OK"

    # ── Publicar DuckDB a R2 (datos frescos + pipeline finalizado) ──
    Write-Log "Subiendo ${Tenant}_gold.duckdb + pipeline_runs.duckdb a R2..." "INFO"
    $env:TENANT = $Tenant
    $uploadErrorActionPreference = $ErrorActionPreference
    try {
        # Windows PowerShell can promote native stderr to a terminating
        # ErrorRecord when ErrorActionPreference=Stop, before output capture.
        # Continue temporarily so the entire Python traceback is retained.
        $ErrorActionPreference = "Continue"
        $result = & $python $uploadScript 2>&1
        $uploadExitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $uploadErrorActionPreference
    }
    if ($uploadExitCode -ne 0) {
        # Preserve the Python/botocore traceback. Logging only $result[-1] hid
        # the S3 error on the Windows refresh host, leaving production failures
        # impossible to diagnose from /api/admin/etl/refresh/status.
        $uploadDetails = ($result | ForEach-Object { $_.ToString() }) -join "`n"
        $uploadDetails = $uploadDetails -replace '(?i)(password|token|secret|access[_-]?key|api[_-]?key)(\s*[:=]\s*)[^\s,;]+', '$1$2[REDACTED]'
        $uploadDetails = $uploadDetails -replace '(?i)(https?://)[^/@\s]+:[^/@\s]+@', '$1[REDACTED]@'
        if ($uploadDetails.Length -gt 12000) {
            $uploadDetails = $uploadDetails.Substring($uploadDetails.Length - 12000)
        }
        throw "Upload a R2 falló (exit=$uploadExitCode):`n$uploadDetails"
    }
    Write-Log "Upload a R2 completado para $Tenant" "OK"

    # ── Refrescar API local y nube desde R2 ───────────────────────────────
    Invoke-ApiEndpoint -Method POST -Url "$LocalApiBaseUrl/api/admin/data/refresh"
    Invoke-ApiEndpoint -Method POST -Url "$ApiBaseUrl/api/admin/data/refresh"
    Invoke-ApiEndpoint -Method POST -Url "$ApiBaseUrl/api/admin/pipeline/refresh"

    Write-Log "Pipeline refresh de $Tenant completado exitosamente" "OK"
    if (Test-Path $stagingDuckdbPath) {
        Remove-Item -LiteralPath $stagingDuckdbPath -Force -ErrorAction SilentlyContinue
    }

} catch {
    $err = $_.Exception.Message
    Write-Log "Refresh failed para ${Tenant}: $err" "ERROR"
    $totalDur = [math]::Round(((Get-Date) - $globalStart).TotalSeconds, 1)
    Complete-PipelineRun -DurationSeconds $totalDur -Status "failed" -ErrorMessage $err

    # Publicar solo el estado fallido; nunca subir un Gold parcial.
    $env:TENANT = $Tenant
    $env:UPLOAD_PIPELINE_ONLY = "1"
    & $python $uploadScript 2>$null
    Remove-Item "env:UPLOAD_PIPELINE_ONLY" -ErrorAction SilentlyContinue
    Invoke-ApiEndpoint -Method POST -Url "$ApiBaseUrl/api/admin/pipeline/refresh"

    if ($stagingDuckdbPath -and (Test-Path $stagingDuckdbPath)) {
        Remove-Item -LiteralPath $stagingDuckdbPath -Force -ErrorAction SilentlyContinue
    }

    exit 1
} finally {
    if ($originalDuckdbPath) {
        Set-Item -Path "env:DUCKDB_PATH" -Value $originalDuckdbPath
    } else {
        Remove-Item "env:DUCKDB_PATH" -ErrorAction SilentlyContinue
    }
    if ($refreshLockStream) { $refreshLockStream.Dispose() }
}
