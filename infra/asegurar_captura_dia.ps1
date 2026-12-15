# asegurar_captura_dia.ps1
#
# Registra (o actualiza) la tarea MotoShop_CaptureDia: captura de ventas cada
# 5 min de 07:00 a 17:45. La de la noche (MotoShop_CaptureNewSales) corre de
# 17:50 a 23:50, y el refresh completo sólo a las 02:00 o al encender la PC.
# Sin esta tarea, el respaldo de la nube se quedaba con la foto de la mañana:
# si la PC se apagaba antes de las 17:50, las facturas del día no aparecían
# en ningún lado (2026-12-15: Render sólo tenía FVP7758, de las 08:39).
#
# La llama infra\auto_pull_and_apply.ps1 en cada ciclo, así llega sin pasos a
# mano en la PC. Es idempotente: si la tarea ya tiene esta versión, no toca
# nada. Corre como el usuario actual, sin elevar (InteractiveToken +
# LeastPrivilege), y sin ventana (wscript + run_hidden.vbs), para no robarle
# el foco a la caja.
#
# Sólo actúa en la PC de MotoShop (MYSQL_DATABASE=motoshop2024 en
# motoshop-app\api\.env). En otra PC no registra nada: capture_new_sales
# publicaría esas ventas con el nombre de MotoShop.
#
# Nunca usa `exit`: el auto-pull la invoca en su mismo proceso.
#
# Uso manual:
#   powershell -ExecutionPolicy Bypass -File infra\asegurar_captura_dia.ps1
#   powershell -ExecutionPolicy Bypass -File infra\asegurar_captura_dia.ps1 -SoloMostrar

param(
    [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [string]$Usuario = $env:USERNAME,
    [switch]$SoloMostrar
)

$TaskName = "MotoShop_CaptureDia"
$Version = "captura-dia v1"

function Get-BaseMySqlDelNodo {
    param([string]$EnvFile)
    if (-not (Test-Path -LiteralPath $EnvFile)) { return $null }
    foreach ($linea in Get-Content -LiteralPath $EnvFile) {
        if ($linea -match '^\s*MYSQL_DATABASE\s*=\s*(.*)$') {
            $valor = $matches[1].Trim().Trim('"').Trim("'").Trim()
            return $valor.ToLowerInvariant()
        }
    }
    return $null
}

$envApi = Join-Path $RepoRoot "motoshop-app\api\.env"
$base = Get-BaseMySqlDelNodo -EnvFile $envApi
$esMotoShop = ($base -eq "motoshop2024") -or
    ([string]::IsNullOrEmpty($base) -and $Usuario -eq "MotoShop")
if (-not $esMotoShop) {
    "omitida: esta PC no es la de MotoShop (MYSQL_DATABASE=$base)"
    return
}

$vbs = Join-Path $RepoRoot "infra\run_hidden.vbs"
$script = Join-Path $RepoRoot "infra\capture_new_sales.ps1"
foreach ($ruta in @($vbs, $script)) {
    if (-not (Test-Path -LiteralPath $ruta)) {
        "error: falta $ruta"
        return
    }
}

$e = { param($t) [System.Security.SecurityElement]::Escape($t) }
$descripcion = "$Version - Captura de ventas cada 5 min de 07:00 a 17:45 para el respaldo de la nube. La registra infra\asegurar_captura_dia.ps1 desde el auto-pull."
$argumentos = "//B //Nologo `"$vbs`" `"$script`""
$cuenta = if ($env:USERDOMAIN) { "$($env:USERDOMAIN)\$Usuario" } else { $Usuario }

$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>$(& $e $descripcion)</Description>
    <URI>\$TaskName</URI>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>$(& $e $cuenta)</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>2026-12-01T07:00:00</StartBoundary>
      <Repetition>
        <Interval>PT5M</Interval>
        <Duration>PT10H45M</Duration>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Actions Context="Author">
    <Exec>
      <Command>wscript.exe</Command>
      <Arguments>$(& $e $argumentos)</Arguments>
      <WorkingDirectory>$(& $e $RepoRoot)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

if ($SoloMostrar) {
    $xml
    return
}

try {
    $existente = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existente -and $existente.Description -like "$Version*") {
        "sin cambios"
        return
    }
    Register-ScheduledTask -TaskName $TaskName -Xml $xml -Force -ErrorAction Stop | Out-Null
    "registrada: $TaskName ($Version), cada 5 min de 07:00 a 17:45"
} catch {
    "error: no se pudo registrar $TaskName - $($_.Exception.Message)"
}
