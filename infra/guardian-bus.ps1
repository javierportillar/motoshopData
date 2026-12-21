<#
  guardian.ps1 -- perro guardian del nodo MotoShop.
  Corre cada 5 minutos para siempre. No decide nada de negocio: mantiene el nodo vivo
  y reporta por el bus aunque el agente de desarrollo este muerto.

  Que hace en cada vuelta:
    1. git fetch y merge --ff-only de la rama actual. Si divergen, reporta y no toca nada.
       Rebase SOLO en el worktree del bus (bus/banco-handoff); nunca en main ni en la
       rama de trabajo, nunca force-push.
    2. Si hay cambios sin commitear: corre la suite bancaria. Verde -> commit wip + push.
       Rojo -> NO commitea, deja el arbol como esta y lo reporta.
    3. /health de la API. Si no responde, la levanta con infra\start_api.ps1.
    4. Escribe un latido en el bus (FROM: motoshop-guardian) con SHA, estado, salud y
       minutos desde el ultimo mensaje del agente de desarrollo.

  No hace: force-push, rebase de commits pusheados, apply de conciliaciones, cambios de
  cuenta/tarea/autologon, ni levanta un segundo agente (dos agentes escribiendo = desastre).
#>
param(
  [string]$Repo     = "C:\Users\MotoShop\Documents\javidevmoto\motoshopData",
  [string]$BusWt    = "C:\Users\MotoShop\Documents\javidevmoto\motoshopData\bus-wt",
  [string]$Brama    = "feat/banco-transfer-25-tenant-config",
  [string]$BramaBus = "bus/banco-handoff",
  [string]$Remoto   = "github",
  [string]$Health   = "http://127.0.0.1:8000/health",
  [int]$IntervaloSeg = 300,
  [int]$SilencioMin  = 15
)

$ErrorActionPreference = "Continue"
# Sin TTY ni UI de credenciales: si git necesita autenticarse, que falle en vez
# de colgarse esperando un prompt invisible (medido: pull de >7 min).
$env:GIT_TERMINAL_PROMPT = "0"
# Ningún git puede quedarse colgado: si no mueve datos en 30 s, aborta. Un push
# sin límite en el primer ciclo después del boot congeló el bucle en el otro
# nodo (2026-11-05).
$env:GIT_HTTP_LOW_SPEED_LIMIT = "1000"
$env:GIT_HTTP_LOW_SPEED_TIME = "30"
$env:GIT_TERMINAL_ASKPASS = "0"
$env:GIT_ASKPASS = ""
$env:GCM_INTERACTIVE = "never"
$log = Join-Path $env:TEMP "guardian-banco.log"
function Log([string]$m) {
  $linea = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m
  Add-Content -Path $log -Value $linea -Encoding utf8
}

$script:GitExe = (Get-Command git.exe -ErrorAction SilentlyContinue).Source
if (-not $script:GitExe) { $script:GitExe = "git.exe" }

function _Citar-Arg([string]$a) {
  # Start-Process pasa una sola lÃƒÂ­nea de comandos: los argumentos con espacios
  # o metacaracteres tienen que ir entre comillas.
  if ($a -match '[\s"()&|<>^]') { return '"' + ($a -replace '"', '\"') + '"' }
  return $a
}

function Git([string]$dir, [string[]]$gitArgs, [int]$TimeoutSeg = 120) {
  # Timeout duro por llamada: un pull colgado no puede frenar el latido (el
  # guardiÃƒÂ¡n promete liveness). 124 = timeout, 127 = no se pudo lanzar.
  $salida = Join-Path $env:TEMP ("guardian-git-" + [guid]::NewGuid().ToString("N") + ".out")
  $errores = "$salida.err"
  $lineaArgs = ($gitArgs | ForEach-Object { _Citar-Arg $_ }) -join " "
  try {
    $p = Start-Process -FilePath $script:GitExe -ArgumentList $lineaArgs `
          -WorkingDirectory $dir -WindowStyle Hidden -PassThru `
          -RedirectStandardOutput $salida -RedirectStandardError $errores
  } catch {
    return @{ code = 127; out = "no pude lanzar git: $($_.Exception.Message)" }
  }
  $p | Wait-Process -Timeout $TimeoutSeg -ErrorAction SilentlyContinue
  if (-not $p.HasExited) {
    Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
    Remove-Item $salida, $errores -Force -ErrorAction SilentlyContinue
    return @{ code = 124; out = "timeout ${TimeoutSeg}s: git $lineaArgs" }
  }
  $texto = ""
  if (Test-Path $salida) { $texto += (Get-Content $salida -Raw -ErrorAction SilentlyContinue) }
  if (Test-Path $errores) { $texto += (Get-Content $errores -Raw -ErrorAction SilentlyContinue) }
  Remove-Item $salida, $errores -Force -ErrorAction SilentlyContinue
  return @{ code = $p.ExitCode; out = $texto }
}

