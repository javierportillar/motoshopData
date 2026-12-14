#requires -Version 5.1
<#
.SYNOPSIS
  Fase 0 del entorno dev: inventario de SOLO LECTURA de una PC del negocio.

.DESCRIPTION
  No cambia nada en la PC: no crea usuarios, tareas, servicios ni permisos, y en
  MySQL solo hace SELECT/SHOW. No muestra contrasenas, tokens ni consultas:
  - las lineas de comandos y argumentos se enmascaran;
  - de los archivos de configuracion solo se informa el nombre del usuario de
    base de datos y si hay una clave guardada (si/no);
  - de MySQL solo se informa si una cuenta tiene clave (nunca el hash).

  Correr como Administrador (clic derecho en PowerShell > Ejecutar como administrador):
    powershell -ExecutionPolicy Bypass -File .\inventario_fase0.ps1

  Opciones:
    -PedirClaveMySQL     Pide la clave de root de MySQL para contar cuentas y ver
                         conexiones. La escribe usted; no se guarda en disco y se
                         borra de la memoria del proceso al terminar.
    -MonitorMinutos 240  Despues del inventario, mide RAM y CPU cada minuto durante
                         ese tiempo y deja un CSV. La ventana debe quedar abierta.
    -Salida <carpeta>    Donde dejar el reporte (por defecto, el Escritorio).

  Resultado: F0_<PC>_<fecha>.txt (y F0_<PC>_<fecha>_monitor.csv si hubo monitoreo).
#>
param(
  [string]$Salida = [Environment]::GetFolderPath('Desktop'),
  [int]$MonitorMinutos = 0,
  [switch]$PedirClaveMySQL
)

$ErrorActionPreference = 'Continue'
$inicio = Get-Date
$pc = $env:COMPUTERNAME
$sello = $inicio.ToString('yyyyMMdd_HHmm')
$reporte = Join-Path $Salida ("F0_{0}_{1}.txt" -f $pc, $sello)
$script:L = New-Object System.Collections.Generic.List[string]
$script:Alertas = New-Object System.Collections.Generic.List[string]

function Test-Ruta($ruta) {
  if (-not $ruta) { return $false }
  try { return [bool](Test-Path -LiteralPath $ruta -ErrorAction Stop) } catch { return $false }
}

function Write-Linea([string]$t = '') { $script:L.Add($t); Write-Host $t }
function Write-Titulo([string]$t) { Write-Linea ''; Write-Linea ('=' * 72); Write-Linea $t; Write-Linea ('=' * 72) }
function Add-Alerta([string]$codigo, [string]$t) { $script:Alertas.Add(('[{0}] {1}' -f $codigo, $t)) }

function Hide-Secreto([string]$t) {
  if ([string]::IsNullOrEmpty($t)) { return $t }
  $s = $t
  # usuario:clave@ o token@ en URLs
  $s = [regex]::Replace($s, '(?i)(\w+://)[^/\s@]+@', '$1***@')
  # --token xxx, --password=xxx, /key:xxx
  $s = [regex]::Replace($s, '(?i)((?:--?|/)(?:token|password|passwd|pwd|pass|secret|key|apikey|api-key|credentials?|cred-file)(?:[=:\s]+))("[^"]*"|\S+)', '$1***')
  # password=xxx; pwd: xxx
  $s = [regex]::Replace($s, '(?i)\b((?:password|passwd|pwd|secret|token|apikey|api_key|access_key|secret_key|clave|contrasena)\s*[=:]\s*)("[^"]*"|[^;\s]+)', '$1***')
  # mysql -pCLAVE
  $s = [regex]::Replace($s, '(?<=\s)-p(?=[^\s-])\S+', '-p***')
  # cualquier cadena larga sin separadores (tokens, claves)
  $s = [regex]::Replace($s, '[A-Za-z0-9+/=_\-]{32,}', '<oculto>')
  return $s
}

function Get-Muestra {
  $m = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory
  $p = Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'"
  $dk = Get-CimInstance Win32_PerfFormattedData_PerfDisk_PhysicalDisk -Filter "Name='_Total'" -ErrorAction SilentlyContinue
  $cola = $null
  if ($dk) { $cola = [int]$dk.CurrentDiskQueueLength }
  [pscustomobject]@{
    Hora        = (Get-Date).ToString('HH:mm:ss')
    RamLibreMB  = [int]$m.AvailableMBytes
    CpuPct      = [int]$p.PercentProcessorTime
    Paginas     = [int]$m.PagesPerSec
    CommitPct   = [int]$m.PercentCommittedBytesInUse
    ColaDisco   = $cola
  }
}

# Permisos de grupos amplios (por SID, para no depender del idioma de Windows)
$script:SidAmplios = @{
  'S-1-1-0'      = 'Todos'
  'S-1-5-32-545' = 'Usuarios'
  'S-1-5-11'     = 'Usuarios autenticados'
  'S-1-5-4'      = 'INTERACTIVE'
}
# WriteData 2, AppendData 4, Delete 65536, ChangePermissions 262144,
# TakeOwnership 524288, GENERIC_ALL 0x10000000, GENERIC_WRITE 0x40000000
$script:MascaraEscritura = 1343029254

