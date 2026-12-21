<#
  vigia_nodo.ps1 -- vigila al guardian y al tunel de la PC del negocio.

  Por que existe (2026-12-21, MasVital): un reinicio de Windows cancelado cerro
  la API y el guardian a la vez. Las dos tareas arrancan solo al iniciar sesion,
  asi que nada las volvio a levantar: una hora sin API y versiones sin bajar.
  Antes (2026-11-05) el guardian se quedo congelado 5 horas con la tarea en
  "Running", caso que una repeticion de la tarea tampoco resuelve.

  Que hace, UNA vuelta corta y termina (la tarea lo llama cada 5 minutos):
    1. Guardian apagado -> lo arranca. Encendido pero sin escribir en su log
       hace mas de SilencioMin -> lo termina y lo arranca de nuevo.
       De la API y de bajar versiones se encarga el guardian.
    2. API local bien, internet bien, pero la direccion publica no responde en
       dos vueltas seguidas -> reinicia el tunel (como mucho cada 15 min).
    3. Deja el resultado en infra\logs\vigia_estado.json, que /health publica.

  No toca MySQL, ventas, git, ni la tarea de la API.
  La instala infra\asegurar_vigia.ps1 en cada arranque de la API.
  Solo ASCII: Windows PowerShell 5.1 lee sin BOM como ANSI.
#>
param(
  [ValidateSet("masvital", "motoshop")] [string]$Nodo = "masvital",
  [string]$Health = "http://127.0.0.1:8000/health",
  [string]$LogGuardian = (Join-Path $env:TEMP "guardian-banco.log"),
  [string]$ArchivoEstado = (Join-Path $PSScriptRoot "logs\vigia_estado.json"),
  [string]$LogVigia = (Join-Path $PSScriptRoot "logs\vigia.log"),
  [int]$SilencioMin = 20,
  [int]$EsperaSeg = 10,
  [switch]$SoloFunciones
)

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$Nodos = @{
  masvital = @{ guardian = "MasVitalBusGuardian"; publica = "https://masvital-local.fragloesja.uk/health"; tunel = "" }
  motoshop = @{ guardian = "MotoShopBusGuardian"; publica = "https://motoshop-local.fragloesja.uk/health"; tunel = "MotoShopTunnelSvc" }
}