function Estado-Api {
  try {
    $r = Invoke-WebRequest -Uri $Health -UseBasicParsing -TimeoutSec 8
    return ($r.StatusCode -eq 200)
  } catch { return $false }
}

function Evidencia-Api {
  $tarea = "?"
  try { $tarea = (Get-ScheduledTask -TaskName "MotoShopBackendSvc" -ErrorAction Stop).State } catch { }
  $pids = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'uvicorn|motoshop_api|api_launcher' } |
    ForEach-Object { $_.ProcessId })
  $dueno = @(Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique)
  $estado = if ($dueno.Count -gt 0) { "listener_sin_health" }
            elseif ($pids.Count -gt 0) { "COLGADA_proceso_vivo" }
            else { "caida_sin_proceso" }
  return "estado=$estado tarea=$tarea pids=$($pids -join ',') listener=$($dueno -join ',')"
}

function Asegurar-Bus {
  if (-not (Test-Path $BusWt)) {
    Git $Repo @("fetch", $Remoto, "--quiet") | Out-Null
    Git $Repo @("worktree", "add", $BusWt, "-B", "bus-wt", "$Remoto/$BramaBus") | Out-Null
  }
  Git $BusWt @("fetch", $Remoto, "--quiet") | Out-Null
  $pull = Git $BusWt @("pull", "--rebase", "--quiet", $Remoto, $BramaBus)
  return ($pull.code -eq 0)
}

function Siguiente-Seq {
  $max = 0
  foreach ($carpeta in @("inbox", "outbox")) {
    $ruta = Join-Path $BusWt "bus\motoshop\$carpeta"
    if (Test-Path $ruta) {
      Get-ChildItem $ruta -Filter "*.md" | ForEach-Object {
        $n = 0
        if ([int]::TryParse($_.Name.Substring(0, 4), [ref]$n) -and $n -gt $max) { $max = $n }
      }
    }
  }
  return ($max + 1)
}

function Minutos-Sin-Dev {
  $ultimo = Get-ChildItem (Join-Path $BusWt "bus\motoshop\outbox") -Filter "*-motoshop-*.md" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if (-not $ultimo) { return 9999 }
  return [int]((Get-Date) - $ultimo.LastWriteTime).TotalMinutes
}

$hashPropio = (Get-FileHash -LiteralPath $PSCommandPath).Hash
Log "guardian arriba: repo=$Repo cada ${IntervaloSeg}s"

# Post-autologon: dar tiempo a que la sesion y la tarea de API arranquen antes del primer ciclo
$limiteArranque = (Get-Date).AddSeconds(180)
while ((Get-Date) -lt $limiteArranque -and -not (Estado-Api)) { Start-Sleep -Seconds 10 }
Log "arranque: api=$(Estado-Api)"

# Esperar a que GitHub sea alcanzable antes del primer ciclo (misma razón que en
# el guardián de MasVital: el primer git tras el boot no puede colgarse).
$limiteRed = (Get-Date).AddMinutes(3)
while ((Get-Date) -lt $limiteRed) {
  $sonda = Git $Repo @("ls-remote", "--heads", $Remoto, $Brama)
  if ($sonda.code -eq 0) { Log "red OK: $Remoto/$Brama alcanzable"; break }
  Log "red no lista para git ($Remoto): reintento en 30 s"
  Start-Sleep -Seconds 30
}