function Get-PermisosAmplios([string]$ruta) {
  $res = @()
  try { $acl = Get-Acl -LiteralPath $ruta -ErrorAction Stop } catch { return @('(no se pudo leer el permiso)') }
  foreach ($r in $acl.Access) {
    if ("$($r.AccessControlType)" -ne 'Allow') { continue }
    $sid = $null
    try { $sid = $r.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { $sid = "$($r.IdentityReference)" }
    if (-not $script:SidAmplios.ContainsKey($sid)) { continue }
    $d = [int32]$r.FileSystemRights
    $escribe = (($d -band $script:MascaraEscritura) -ne 0)
    $lee = ((($d -band 1) -ne 0) -or ($d -lt 0) -or (($d -band 268435456) -ne 0))
    $tipo = 'otro'
    if ($escribe) { $tipo = 'ESCRIBE' } elseif ($lee) { $tipo = 'lee' }
    $soloHijos = ''
    if ("$($r.PropagationFlags)" -match 'InheritOnly') { $soloHijos = ' (solo en lo de adentro)' }
    $res += ('{0}: {1}{2}' -f $script:SidAmplios[$sid], $tipo, $soloHijos)
  }
  if ($res.Count -eq 0) { $res = @('ninguno') }
  return ($res | Select-Object -Unique)
}

function Test-PermisoAmplio([string[]]$permisos, [string]$tipo) {
  return [bool]($permisos | Where-Object { $_ -match (': ' + $tipo) -and $_ -notmatch 'solo en lo de adentro' })
}

$esAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

try {
  Write-Titulo ("Inventario Fase 0 (entorno dev) - {0} - {1:yyyy-MM-dd HH:mm}" -f $pc, $inicio)
  Write-Linea 'Solo lectura. No se muestran claves, tokens ni consultas.'
  if (-not $esAdmin) {
    Write-Linea 'AVISO: no se esta corriendo como Administrador. Faltaran datos de otros usuarios.'
    Add-Alerta 'INFO' 'El inventario no corrio como Administrador: repetirlo elevado.'
  }

  # ---------------------------------------------------------------- 1
  Write-Titulo '1. Equipo, memoria y disco'
  $os = Get-CimInstance Win32_OperatingSystem
  $cs = Get-CimInstance Win32_ComputerSystem
  $cpus = @(Get-CimInstance Win32_Processor)
  Write-Linea ('Windows: {0} ({1}, build {2}) | ultimo arranque {3}' -f $os.Caption, $os.OSArchitecture, $os.BuildNumber, $os.LastBootUpTime)
  Write-Linea ('CPU: {0} | nucleos {1} | hilos {2}' -f $cpus[0].Name.Trim(), ($cpus | Measure-Object NumberOfCores -Sum).Sum, ($cpus | Measure-Object NumberOfLogicalProcessors -Sum).Sum)
  $ramTotalMB = [math]::Round($cs.TotalPhysicalMemory / 1MB)
  $commitPct = [math]::Round(100 * ($os.TotalVirtualMemorySize - $os.FreeVirtualMemory) / $os.TotalVirtualMemorySize, 1)
  Write-Linea ('RAM total: {0} MB | libre ahora: {1} MB | memoria comprometida: {2}%' -f $ramTotalMB, [math]::Round($os.FreePhysicalMemory / 1KB), $commitPct)
  foreach ($d in Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3') {
    Write-Linea ('Disco {0}: total {1} GB | libre {2} GB' -f $d.DeviceID, [math]::Round($d.Size / 1GB, 1), [math]::Round($d.FreeSpace / 1GB, 1))
  }
  try {
    Get-PhysicalDisk -ErrorAction Stop | ForEach-Object {
      Write-Linea ('Disco fisico: {0} | tipo {1} | bus {2} | {3} GB' -f $_.FriendlyName, $_.MediaType, $_.BusType, [math]::Round($_.Size / 1GB))
    }
  } catch { }
  Write-Linea 'Muestra de 1 minuto (6 x 10 s):'
  $muestras = @()
  for ($i = 0; $i -lt 6; $i++) {
    $x = Get-Muestra
    $muestras += $x
    Write-Linea ('  {0}  RAM libre {1} MB  comprometida {2}%  CPU {3}%  paginas/s {4}  cola disco {5}' -f $x.Hora, $x.RamLibreMB, $x.CommitPct, $x.CpuPct, $x.Paginas, $x.ColaDisco)
    if ($i -lt 5) { Start-Sleep -Seconds 10 }
  }
  $ramMin = ($muestras | Measure-Object RamLibreMB -Minimum).Minimum
  $procs = @(Get-CimInstance Win32_Process)
  Write-Linea 'Memoria por programa (top 12, sumando procesos del mismo nombre):'
  $procs | Group-Object Name | ForEach-Object {
    [pscustomobject]@{ Nombre = $_.Name; N = $_.Count; MB = [math]::Round((($_.Group | Measure-Object WorkingSetSize -Sum).Sum) / 1MB) }
  } | Sort-Object MB -Descending | Select-Object -First 12 | ForEach-Object {
    Write-Linea ('  {0,-30} x{1,-3} {2,6} MB' -f $_.Nombre, $_.N, $_.MB)
  }

  # ---------------------------------------------------------------- 2
  Write-Titulo '2. Encendidos, apagados y suspensiones (ultimos 14 dias)'
  $etiquetas = @{
    'EventLog|6005' = 'ENCENDIDO'; 'EventLog|6006' = 'apagado'; 'EventLog|6008' = 'APAGADO INESPERADO'
    'Microsoft-Windows-Kernel-General|12' = 'inicio del sistema'; 'Microsoft-Windows-Kernel-General|13' = 'cierre del sistema'
    'Microsoft-Windows-Kernel-Power|42' = 'suspension'; 'Microsoft-Windows-Power-Troubleshooter|1' = 'reanudacion'
  }
  try {
    $ev = Get-WinEvent -FilterHashtable @{ LogName = 'System'; Id = 6005, 6006, 6008, 12, 13, 42, 1; StartTime = (Get-Date).AddDays(-14) } -ErrorAction Stop |
      Sort-Object TimeCreated
    foreach ($e in $ev) {
      $k = '{0}|{1}' -f $e.ProviderName, $e.Id
      if ($etiquetas.ContainsKey($k)) { Write-Linea ('  {0:yyyy-MM-dd ddd HH:mm}  {1}' -f $e.TimeCreated, $etiquetas[$k]) }
    }
  } catch { Write-Linea ('  No se pudo leer el registro de eventos: {0}' -f $_.Exception.Message) }

  # ---------------------------------------------------------------- 3
  Write-Titulo '3. Usuarios locales'
  $admins = @()
  try {
    $grp = Get-LocalGroup -SID 'S-1-5-32-544' -ErrorAction Stop
    $admins = @(([ADSI]("WinNT://./{0},group" -f $grp.Name)).Invoke('Members') | ForEach-Object { $_.GetType().InvokeMember('Name', 'GetProperty', $null, $_, $null) })
  } catch { }
  try {
    foreach ($u in Get-LocalUser -ErrorAction Stop) {
      $esAdm = ($admins -contains $u.Name)
      Write-Linea ('  {0,-22} activo={1,-5} admin={2,-5} ultimo inicio={3} | clave vence={4}' -f $u.Name, $u.Enabled, $esAdm, $u.LastLogon, $u.PasswordExpires)
    }
    if (Get-LocalUser -Name 'dev' -ErrorAction SilentlyContinue) { Add-Alerta 'INFO' "Ya existe un usuario local llamado 'dev'." }
  } catch { Write-Linea ('  No se pudieron listar usuarios: {0}' -f $_.Exception.Message) }
  $wl = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' -ErrorAction SilentlyContinue
  if ($wl) {
    $claveAuto = 'no'
    if ($wl.PSObject.Properties.Name -contains 'DefaultPassword') { $claveAuto = 'SI (no se muestra)' }
    Write-Linea ('Inicio de sesion automatico: AutoAdminLogon={0} | usuario={1} | clave en el registro: {2}' -f $wl.AutoAdminLogon, $wl.DefaultUserName, $claveAuto)
    if ("$($wl.AutoAdminLogon)" -eq '1') { Add-Alerta 'INFO' 'La PC inicia sesion sola: al crear el usuario dev hay que probar un reinicio (no debe romper el inicio automatico).' }
  }
  Write-Linea 'Politica de contrasenas (net accounts):'
  (& net accounts 2>$null) | Where-Object { $_ -and $_ -notmatch '^-+$' } | ForEach-Object { Write-Linea ('    {0}' -f $_.Trim()) }

  # ---------------------------------------------------------------- 4
  Write-Titulo '4. Tareas programadas (fuera de \Microsoft\)'
  $rutasRepo = New-Object System.Collections.Generic.HashSet[string]([StringComparer]::OrdinalIgnoreCase)
  $tareas = @(Get-ScheduledTask | Where-Object { $_.TaskPath -notlike '\Microsoft\*' })
  foreach ($t in $tareas) {
    $info = $null
    try { $info = Get-ScheduledTaskInfo -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction Stop } catch { }
    $p = $t.Principal
    Write-Linea ('- {0}{1} | estado {2} | usuario {3} | sesion {4} | nivel {5}' -f $t.TaskPath, $t.TaskName, $t.State, $p.UserId, $p.LogonType, $p.RunLevel)
    if ($info) { Write-Linea ('    ultima {0} (resultado 0x{1:X}) | proxima {2}' -f $info.LastRunTime, $info.LastTaskResult, $info.NextRunTime) }
    foreach ($tr in $t.Triggers) {
      $tipo = ($tr.CimClass.CimClassName -replace '^MSFT_Task', '' -replace 'Trigger$', '')
      $rep = ''
      if ($tr.Repetition -and $tr.Repetition.Interval) { $rep = (' cada {0} durante {1}' -f $tr.Repetition.Interval, $tr.Repetition.Duration) }
      Write-Linea ('    disparador: {0} {1}{2} activo={3}' -f $tipo, $tr.StartBoundary, $rep, $tr.Enabled)
    }
    $textoAcc = ''
    foreach ($a in $t.Actions) {
      Write-Linea ('    accion: {0} {1}' -f (Hide-Secreto $a.Execute), (Hide-Secreto $a.Arguments))
      if ($a.WorkingDirectory) { Write-Linea ('    carpeta: {0}' -f $a.WorkingDirectory) }
      $textoAcc += (' {0} {1} {2}' -f $a.Execute, $a.Arguments, $a.WorkingDirectory)
    }
    foreach ($m in [regex]::Matches($textoAcc, '([A-Za-z]:\\[^"*?<>|]+?)\\infra\\')) { [void]$rutasRepo.Add($m.Groups[1].Value) }
    $esCritica = ($t.TaskName + $textoAcc) -match '(?i)guardian|auto_?pull|autopull'
    $elevada = ("$($p.RunLevel)" -eq 'Highest') -or ("$($p.UserId)" -match '(?i)SYSTEM|S-1-5-18')
    if ($esCritica -and $elevada) {
      Add-Alerta 'B4' ("La tarea '{0}' (guardian/auto-pull) corre elevada o como SYSTEM: puede matar procesos de otros usuarios." -f $t.TaskName)
    }
  }

  # repos con .git en lugares habituales
  foreach ($perfil in Get-ChildItem 'C:\Users' -Directory -ErrorAction SilentlyContinue) {
    foreach ($sub in 'Documents', 'Desktop', '') {
      $base = Join-Path $perfil.FullName $sub
      if (-not (Test-Ruta $base)) { continue }
      Get-ChildItem $base -Directory -ErrorAction SilentlyContinue | Where-Object { Test-Ruta (Join-Path $_.FullName '.git') } |
        ForEach-Object { [void]$rutasRepo.Add($_.FullName) }
    }
  }
  Get-ChildItem 'C:\' -Directory -ErrorAction SilentlyContinue | Where-Object { Test-Ruta (Join-Path $_.FullName '.git') } |
    ForEach-Object { [void]$rutasRepo.Add($_.FullName) }
  Write-Linea ''
  Write-Linea 'Carpetas de repos encontradas:'
  foreach ($r in $rutasRepo) { Write-Linea ('  {0}' -f $r) }

  # ---------------------------------------------------------------- 5
  Write-Titulo '5. Servicios relevantes'
  $servicios = @(Get-CimInstance Win32_Service | Where-Object { ('{0} {1} {2}' -f $_.Name, $_.DisplayName, $_.PathName) -match '(?i)mysql|cloudflare|hermes|radmin|python|uvicorn|nssm|winsw|motoshop|masvital' })
  foreach ($s in $servicios) {
    Write-Linea ('- {0} ({1}) | {2} | inicio {3} | cuenta {4}' -f $s.Name, $s.DisplayName, $s.State, $s.StartMode, $s.StartName)
    Write-Linea ('    {0}' -f (Hide-Secreto $s.PathName))
  }

  # ---------------------------------------------------------------- 6
  Write-Titulo '6. Procesos relevantes (dueno y linea de comandos enmascarada)'
  foreach ($pr in ($procs | Where-Object { $_.Name -match '(?i)^(pythonw?|mysqld(-nt)?|cloudflared|node|wscript)\.exe$' })) {
    $duenio = '?'
    try {
      $o = Invoke-CimMethod -InputObject $pr -MethodName GetOwner -ErrorAction Stop
      if ($o.User) { $duenio = '{0}\{1}' -f $o.Domain, $o.User }
    } catch { }
    Write-Linea ('- {0} PID {1} (padre {2}) | dueno {3} | {4} MB | programa {5}' -f $pr.Name, $pr.ProcessId, $pr.ParentProcessId, $duenio, [math]::Round($pr.WorkingSetSize / 1MB), $pr.ExecutablePath)
    if ($pr.CommandLine) { Write-Linea ('    {0}' -f (Hide-Secreto $pr.CommandLine)) }
  }

  # ---------------------------------------------------------------- 7
  Write-Titulo '7. Puertos en escucha'
  $nombres = @{}
  foreach ($pr in $procs) { $nombres[[int]$pr.ProcessId] = $pr.Name }
  $escucha = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue)
  foreach ($c in ($escucha | Sort-Object LocalPort, LocalAddress)) {
    Write-Linea ('  {0,-16} {1,-6} {2}' -f $c.LocalAddress, $c.LocalPort, $nombres[[int]$c.OwningProcess])
  }
  foreach ($pt in 3307, 8100) {
    if ($escucha | Where-Object { $_.LocalPort -eq $pt }) { Add-Alerta 'PUERTO' ("El puerto {0}, propuesto para dev, ya esta en uso." -f $pt) }
  }
  if ($escucha | Where-Object { $_.LocalPort -eq 3306 -and ($_.LocalAddress -eq '0.0.0.0' -or $_.LocalAddress -eq '::') }) {
    Add-Alerta 'INFO' 'MySQL de prod escucha en todas las interfaces (3306 en 0.0.0.0), no solo en 127.0.0.1.'
  }
  if ($escucha | Where-Object { $_.LocalPort -eq 8000 -and ($_.LocalAddress -eq '0.0.0.0' -or $_.LocalAddress -eq '::') }) {
    Add-Alerta 'CTX-D8' 'La API de prod escucha en 0.0.0.0:8000 (contexto, en pausa). Dev usa secretos propios: sus tokens no sirven en prod.'
  }

  # ---------------------------------------------------------------- 8
  Write-Titulo '8. MySQL de prod (sin mostrar claves ni consultas)'
  $binDir = $null; $iniPath = $null; $datadir = $null
  foreach ($s in @($servicios | Where-Object { $_.PathName -match '(?i)mysqld' })) {
    if ($s.PathName -match '(?i)"?([A-Za-z]:\\[^"]*?)\\mysqld[^\\"]*\.exe') { $binDir = $Matches[1] }
    if ($s.PathName -match '(?i)--defaults-file="?([^"]+?\.(ini|cnf))') { $iniPath = $Matches[1] }
    Write-Linea ('Servicio MySQL: {0} | cuenta {1} | {2}' -f $s.Name, $s.StartName, $s.State)
  }
  if (-not $binDir) {
    $pm = $procs | Where-Object { $_.Name -match '(?i)^mysqld' } | Select-Object -First 1
    if ($pm -and $pm.ExecutablePath) { $binDir = Split-Path $pm.ExecutablePath }
  }
  $mysqlExe = $null
  if ($binDir -and (Test-Ruta (Join-Path $binDir 'mysql.exe'))) { $mysqlExe = Join-Path $binDir 'mysql.exe' }
  if (-not $mysqlExe) { $cmd = Get-Command mysql.exe -ErrorAction SilentlyContinue; if ($cmd) { $mysqlExe = $cmd.Source } }
  Write-Linea ('Binarios: {0}' -f $binDir)
  Write-Linea ('Cliente: {0}' -f $mysqlExe)
  if ($mysqlExe) { Write-Linea ('Version del cliente: {0}' -f ((& $mysqlExe --version 2>&1) -join ' ')) }
  if (-not $iniPath -and $binDir) {
    foreach ($cand in @((Join-Path (Split-Path $binDir) 'my.ini'), (Join-Path $env:WINDIR 'my.ini'), 'C:\my.ini', (Join-Path (Split-Path $binDir) 'my.cnf'))) {
      if (Test-Ruta $cand) { $iniPath = $cand; break }
    }
  }
  if ($iniPath -and (Test-Ruta $iniPath)) {
    Write-Linea ('Configuracion: {0}' -f $iniPath)
    Get-Content $iniPath | Where-Object {
      $_ -match '^\s*(\[|port|bind-address|datadir|basedir|skip-networking|key_buffer|secure[-_]file[-_]priv|log[-_]bin|max_connections|default-character-set|character[-_]set[-_]server|query_cache_size|table_cache|enable-named-pipe|shared-memory)' -and $_ -notmatch '(?i)pass'
    } | ForEach-Object { Write-Linea ('    {0}' -f $_.Trim()) }
    foreach ($ln in Get-Content $iniPath) { if ($ln -match '^\s*datadir\s*=\s*"?([^"]+?)"?\s*$') { $datadir = $Matches[1] -replace '/', '\' } }
  }

  function Invoke-MySQLPrueba([string]$usuario, [string]$servidor, [string]$sql, [bool]$claveVacia) {
    if (-not $mysqlExe) { return [pscustomobject]@{ Ok = $false; Lineas = @('sin cliente mysql') } }
    $a = @('-h', $servidor, '-P', '3306', '-u', $usuario, '--connect_timeout=5', '-N', '-B')
    if ($claveVacia) { $a += '--password=' }
    $a += @('-e', $sql)
    $salidaMy = & $mysqlExe @a 2>&1
    $ok = ($LASTEXITCODE -eq 0)
    $lineas = @($salidaMy | ForEach-Object { [regex]::Replace("$_", "(?i)PASSWORD\s+'[^']*'", "PASSWORD '***'") })
    return [pscustomobject]@{ Ok = $ok; Lineas = $lineas }
  }

  $sesion = $null
  if ($mysqlExe) {
    foreach ($h in 'localhost', '127.0.0.1') {
      $r = Invoke-MySQLPrueba 'root' $h 'SELECT 1' $true
      $estado = 'no entra'
      if ($r.Ok) { $estado = 'ENTRA' }
      Write-Linea ('root SIN clave via {0}: {1}' -f $h, $estado)
      if ($r.Ok) {
        Add-Alerta 'CTX-B1' ("root entra SIN CLAVE via {0} (contexto, en pausa)." -f $h)
        if (-not $sesion) { $sesion = @{ u = 'root'; h = $h; v = $true } }
      }
      $r2 = Invoke-MySQLPrueba 'zz_prueba_anonima' $h 'SELECT CURRENT_USER()' $true
      if ($r2.Ok) {
        Write-Linea ('usuario inventado SIN clave via {0}: ENTRA como {1}' -f $h, ($r2.Lineas -join ' '))
        Add-Alerta 'CTX-B1' ("Hay una cuenta ANONIMA: cualquier nombre entra sin clave via {0} (contexto, en pausa)." -f $h)
        $g = Invoke-MySQLPrueba 'zz_prueba_anonima' $h 'SHOW GRANTS' $true
        foreach ($ln in $g.Lineas) { Write-Linea ('    permiso anonimo: {0}' -f $ln) }
      } else {
        Write-Linea ('usuario inventado SIN clave via {0}: no entra' -f $h)
      }
    }
    if (-not $sesion -and $PedirClaveMySQL) {
      $sec = Read-Host 'Clave de root de MySQL (no se muestra ni se guarda; Enter para omitir)' -AsSecureString
      $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
      try { $plano = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
      if ($plano) { $env:MYSQL_PWD = $plano; $sesion = @{ u = 'root'; h = 'localhost'; v = $false } }
      $plano = $null
    }
    if ($sesion) {
      $q = { param($sql) Invoke-MySQLPrueba $sesion.u $sesion.h $sql $sesion.v }
      $r = & $q 'SELECT VERSION()'
      if (-not $r.Ok) {
        Write-Linea 'No se pudo entrar con la clave dada.'
      } else {
        Write-Linea ('Version del servidor: {0}' -f ($r.Lineas -join ' '))
        $r = & $q "SELECT user, host, IF(password='', 'SIN_CLAVE', 'con_clave') FROM mysql.user ORDER BY user, host"
        Write-Linea 'Cuentas (usuario, origen, clave si/no; nunca el hash):'
        foreach ($ln in $r.Lineas) { Write-Linea ('    {0}' -f ($ln -replace "`t", ' | ')) }
        $sinClave = @($r.Lineas | Where-Object { $_ -match 'SIN_CLAVE' }).Count
        $anonimas = @($r.Lineas | Where-Object { $_ -match "^`t" }).Count
        if ($sinClave -gt 0) { Add-Alerta 'CTX-B1' ("{0} cuenta(s) de MySQL sin clave." -f $sinClave) }
        if ($anonimas -gt 0) { Add-Alerta 'CTX-B1' ("{0} cuenta(s) anonima(s) en MySQL." -f $anonimas) }
        $r = & $q "SHOW VARIABLES WHERE Variable_name IN ('datadir','basedir','port','secure_file_priv','log_bin','key_buffer_size','query_cache_size','skip_networking','character_set_server','collation_server','lower_case_table_names','max_connections')"
        Write-Linea 'Variables:'
        foreach ($ln in $r.Lineas) {
          Write-Linea ('    {0}' -f ($ln -replace "`t", ' = '))
          if ($ln -match "^datadir`t(.+)$") { $datadir = $Matches[1].TrimEnd('\', '/') -replace '/', '\' }
        }
        $r = & $q 'SHOW FULL PROCESSLIST'
        Write-Linea 'Conexiones abiertas ahora (usuario | origen | base | comando), sin consultas:'
        $r.Lineas | ForEach-Object {
          $c = $_ -split "`t"
          if ($c.Count -ge 5) { '{0} | {1} | base={2} | {3}' -f $c[1], ($c[2] -replace ':\d+$', ''), $c[3], $c[4] }
        } | Group-Object | Sort-Object Count -Descending | ForEach-Object { Write-Linea ('    {0} x {1}' -f $_.Count, $_.Name) }
        $r = & $q "SELECT table_schema, engine, COUNT(*), ROUND(SUM(data_length+index_length)/1048576) FROM information_schema.TABLES WHERE table_schema NOT IN ('information_schema','mysql') GROUP BY table_schema, engine"
        Write-Linea 'Bases (base | motor | tablas | MB):'
        foreach ($ln in $r.Lineas) { Write-Linea ('    {0}' -f ($ln -replace "`t", ' | ')) }
      }
    } else {
      Write-Linea 'Sin sesion de MySQL: no se contaron cuentas. Para contarlas, volver a correr con -PedirClaveMySQL.'
    }
  }
  if (-not $datadir -and $binDir) { $datadir = Join-Path (Split-Path $binDir) 'data' }

  # ---------------------------------------------------------------- 9
  Write-Titulo '9. Conexiones guardadas (ODBC) y configuracion de sgHermes'
  $llavesOdbc = @('HKLM:\SOFTWARE\ODBC\ODBC.INI', 'HKLM:\SOFTWARE\WOW6432Node\ODBC\ODBC.INI')
  foreach ($hu in Get-ChildItem 'Registry::HKEY_USERS' -ErrorAction SilentlyContinue) {
    $llavesOdbc += ('Registry::HKEY_USERS\{0}\Software\ODBC\ODBC.INI' -f $hu.PSChildName)
  }
  foreach ($ko in $llavesOdbc) {
    if (-not (Test-Ruta $ko)) { continue }
    foreach ($k in Get-ChildItem $ko -ErrorAction SilentlyContinue) {
      if ($k.PSChildName -eq 'ODBC Data Sources') { continue }
      $pp = Get-ItemProperty $k.PSPath -ErrorAction SilentlyContinue
      if (-not $pp) { continue }
      $props = $pp.PSObject.Properties | Where-Object { $_.Name -notlike 'PS*' }
      $usr = ($props | Where-Object { $_.Name -match '^(?i)(uid|user|username)$' } | ForEach-Object { $_.Value }) -join ','
      $tieneClave = [bool]($props | Where-Object { $_.Name -match '^(?i)(pwd|password)$' -and $_.Value })
      $drv = ''
      if ($pp.Driver) { $drv = Split-Path -Leaf $pp.Driver }
      $hayClaveTxt = 'no'
      if ($tieneClave) { $hayClaveTxt = 'SI' }
      Write-Linea ('- DSN {0} ({1}) | driver {2} | servidor {3}:{4} | base {5} | usuario {6} | clave guardada: {7}' -f $k.PSChildName, ($ko -replace '^.*?(HKLM|HKEY_USERS).*$', '$1'), $drv, $pp.SERVER, $pp.PORT, $pp.DATABASE, $usr, $hayClaveTxt)
      if ($tieneClave -and $ko -like 'HKLM:*') { Add-Alerta 'CTX-B2' ("El DSN ODBC '{0}' guarda la clave en HKLM, que cualquier usuario de la PC puede leer." -f $k.PSChildName) }
      elseif ($tieneClave) { Add-Alerta 'INFO' ("El DSN ODBC de usuario '{0}' guarda la clave (solo la lee ese usuario y los administradores)." -f $k.PSChildName) }
    }
  }
  $bases = @('C:\', 'C:\Program Files', 'C:\Program Files (x86)', 'C:\ProgramData')
  foreach ($perfil in Get-ChildItem 'C:\Users' -Directory -ErrorAction SilentlyContinue) {
    $bases += $perfil.FullName; $bases += (Join-Path $perfil.FullName 'Documents'); $bases += (Join-Path $perfil.FullName 'Desktop')
  }
  $dirsHermes = @()
  foreach ($b in $bases) {
    if (Test-Ruta $b) { $dirsHermes += @(Get-ChildItem $b -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '(?i)hermes' }) }
  }
  if ($dirsHermes.Count -eq 0) { Write-Linea 'No se encontraron carpetas de sgHermes en los lugares habituales.' }
  foreach ($d in $dirsHermes) {
    $perm = Get-PermisosAmplios $d.FullName
    Write-Linea ('Carpeta sgHermes: {0} | permisos amplios: {1}' -f $d.FullName, ($perm -join '; '))
    $archivos = @(Get-ChildItem $d.FullName -Recurse -Depth 3 -File -Include *.ini, *.cfg, *.conf, *.config, *.xml, *.udl, *.properties, *.json, *.txt -ErrorAction SilentlyContinue | Where-Object { $_.Length -lt 512KB })
    foreach ($f in $archivos) {
      $txt = $null
      try { $txt = Get-Content -LiteralPath $f.FullName -Raw -ErrorAction Stop } catch { }
      if (-not $txt) { continue }
      if ($txt -notmatch '(?i)mysql|odbc|3306|server|database|localhost|driver') { continue }
      $usuarios = @([regex]::Matches($txt, '(?im)\b(?:uid|user id|user|usuario|username)\s*[=:]\s*"?([^;"\r\n<]{1,40})') | ForEach-Object { $_.Groups[1].Value.Trim() } | Select-Object -Unique)
      $clave = [regex]::IsMatch($txt, '(?im)\b(?:pwd|password|contrasena|clave|pass)\s*[=:]\s*"?[^;"\r\n\s<]')
      if ($usuarios.Count -eq 0 -and -not $clave) { continue }
      $permF = Get-PermisosAmplios $f.FullName
      $claveTxt = 'no'
      if ($clave) { $claveTxt = 'SI' }
      Write-Linea ('  archivo {0} | usuario(s) de base: {1} | clave guardada: {2} | permisos amplios: {3}' -f $f.FullName, ($usuarios -join ','), $claveTxt, ($permF -join '; '))
      if ($clave -and ((Test-PermisoAmplio $permF 'lee') -or (Test-PermisoAmplio $permF 'ESCRIBE'))) {
        Add-Alerta 'CTX-B2' ("{0} guarda una clave y cualquier usuario de la PC puede leerlo. Para dev: B3 le niega el acceso." -f $f.FullName)
      }
    }
  }

  # ---------------------------------------------------------------- 10
  Write-Titulo '10. Permisos de carpetas y archivos sensibles (solo Todos/Usuarios/Autenticados/INTERACTIVE)'
  $objetivos = New-Object System.Collections.Generic.List[object]
  foreach ($r in $rutasRepo) {
    $objetivos.Add(@{ Ruta = $r; Clase = 'repo de prod' })
    Get-ChildItem -LiteralPath $r -Recurse -Depth 3 -Force -File -Filter '.env*' -ErrorAction SilentlyContinue |
      Where-Object { $_.Name -notmatch '(?i)example|sample|template' } |
      ForEach-Object { $objetivos.Add(@{ Ruta = $_.FullName; Clase = 'archivo .env' }) }
  }
  foreach ($perfil in Get-ChildItem 'C:\Users' -Directory -ErrorAction SilentlyContinue) {
    if ($perfil.Name -in 'Public', 'Default', 'Default User', 'All Users') { continue }
    $objetivos.Add(@{ Ruta = $perfil.FullName; Clase = 'perfil de usuario' })
    foreach ($sub in '.cloudflared', 'Backups', '.ssh') {
      $p2 = Join-Path $perfil.FullName $sub
      if (Test-Ruta $p2) { $objetivos.Add(@{ Ruta = $p2; Clase = $sub }) }
    }
  }
  foreach ($extra in @(
      @{ Ruta = $datadir; Clase = 'datos de MySQL' },
      @{ Ruta = $binDir; Clase = 'binarios de MySQL' },
      @{ Ruta = $iniPath; Clase = 'configuracion de MySQL' },
      @{ Ruta = 'C:\'; Clase = 'raiz C:' },
      @{ Ruta = 'C:\Backups'; Clase = 'Backups' },
      @{ Ruta = 'C:\Backups\MasVital'; Clase = 'Backups' },
      @{ Ruta = 'C:\ProgramData\cloudflared'; Clase = '.cloudflared' },
      @{ Ruta = (Join-Path $env:WINDIR 'System32\config\systemprofile\.cloudflared'); Clase = '.cloudflared' },
      @{ Ruta = 'C:\Program Files (x86)\cloudflared'; Clase = '.cloudflared' },
      @{ Ruta = 'C:\Program Files\cloudflared'; Clase = '.cloudflared' })) {
    if ($extra.Ruta -and (Test-Ruta $extra.Ruta)) { $objetivos.Add($extra) }
  }
  foreach ($o in $objetivos) {
    $perm = Get-PermisosAmplios $o.Ruta
    Write-Linea ('- [{0}] {1}' -f $o.Clase, $o.Ruta)
    Write-Linea ('    {0}' -f ($perm -join '; '))
    $lee = (Test-PermisoAmplio $perm 'lee') -or (Test-PermisoAmplio $perm 'ESCRIBE')
    $escribe = Test-PermisoAmplio $perm 'ESCRIBE'
    switch ($o.Clase) {
      'repo de prod'      { if ($escribe) { Add-Alerta 'B3' ("Cualquier usuario puede ESCRIBIR en el repo de prod {0}: en F4 se le niega el acceso al usuario dev." -f $o.Ruta) } }
      'archivo .env'      { if ($lee) { Add-Alerta 'CTX-B2' ("Cualquier usuario puede leer {0}." -f $o.Ruta) } }
      'perfil de usuario' { if ($lee) { Add-Alerta 'CTX-B2' ("Cualquier usuario puede entrar al perfil {0}." -f $o.Ruta) } }
      'datos de MySQL'    { if ($escribe) { Add-Alerta 'B3' ("Cualquier usuario puede ESCRIBIR en los datos de MySQL ({0})." -f $o.Ruta) } elseif ($lee) { Add-Alerta 'INFO' ("Cualquier usuario puede leer los datos de MySQL ({0})." -f $o.Ruta) } }
      'configuracion de MySQL' { if ($escribe) { Add-Alerta 'B3' ("Cualquier usuario puede cambiar la configuracion de MySQL ({0})." -f $o.Ruta) } }
      'binarios de MySQL' { if ($escribe) { Add-Alerta 'B3' ("Cualquier usuario puede cambiar los programas de MySQL ({0})." -f $o.Ruta) } }
      'raiz C:'           { if (@($perm | Where-Object { $_ -match 'ESCRIBE' }).Count -gt 0) { Add-Alerta 'H6' 'Las carpetas nuevas en C:\ heredan escritura para usuarios autenticados: C:\Dev y C:\BuzonDev se crean con /inheritance:r y permisos explicitos.' } }
      '.cloudflared'      { if ($lee) { Add-Alerta 'CTX-B2' ("Cualquier usuario puede leer las credenciales del tunel en {0}." -f $o.Ruta) } }
      default             { if ($lee) { Add-Alerta 'INFO' ("Cualquier usuario puede leer {0}." -f $o.Ruta) } }
    }
  }

  # ---------------------------------------------------------------- 11
  Write-Titulo '11. Archivos que prod ya genera (los reutilizaria dev)'
  foreach ($r in $rutasRepo) {
    Write-Linea ('Repo: {0}' -f $r)
    foreach ($sub in 'out', 'motoshop-app\api\out') {
      Get-ChildItem (Join-Path $r $sub) -Filter *.duckdb -File -ErrorAction SilentlyContinue | ForEach-Object {
        Write-Linea ('    {0}\{1}  {2} MB  {3:yyyy-MM-dd HH:mm}' -f $sub, $_.Name, [math]::Round($_.Length / 1MB, 1), $_.LastWriteTime)
      }
    }
    $st = Join-Path $r '_staging'
    if (Test-Ruta $st) {
      $pq = @(Get-ChildItem $st -Recurse -File -Filter *.parquet -ErrorAction SilentlyContinue)
      if ($pq.Count -gt 0) {
        $ult = ($pq | Sort-Object LastWriteTime | Select-Object -Last 1).LastWriteTime
        Write-Linea ('    _staging: {0} parquet, {1} MB, ultimo {2:yyyy-MM-dd HH:mm}' -f $pq.Count, [math]::Round(($pq | Measure-Object Length -Sum).Sum / 1MB, 1), $ult)
      }
    }
    foreach ($sub in 'logs', 'infra\logs') {
      $lg = Join-Path $r $sub
      if (Test-Ruta $lg) {
        Get-ChildItem $lg -File -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 8 | ForEach-Object {
          Write-Linea ('    {0}\{1}  {2:yyyy-MM-dd HH:mm}  {3} KB' -f $sub, $_.Name, $_.LastWriteTime, [math]::Round($_.Length / 1KB))
        }
      }
    }
  }
  $dirsResp = @('C:\Backups')
  foreach ($perfil in Get-ChildItem 'C:\Users' -Directory -ErrorAction SilentlyContinue) { $dirsResp += (Join-Path $perfil.FullName 'Backups') }
  foreach ($dr in $dirsResp) {
    if (-not (Test-Ruta $dr)) { continue }
    $arch = @(Get-ChildItem $dr -Recurse -Depth 2 -File -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '(?i)\.(sql|gz|zip|7z)$' } | Sort-Object LastWriteTime -Descending)
    Write-Linea ('Respaldos en {0}: {1} archivos' -f $dr, $arch.Count)
    $arch | Select-Object -First 8 | ForEach-Object { Write-Linea ('    {0}  {1} MB  {2:yyyy-MM-dd ddd HH:mm}' -f $_.Name, [math]::Round($_.Length / 1MB, 1), $_.LastWriteTime) }
  }

  # ---------------------------------------------------------------- 12
  Write-Titulo '12. Repos y credenciales de git (sin mostrar secretos)'
  $git = $null
  $gc = Get-Command git.exe -ErrorAction SilentlyContinue
  if ($gc) { $git = $gc.Source }
  if (-not $git) { foreach ($c in 'C:\Program Files\Git\cmd\git.exe', 'C:\Program Files (x86)\Git\cmd\git.exe') { if (Test-Ruta $c) { $git = $c } } }
  foreach ($r in $rutasRepo) {
    if (-not (Test-Ruta (Join-Path $r '.git'))) { continue }
    Write-Linea ('Repo: {0}' -f $r)
    if ($git) {
      $rama = & $git -c safe.directory=* -C $r rev-parse --abbrev-ref HEAD 2>$null
      $ult = & $git -c safe.directory=* -C $r log -1 --format='%h %ci' 2>$null
      Write-Linea ('    rama {0} | ultimo commit {1}' -f $rama, $ult)
      if ($rama -and "$rama".Trim() -ne 'main') { Add-Alerta 'B8' ("El repo {0} no esta en main (esta en '{1}'): el guardian de prod despliega la rama actual." -f $r, "$rama".Trim()) }
      & $git -c safe.directory=* -C $r remote -v 2>$null | Select-Object -First 2 | ForEach-Object { Write-Linea ('    remoto: {0}' -f (Hide-Secreto $_)) }
      $helper = & $git -c safe.directory=* -C $r config --get credential.helper 2>$null
      Write-Linea ('    credential.helper: {0}' -f $helper)
      # Para cuando el repo sea privado: solo se clasifica el tipo de remoto; la URL no se imprime aqui.
      $urlOrigen = "$(& $git -c safe.directory=* -C $r config --get remote.origin.url 2>$null)".Trim()
      $tipo = 'desconocido'
      if ($urlOrigen -match '^(git@|ssh://)') { $tipo = 'ssh (depende de una llave SSH del usuario de prod)' }
      elseif ($urlOrigen -match '^https://[^/@]+@') { $tipo = 'https con usuario o token dentro de la URL' }
      elseif ($urlOrigen -match '^https://') { $tipo = 'https sin credencial en la URL' }
      Write-Linea ('    tipo de remoto: {0}' -f $tipo)
      if ($tipo -eq 'https sin credencial en la URL') {
        Add-Alerta 'CTX-PRIV' ("El repo {0} se baja por HTTPS sin credencial en la URL: antes de volverlo privado, dejar una credencial que permita escribir (los guardianes suben al bus) y probar 'git ls-remote' y 'git push --dry-run' como el usuario de prod (plan, seccion 3.2)." -f $r)
      }
    }
  }
  foreach ($perfil in Get-ChildItem 'C:\Users' -Directory -ErrorAction SilentlyContinue) {
    if (Test-Ruta (Join-Path $perfil.FullName '.git-credentials')) { Write-Linea ('  {0}: tiene .git-credentials (no se lee)' -f $perfil.Name) }
    $ssh = Join-Path $perfil.FullName '.ssh'
    if (Test-Ruta $ssh) {
      $llaves = @(Get-ChildItem $ssh -File -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch '\.pub$|known_hosts|^config$|authorized_keys' } | ForEach-Object { $_.Name })
      if ($llaves.Count -gt 0) { Write-Linea ('  {0}: llaves SSH privadas: {1}' -f $perfil.Name, ($llaves -join ', ')) }
    }
  }

  # ---------------------------------------------------------------- resumen
  Write-Titulo 'RESUMEN PARA DECIDIR (B3-B8; CTX = contexto en pausa, no bloquea)'
  Write-Linea ('RAM total {0} MB | minima libre en la muestra {1} MB | comprometida {2}%' -f $ramTotalMB, $ramMin, $commitPct)
  if ($ramTotalMB -lt 6000) {
    Add-Alerta 'B5' ("RAM total de {0} MB: el nodo dev estaria casi siempre apagado (Render dev atiende este negocio)." -f $ramTotalMB)
  } elseif ($ramMin -lt 1200) {
    Add-Alerta 'B5' ("Solo {0} MB libres en la muestra: el nodo dev se apagaria a menudo. Conviene medir el dia completo con -MonitorMinutos." -f $ramMin)
  }
  if ($script:Alertas.Count -eq 0) {
    Write-Linea 'Sin alertas.'
  } else {
    $script:Alertas | Sort-Object -Unique | ForEach-Object { Write-Linea ('  {0}' -f $_) }
  }
  Write-Linea ''
  Write-Linea 'B6 (Vercel) y B7 (Render) se revisan en los paneles: ver LEEME_FASE0.md.'
  Write-Linea ('Duracion: {0:N0} s' -f ((Get-Date) - $inicio).TotalSeconds)
}
finally {
  Remove-Item Env:MYSQL_PWD -ErrorAction SilentlyContinue
  try {
    $script:L | Out-File -FilePath $reporte -Encoding UTF8
    Write-Host ''
    Write-Host ('Reporte guardado en: {0}' -f $reporte) -ForegroundColor Green
  } catch {
    Write-Host ('No se pudo guardar el reporte: {0}' -f $_.Exception.Message) -ForegroundColor Red
  }
}

if ($MonitorMinutos -gt 0) {
  $csv = Join-Path $Salida ('F0_{0}_{1}_monitor.csv' -f $pc, $sello)
  Write-Host ('Midiendo RAM y CPU cada minuto durante {0} min -> {1}. Deje esta ventana abierta (puede minimizarla).' -f $MonitorMinutos, $csv)
  for ($i = 0; $i -lt $MonitorMinutos; $i++) {
    $x = Get-Muestra
    $top = Get-CimInstance Win32_Process | Sort-Object WorkingSetSize -Descending | Select-Object -First 3 |
      ForEach-Object { '{0}={1}' -f $_.Name, [math]::Round($_.WorkingSetSize / 1MB) }
    [pscustomobject]@{
      Fecha      = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
      RamLibreMB = $x.RamLibreMB
      CpuPct     = $x.CpuPct
      PaginasSeg = $x.Paginas
      CommitPct  = $x.CommitPct
      ColaDisco  = $x.ColaDisco
      Top3       = ($top -join ' ')
    } | Export-Csv -Path $csv -Append -NoTypeInformation -Encoding UTF8
    Start-Sleep -Seconds 60
  }
  Write-Host ('Monitoreo terminado: {0}' -f $csv) -ForegroundColor Green
}