function Log([string]$m) {
  try {
    if ((Test-Path $LogVigia) -and (Get-Item $LogVigia).Length -gt 1MB) {
      Move-Item -Path $LogVigia -Destination "$LogVigia.1" -Force
    }
    Add-Content -Path $LogVigia -Value ("[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m) -Encoding utf8
  } catch { }
}

function Codigo-Http([string]$Url) {
  # 0 = no hubo respuesta HTTP.
  try {
    return [int](Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 12).StatusCode
  } catch {
    try { return [int]$_.Exception.Response.StatusCode } catch { return 0 }
  }
}

function Minutos-Sin-Log {
  if (-not (Test-Path -LiteralPath $LogGuardian)) { return 9999 }
  return [int]((Get-Date) - (Get-Item -LiteralPath $LogGuardian).LastWriteTime).TotalMinutes
}

function Arrancar-Tarea([string]$Tarea) {
  # Con IgnoreNew, arrancar antes de que termine de cerrarse se descarta en
  # silencio: se espera y se comprueba que de verdad quedo corriendo.
  $limite = (Get-Date).AddSeconds($EsperaSeg)
  while ((Get-Date) -lt $limite -and (Get-ScheduledTask -TaskName $Tarea -ErrorAction SilentlyContinue).State -eq "Running") { Start-Sleep -Seconds 1 }
  # Sin permisos para terminarla sigue viva: decir "reiniciada" seria falso.
  if ((Get-ScheduledTask -TaskName $Tarea -ErrorAction SilentlyContinue).State -eq "Running") { Log "$Tarea no se dejo terminar"; return $false }
  try { Start-ScheduledTask -TaskName $Tarea -ErrorAction Stop } catch { Log "no pude arrancar ${Tarea}: $($_.Exception.Message)"; return $false }
  $limite = (Get-Date).AddSeconds($EsperaSeg)
  do {
    if ((Get-ScheduledTask -TaskName $Tarea -ErrorAction SilentlyContinue).State -eq "Running") { return $true }
    Start-Sleep -Seconds 1
  } while ((Get-Date) -lt $limite)
  return $false
}

function Terminar-Guardian([string]$Tarea) {
  try { Stop-ScheduledTask -TaskName $Tarea -ErrorAction Stop } catch { Log "no pude terminar ${Tarea}: $($_.Exception.Message)" }
  # Terminar la tarea no siempre mata al nieto (powershell lanzado por wscript).
  # Si queda vivo habria dos guardianes.
  Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match 'guardian-bus[\w-]*\.ps1' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

function Revisar-Guardian([string]$Tarea) {
  $t = Get-ScheduledTask -TaskName $Tarea -ErrorAction SilentlyContinue
  if (-not $t) { Log "no existe la tarea $Tarea"; return "sin_tarea" }
  if ("$($t.State)" -eq "Disabled") { return "desactivado" }
  $silencio = Minutos-Sin-Log
  if ("$($t.State)" -ne "Running") {
    # Log reciente sin tarea: alguien lo corre a mano o acaba de cerrarse.
    if ($silencio -lt 7) { return "ok" }
    Log "guardian apagado (estado=$($t.State), ${silencio} min sin log): lo arranco"
    if (Arrancar-Tarea $Tarea) { Log "guardian arriba"; return "arrancado" }
    Log "el guardian no arranco"; return "no_arranca"
  }
  if ($silencio -ge $SilencioMin) {
    Log "guardian congelado (${silencio} min sin log): lo reinicio"
    Terminar-Guardian $Tarea
    if (Arrancar-Tarea $Tarea) { Log "guardian arriba"; return "descongelado" }
    Log "el guardian no arranco"; return "no_arranca"
  }
  return "ok"
}

function Sincronizacion {
  # Ultima palabra del guardian sobre si puede bajar versiones nuevas.
  if (-not (Test-Path -LiteralPath $LogGuardian)) { return "sin_datos" }
  $lineas = @(Get-Content -LiteralPath $LogGuardian -Tail 60 -Encoding UTF8 -ErrorAction SilentlyContinue)
  for ($i = $lineas.Count - 1; $i -ge 0; $i--) {
    switch -Regex ($lineas[$i]) {
      'la API no volvio'                  { return "api_no_volvio" }
      'validacion Python fallo'           { return "version_con_error" }
      'sin fast-forward'                  { return "bloqueada" }
      'deploy: API arriba|sync: .* al dia|TRACE_B pull code=0' { return "ok" }
    }
  }
  return "sin_datos"
}

function Reiniciar-Tunel([string]$Tarea) {
  $nombres = @()
  if ($Tarea) { $nombres += $Tarea }
  else {
    $nombres += @(Get-ScheduledTask -ErrorAction SilentlyContinue |
      Where-Object { "$($_.State)" -ne "Disabled" -and (($_.Actions | ForEach-Object { "$($_.Execute) $($_.Arguments)" }) -join " ") -match 'cloudflared' } |
      ForEach-Object { $_.TaskName })
  }
  foreach ($n in $nombres) {
    if (-not (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue)) { continue }
    Log "tunel: reinicio la tarea $n"
    try { Stop-ScheduledTask -TaskName $n -ErrorAction Stop } catch { Log "tunel: no pude terminar ${n}: $($_.Exception.Message)" }
    if (Arrancar-Tarea $n) { return "reiniciado" }
  }
  $servicio = Get-Service -Name "cloudflared*" -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($servicio) {
    Log "tunel: reinicio el servicio $($servicio.Name)"
    try { Restart-Service -Name $servicio.Name -Force -ErrorAction Stop; return "reiniciado" }
    catch { Log "tunel: no pude reiniciar el servicio: $($_.Exception.Message)" }
  }
  return "no_reinicia"
}

function Leer-Anterior {
  try { return (Get-Content -LiteralPath $ArchivoEstado -Raw -ErrorAction Stop | ConvertFrom-Json) } catch { return $null }
}

function Revisar-Tunel($Conf, $Anterior) {
  $fallos = 0; $ultimo = $null
  if ($Anterior) { $fallos = [int]$Anterior.tunel_fallos; $ultimo = $Anterior.tunel_reinicio }
  if ((Codigo-Http $Health) -ne 200) { return @{ tunel = "sin_api"; fallos = 0; reinicio = $ultimo } }
  $codigo = Codigo-Http $Conf.publica
  # 4xx viene de un tunel vivo; solo cuentan 5xx o ninguna respuesta.
  if ($codigo -gt 0 -and $codigo -lt 500) { return @{ tunel = "ok"; fallos = 0; reinicio = $ultimo } }
  if ((Codigo-Http "https://www.cloudflare.com/cdn-cgi/trace") -ne 200) {
    return @{ tunel = "sin_internet"; fallos = 0; reinicio = $ultimo }
  }
  $fallos++
  Log "tunel sin respuesta (codigo $codigo, vuelta $fallos)"
  if ($fallos -lt 2) { return @{ tunel = "fallando"; fallos = $fallos; reinicio = $ultimo } }
  $hace = 9999
  if ($ultimo) { try { $hace = ((Get-Date).ToUniversalTime() - ([datetime]$ultimo).ToUniversalTime()).TotalMinutes } catch { } }
  if ($hace -lt 15) { return @{ tunel = "fallando"; fallos = $fallos; reinicio = $ultimo } }
  $r = Reiniciar-Tunel $Conf.tunel
  return @{ tunel = $r; fallos = $fallos; reinicio = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ") }
}

function Vuelta {
  $conf = $Nodos[$Nodo]
  $dir = Split-Path -Parent $ArchivoEstado
  if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
  $anterior = Leer-Anterior
  $guardian = Revisar-Guardian $conf.guardian
  $tunel = Revisar-Tunel $conf $anterior
  $estado = [ordered]@{
    fecha          = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    guardian       = $guardian
    guardian_min   = Minutos-Sin-Log
    versiones      = Sincronizacion
    tunel          = $tunel.tunel
    tunel_fallos   = $tunel.fallos
    tunel_reinicio = $tunel.reinicio
  }
  [IO.File]::WriteAllText($ArchivoEstado, ($estado | ConvertTo-Json))
  return $estado
}

if (-not $SoloFunciones) { Vuelta | Out-Null }