while ($true) {
  Log "TRACE_A ciclo";
  $sha = ""; $limpio = $true; $api = $false; $suite = ""; $conflicto = $false

  # Sincronizar SIN reescribir historia. El rebase automatico aplano un merge
  # --no-ff (2026-10-26). Sobre main y sobre la rama de trabajo solo se acepta
  # fast-forward: si divergen, se reporta y no se toca nada. El rebase queda
  # exclusivamente para el worktree del bus, que es de un solo sentido.
  $ramaActual = (Git $Repo @("rev-parse", "--abbrev-ref", "HEAD")).out.Trim()
  if ([string]::IsNullOrWhiteSpace($ramaActual) -or $ramaActual -eq "HEAD") { $ramaActual = $Brama }
  Git $Repo @("fetch", $Remoto, "--quiet") | Out-Null
  if ($ramaActual -eq $BramaBus) {
    $pull = Git $Repo @("pull", "--rebase", "--quiet", $Remoto, $ramaActual)
  } else {
    $pull = Git $Repo @("merge", "--ff-only", "--quiet", "$Remoto/$ramaActual")
  }
  if ($pull.code -ne 0) {
    $conflicto = $true
    $pista = if (-not $limpio) { " (árbol sucio: commiteá a mano, el deploy está bloqueado)" } else { "" }
    Log "sin fast-forward en ${ramaActual}: no se rebasea ni se fuerza ($($pull.out))$pista"
  }

  Log "TRACE_B pull code=$($pull.code)";
  $status = Git $Repo @("status", "--porcelain")
  if ($status.out.Trim().Length -gt 0) {
    $limpio = $false
    Push-Location (Join-Path $Repo "motoshop-app\api")
    $out = & uv run pytest tests/ -q -k bank 2>&1
    $codigo = $LASTEXITCODE
    Pop-Location
    $suite = ($out | Select-Object -Last 1)
    # El guardián YA NO commitea: un cambio sin commitear es del humano. Antes
    # hacía add -A + commit "wip(banco)" y eso terminó metiendo en main dos
    # commits con mensaje falso que contenían el fix del ImportError (27/10).
    $archivos = (($status.out -split "`n") | Where-Object { $_.Trim() } | Select-Object -First 5) -join "; "
    Log "cambios sin commitear (suite: $suite): NO se commitea, revisar a mano: $archivos"
    $limpio = $false
  }

  Log "TRACE_C api start";
  $api = Estado-Api;
  Log "TRACE_D api=$api"
  if (-not $api) {
    Log "API sin health: $(Evidencia-Api)"
    $arranqueVbs = Join-Path $Repo "infra\start_api.vbs"
    $tareaApi = "MotoShopBackendSvc"
    # Un solo dueno: la TAREA. Lanzar un uvicorn propio pelea por el puerto con
    # el que el Programador relanza por RestartOnFailure, y quema el presupuesto
    # de reintentos. Aca se reinicia la tarea, no el proceso.
    for ($intento = 1; $intento -le 2; $intento++) {
      $estadoTarea = try { (Get-ScheduledTask -TaskName $tareaApi -ErrorAction Stop).State } catch { "?" }
      if ($estadoTarea -eq "Running") {
        # Tarea viva pero sin health = colgada (caso ProDesk: IgnoreNew no la
        # reinicia porque el proceso nunca termina). End la mata con su arbol.
        Log "API tarea=$estadoTarea sin health (intento $intento): End + Run"
        schtasks /End /TN $tareaApi | Out-Null
        Start-Sleep -Seconds 3
      }
      Log "API caida: arrancando tarea $tareaApi (intento $intento)"
      schtasks /Run /TN $tareaApi | Out-Null
      # Deadline real: en arranque en frio el import + sync de usuarios tarda
      # ~12 s (medido en logs/api_uvicorn.log) y hasta ~27 s si Supabase esta
      # lento. Matar antes de eso es matar la API que acabamos de arrancar.
      $limite = (Get-Date).AddSeconds(90)
      while ((Get-Date) -lt $limite) {
        Start-Sleep -Seconds 5
        if (Estado-Api) { $api = $true; break }
      }
      Log "API tras intento ${intento}: api=$api ($(Evidencia-Api))"
      if ($api) { break }
    }
    if (-not $api) {
      # Ultimo recurso: matar SOLO PIDs del launcher y arrancar por VBS.
      $colgados = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'api_launcher' } |
        ForEach-Object { $_.ProcessId })
      foreach ($pidColgado in $colgados) { Stop-Process -Id $pidColgado -Force -ErrorAction SilentlyContinue }
      Log "API sin health tras 2 intentos: mate pids=$($colgados -join ',') y arranco por VBS"
      if (Test-Path $arranqueVbs) {
        Start-Process wscript.exe -ArgumentList "//B","//Nologo",$arranqueVbs -WindowStyle Hidden
        Start-Sleep -Seconds 30
        $api = Estado-Api
        Log "API ultimo recurso resultado=$api ($(Evidencia-Api))"
      }
    }
  }

  $tareaDeploy = "MotoShopBackendSvc"

  # Deploy automatico: si el merge trajo un commit nuevo y la API esta sana, se
  # reinicia para que el proceso corra el codigo que hay en disco (MotoShop
  # tenia AutoPull deshabilitada y el guardian solo reiniciaba si la API estaba
  # caida: el codigo podia quedar en disco sin correr).
  try {
    if ($pull.code -eq 0 -and -not $conflicto -and $api) {
      $shaAhora = (Git $Repo @("rev-parse", "--short", "HEAD")).out.Trim()
      $dirSha = Join-Path $Repo "infra\logs"
      if (-not (Test-Path $dirSha)) { New-Item -ItemType Directory -Path $dirSha -Force | Out-Null }
      $archivoSha = Join-Path $dirSha "deployed_sha.txt"
      $shaDesplegado = ""
      if (Test-Path $archivoSha) {
        $shaDesplegado = Get-Content $archivoSha -Raw
        if ($null -eq $shaDesplegado) { $shaDesplegado = "" } else { $shaDesplegado = $shaDesplegado.Trim() }
      }
      if ($shaAhora -and $shaAhora -ne $shaDesplegado) {
        if ([string]::IsNullOrWhiteSpace($shaDesplegado)) {
          Set-Content -Path $archivoSha -Value $shaAhora -NoNewline
          Log "deploy: linea base $shaAhora (sin reinicio)"
        } else {
          Log "deploy: HEAD $shaDesplegado -> $shaAhora, reiniciando la API"
          schtasks /End /TN $tareaDeploy | Out-Null
          Start-Sleep -Seconds 3
          schtasks /Run /TN $tareaDeploy | Out-Null
          $limiteDeploy = (Get-Date).AddSeconds(150)
          $volvio = $false
          while ((Get-Date) -lt $limiteDeploy) {
            Start-Sleep -Seconds 5
            if (Estado-Api) { $volvio = $true; break }
          }
          if ($volvio) {
            Set-Content -Path $archivoSha -Value $shaAhora -NoNewline
            Log "deploy: API arriba con $shaAhora"
          } else {
            Log "deploy: la API no volvio tras reiniciar a $shaAhora (se reintenta)"
          }
          $api = $volvio
        }
      }
    }
  } catch {
    Log "deploy: error al reiniciar ($($_.Exception.Message))"
  }

  Log "TRACE_E presha";
  $sha = (Git $Repo @("rev-parse", "--short", "HEAD")).out.Trim()
  $ultimo = (Git $Repo @("log", "-1", "--format=%h %s")).out.Trim()
  $silencio = Minutos-Sin-Dev

  Log "TRACE_F prebus";
  if (Asegurar-Bus) {
    Log "TRACE_G busok";
    $seq = Siguiente-Seq
    $sello = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmZ")
    $cuerpo = @(
      "FROM: motoshop-guardian",
      "TO: auditor",
      "SEQ: {0:D4}" -f $seq,
      "TIPO: avance",
      "REQUIERE_RESPUESTA: no",
      "REFS: $sha - guardian",
      "",
      "Latido del guardian (el agente de desarrollo puede estar muerto: este mensaje sale igual).",
      "",
      "- SHA: $sha  ($ultimo)",
      "- Arbol limpio: $limpio",
      "- Pull: $(if ($conflicto) { 'CONFLICTO, abortado' } else { 'ok' })",
      "- API /health 200: $api",
      "- Suite bancaria: $(if ($suite) { $suite } else { 'no corrida' })",
      "- Minutos sin mensaje del agente de desarrollo: $silencio"
    )
    $destino = Join-Path $BusWt ("bus\motoshop\outbox\{0:D4}-guardian-{1}.md" -f $seq, $sello)
    Set-Content -Path $destino -Value ($cuerpo -join "`n") -Encoding utf8
    Git $BusWt @("add", "bus") | Out-Null
    Git $BusWt @("commit", "-q", "-m", ("bus(guardian): {0:D4} latido" -f $seq)) | Out-Null
    # El bus es compartido con auditor y otros nodos: si el push choca, rebase
    # y reintento (nunca force-push).
    $p = $null
    foreach ($intento in 1..3) {
      $p = Git $BusWt @("push", "-q", $Remoto, "HEAD:$BramaBus")
      if ($p.code -eq 0) { break }
      Git $BusWt @("pull", "--rebase", "--quiet", $Remoto, $BramaBus) | Out-Null
      Start-Sleep -Seconds 5
    }
    Log "latido SEQ $seq enviado (push code=$($p.code)), silencio dev=${silencio}m"
  } else {
    Log "no pude sincronizar el worktree del bus: latido no enviado"
  }

  # El proceso sigue con el guardian viejo aunque el pull traiga uno nuevo. Si
  # cambio en disco y compila, termina aca: el vigia lo arranca en unos minutos.
  if ((Get-FileHash -LiteralPath $PSCommandPath).Hash -ne $hashPropio -and
      (Get-ScheduledTask -TaskName "MotoShopVigia" -ErrorAction SilentlyContinue)) {
    $erroresNuevo = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($PSCommandPath, [ref]$null, [ref]$erroresNuevo)
    if (@($erroresNuevo).Count -eq 0) {
      Log "guardian: hay version nueva en disco; termino para que el vigia la arranque"
      exit 0
    }
    Log "guardian: la version nueva no compila; sigo con la actual"
  }

  Start-Sleep -Seconds $IntervaloSeg
}
