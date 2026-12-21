<#
  asegurar_vigia.ps1 -- registra (o actualiza) la tarea que corre vigia_nodo.ps1.

  La llama el arranque de la API en los dos PC (start_api_masvital.ps1 y
  api_launcher.py): llega con el despliegue normal, sin pasos a mano.
  Es idempotente: si la tarea ya tiene esta version, no toca nada.

  La clave es el disparador: por HORA (cada 5 min, sin fin), no "al iniciar
  sesion". Si todo se cierra, Windows la vuelve a llamar igual.

  Uso manual:
    powershell -ExecutionPolicy Bypass -File infra\asegurar_vigia.ps1 -Nodo masvital
    ... -SoloMostrar   imprime el XML y no registra nada
#>
param(
  [ValidateSet("masvital", "motoshop")] [string]$Nodo = "masvital",
  [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
  [string]$Usuario = $env:USERNAME,
  [switch]$SoloMostrar
)

$Version = "vigia v1"
$Tarea = @{ masvital = "MasVitalVigia"; motoshop = "MotoShopVigia" }[$Nodo]
$vbs = Join-Path $RepoRoot "infra\run_hidden.vbs"
$script = Join-Path $RepoRoot "infra\vigia_nodo.ps1"
foreach ($ruta in @($vbs, $script)) {
  if (-not (Test-Path -LiteralPath $ruta)) { "error: falta $ruta"; return }
}

# Reiniciar el tunel (servicio o tarea de SYSTEM) pide permisos elevados. Si la
# API corre elevada, el vigia tambien; si no, vigila igual al guardian.
$elevado = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$nivel = if ($elevado) { "HighestAvailable" } else { "LeastPrivilege" }
$cuenta = if ($env:USERDOMAIN) { "$($env:USERDOMAIN)\$Usuario" } else { $Usuario }
$e = { param($t) [System.Security.SecurityElement]::Escape($t) }
$argumentos = "//B //Nologo `"$vbs`" `"$script`" -Nodo $Nodo"

$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>$Version - Cada 5 min revisa que el guardian y el tunel sigan vivos y los levanta. La registra infra\asegurar_vigia.ps1.</Description>
    <URI>\$Tarea</URI>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>$(& $e $cuenta)</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>$nivel</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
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
    <ExecutionTimeLimit>PT4M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Triggers>
    <TimeTrigger>
      <StartBoundary>2026-12-01T00:02:00</StartBoundary>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <Enabled>true</Enabled>
    </TimeTrigger>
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

if ($SoloMostrar) { $xml; return }

try {
  $existente = Get-ScheduledTask -TaskName $Tarea -ErrorAction SilentlyContinue
  if ($existente -and $existente.Description -like "$Version -*" -and "$($existente.Actions[0].Arguments)" -eq $argumentos) {
    $subir = $elevado -and "$($existente.Principal.RunLevel)" -ne "Highest"
    if (-not $subir) { "sin cambios"; return }
  }
  Register-ScheduledTask -TaskName $Tarea -Xml $xml -Force -ErrorAction Stop | Out-Null
  "registrada: $Tarea ($Version), cada 5 min, nivel $nivel"
} catch {
  "error: no se pudo registrar $Tarea - $($_.Exception.Message)"
}
