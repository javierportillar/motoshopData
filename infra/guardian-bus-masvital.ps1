<#
  guardian-bus.ps1 -- perro guardian del nodo MasVital (adaptado de bus/tools/guardian.ps1).
  Corre cada 5 minutos. No decide nada de negocio: mantiene el nodo vivo y reporta
  por el bus aunque el agente de desarrollo este muerto.

  Cada vuelta:
    1. git pull --rebase de la rama de trabajo (aborta y reporta si hay conflicto).
    2. Cambios sin commitear: los reporta, pero no ejecuta pruebas pesadas en
       la PC de caja ni commitea cambios del árbol de trabajo.
    3. /health de la API. Si no responde, arranca la tarea MasVitalBackendService.
    4. Latido al bus (FROM: masvital-guardian) con SHA, arbol, pull, API y suite.

  No hace: force-push, rebase de commits pusheados, apply de conciliaciones, cambios de
  cuenta/tarea/autologon, ni levanta un segundo agente.

  Ojo (PowerShell 5.1): NO envolver llamadas a git en una funcion que devuelva valor.
  `& git ...` capturado dentro de una funcion cuelga el proceso sin salida (probado dos
  veces: pull y status). Por eso todo git va suelto y con `git -C`, y $LASTEXITCODE se
  lee en la linea siguiente.
#>
param(
  [string]$Nodo     = "masvital",
  [string]$Repo     = "C:\Users\ProDesk\Documents\javdevmasv\motoshopData",
  [string]$BusWt    = "C:\Users\ProDesk\Documents\javdevmasv\bus-wt",
  # Rama vieja de una feature: ya NO se usa para sincronizar. Se conserva el
  # parametro por compatibilidad; el guardián trabaja sobre la rama actual.
  [string]$Brama    = "main",
  [string]$BramaBus = "bus/banco-handoff",
  [string]$Remoto   = "origin",
  [string]$TareaApi = "MasVitalBackendService",
  [string]$Health   = "http://127.0.0.1:8000/health",
  [int]$IntervaloSeg = 300,
  [int]$SilencioMin  = 15,
  [int]$MinutosColgado = 6
)

$ErrorActionPreference = "Continue"
$log = Join-Path $env:TEMP "guardian-banco.log"

# ── Red: ningún git puede quedarse colgado ────────────────────────────────
# Un `git push` sin límite, lanzado en el primer ciclo después del boot (cuando
# la red todavía no está lista), se quedó 5 h esperando y congeló el bucle: como
# el ciclo es secuencial, no volvió a sincronizar ni desplegó (MasVital,
# 2026-11-05; misma firma el 4/11). Estas variables hacen que git aborte cuando
# no mueve datos durante 30 s.
$env:GIT_TERMINAL_PROMPT = "0"
$env:GIT_HTTP_LOW_SPEED_LIMIT = "1000"
$env:GIT_HTTP_LOW_SPEED_TIME = "30"


function Log([string]$m) {
  $linea = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m
  Add-Content -Path $log -Value $linea -Encoding utf8
}

function Estado-Api {
  try {
    $r = Invoke-WebRequest -Uri $Health -UseBasicParsing -TimeoutSec 8
    return ($r.StatusCode -eq 200)
  } catch { return $false }
}

function Test-SintaxisPython {
  # No desplegar un API que no compila: un `else` sin cuerpo tumbo el nodo
  # el 2026-12-11. Se valida con el mismo interprete del servicio.
  $python = Join-Path $Repo "motoshop-app\api\.venv\Scripts\python.exe"
  $src = Join-Path $Repo "motoshop-app\api\src"
  if (-not (Test-Path -LiteralPath $python)) {
    Log "deploy: no encuentro el Python del API en $python"
    return $false
  }
  if (-not (Test-Path -LiteralPath $src)) {
    Log "deploy: no encuentro el codigo del API en $src"
    return $false
  }
  $verificador = @'
import pathlib
import sys

raiz = pathlib.Path(sys.argv[1])
malos = 0
for ruta in raiz.rglob('*.py'):
    try:
        compile(ruta.read_text(encoding='utf-8-sig'), str(ruta), 'exec')
    except (SyntaxError, ValueError) as exc:
        malos = 1
        print(f'{ruta}: {exc}')
    except Exception as exc:
        malos = 1
        print(f'{ruta}: {type(exc).__name__}: {exc}')
raise SystemExit(malos)
'@
  $checker = Join-Path $env:TEMP "guardian-syntax-check-$PID.py"
  try {
    $utf8SinBom = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($checker, $verificador, $utf8SinBom)
  } catch {
    Log "deploy: no pude escribir el validador temporal: $($_.Exception.Message)"
    return $false
  }
  $outFile = Join-Path $env:TEMP "guardian-syntax-check-$PID.out"
  $errFile = Join-Path $env:TEMP "guardian-syntax-check-$PID.err"
  $codigo = 1
  $intentos = 0
  while ($intentos -lt 2) {
    $intentos++
    Remove-Item -LiteralPath $outFile, $errFile -Force -ErrorAction SilentlyContinue
    $salida = @()
    try {
      $proc = Start-Process -FilePath $python -ArgumentList @($checker, $src) -NoNewWindow -Wait -PassThru -RedirectStandardOutput $outFile -RedirectStandardError $errFile
      $codigo = $proc.ExitCode
    } catch {
      $codigo = 1
      $salida += "Start-Process: $($_.Exception.Message)"
    }
    if (Test-Path -LiteralPath $outFile) { $salida += Get-Content -LiteralPath $outFile }
    if (Test-Path -LiteralPath $errFile) { $salida += Get-Content -LiteralPath $errFile }
    if ($codigo -eq 0) { break }
    if ($intentos -lt 2) { Start-Sleep -Seconds 3 }
  }
  Remove-Item -LiteralPath $checker, $outFile, $errFile -Force -ErrorAction SilentlyContinue
  if ($codigo -ne 0) {
    $detalle = "sin salida (python=$python, checker=$checker, src=$src)"
    if ($salida) {
      $detalle = ($salida | Select-Object -Last 8) -join " | "
    }
    Log "deploy: validacion de sintaxis fallo (code=$codigo, intentos=$intentos): $detalle"
    return $false
  }
  return $true
}

function Asegurar-Bus {
  if (-not (Test-Path $BusWt)) {
    & git -C $Repo worktree add $BusWt -B bus-wt "$Remoto/$BramaBus" | Out-Null
  }
  & git -C $BusWt fetch $Remoto --quiet | Out-Null
  & git -C $BusWt pull --rebase --quiet $Remoto $BramaBus | Out-Null
  return ($LASTEXITCODE -eq 0)
}

function Siguiente-Seq {
  $max = 0
  foreach ($carpeta in @("inbox", "outbox")) {
    $ruta = Join-Path $BusWt "bus\$Nodo\$carpeta"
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
  $ultimo = Get-ChildItem (Join-Path $BusWt "bus\$Nodo\outbox") -Filter "*-$Nodo-*.md" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if (-not $ultimo) { return 9999 }
  return [int]((Get-Date) - $ultimo.LastWriteTime).TotalMinutes
}

$hashPropio = (Get-FileHash -LiteralPath $PSCommandPath).Hash
Log "guardian arriba: nodo=$Nodo repo=$Repo cada ${IntervaloSeg}s"

# Esperar a que GitHub sea alcanzable antes del primer ciclo. Sin esto, el
# primer push/pull tras el arranque se lanza con la red a medio levantar.
$limiteRed = (Get-Date).AddMinutes(3)
while ((Get-Date) -lt $limiteRed) {
  & git -C $Repo ls-remote --heads $Remoto $Brama *> $null
  if ($LASTEXITCODE -eq 0) { Log "red OK: $Remoto/$Brama alcanzable"; break }
  Log "red no lista para git ($Remoto); reintento en 30 s"
  Start-Sleep -Seconds 30
}

while ($true) {
  $sha = ""; $limpio = $true; $api = $false; $suite = ""; $conflicto = $false
  $ramaActual = (& git -C $Repo rev-parse --abbrev-ref HEAD).Trim()
  if ([string]::IsNullOrWhiteSpace($ramaActual) -or $ramaActual -eq "HEAD") { $ramaActual = $Brama }

  $status = (& git -C $Repo status --porcelain) -join "`n"
  if ($status.Trim().Length -gt 0) {
    $limpio = $false
    $suite = "omitida: pruebas se ejecutan fuera de la PC de caja"
    # Ejecutar pytest cada cinco minutos sobre el mismo host del scraper
    # provoca picos de CPU/IO y contamina logs de producción. La suite corre
    # en desarrollo/CI; el guardián sólo reporta el árbol sucio.
    $archivos = ($status -split "`n" | Where-Object { $_.Trim() } | Select-Object -First 5) -join "; "
    Log "cambios sin commitear ($suite): revisar fuera de la PC de caja: $archivos"
  }

  # El pull va DESPUES del rescate: con el arbol sucio `pull --rebase` se niega (128).
  #
  # La sincronizacion es sobre la RAMA ACTUAL, no sobre un parametro fijo. El
  # guardián apuntaba a `feat/banco-transfer-25-tenant-config`, una rama que dejó
  # de moverse: `main` avanzaba y el nodo quedaba clavado (verificado el
  # 2026-10-27: HEAD b78fc63 con origin/main en f76fb79).
  & git -C $Repo fetch $Remoto --quiet | Out-Null
  & git -C $Repo merge --ff-only --quiet "$Remoto/$ramaActual" | Out-Null
  if ($LASTEXITCODE -ne 0) {
    $conflicto = $true
    $pista = if (-not $limpio) { " (árbol sucio: commiteá a mano, el deploy está bloqueado)" } else { "" }
    Log "sin fast-forward en ${ramaActual}: no se rebasea ni se fuerza (code=$LASTEXITCODE)$pista"
  } else {
    Log "sync: ${ramaActual} al dia con $Remoto/${ramaActual}"
  }

  $api = Estado-Api
  if (-not $api) {
    # Si la tarea figura "Running" pero el puerto no escucha, el arranque quedo colgado
    # (tipico justo despues de un reinicio: la red no esta lista y una descarga se cuelga).
    # `schtasks /Run` no hace nada en ese caso (IgnoreNew), asi que hay que matar y volver a entrar.
    $tarea = Get-ScheduledTask -TaskName $TareaApi -ErrorAction SilentlyContinue
    if ($tarea -and $tarea.State -eq "Running") {
      $info = Get-ScheduledTaskInfo -TaskName $TareaApi -ErrorAction SilentlyContinue
      $minutos = if ($info -and $info.LastRunTime) { [int]((Get-Date) - $info.LastRunTime).TotalMinutes } else { 0 }
      if ($minutos -gt $MinutosColgado) {
        # La API corre con pythonw.exe bien callado, asi que hay que buscarla por
        # la linea de comandos, no por el nombre del proceso: el lanzador viejo
        # (run_api) y el actual (uvicorn) usan interpretes distintos.
        $colgados = Get-CimInstance Win32_Process |
          Where-Object {
            $_.CommandLine -and
            $_.Name -match '^pythonw?\.exe$' -and
            $_.CommandLine -match 'run_api|uvicorn|motoshop_api'
          }
        foreach ($p in $colgados) {
          Get-CimInstance Win32_Process -Filter "ParentProcessId=$($p.ProcessId)" -ErrorAction SilentlyContinue |
            ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
          Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
        Log "API sin puerto hace ${minutos}m con la tarea Running: mate $($colgados.Count) proceso(s) y reinicio"
        Start-Sleep -Seconds 3
        & schtasks /End /TN $TareaApi | Out-Null
      }
    }
    if (-not (Test-SintaxisPython)) {
      Log "API caida y validacion Python fallo: no se arranca la tarea $TareaApi"
    } else {
      Log "API caida: arrancando la tarea $TareaApi"
      & schtasks /Run /TN $TareaApi | Out-Null
      Start-Sleep -Seconds 25
      $api = Estado-Api
    }
  }


  # Deploy automatico: si el pull trajo un commit nuevo y la API esta sana, se
  # reinicia para que el proceso corra el codigo que hay en disco. Antes el
  # guardian bajaba el codigo y la API seguia con el commit viejo hasta el
  # proximo reinicio (paso el 27/10: 25 min con ed6a4c6 en disco y el proceso
  # de las 08:27).
  try {
    if (-not $conflicto -and $api) {
      $shaAhora = (& git -C $Repo rev-parse --short HEAD).Trim()
      $dirSha = Join-Path $Repo "infra\logs"
      if (-not (Test-Path $dirSha)) { New-Item -ItemType Directory -Path $dirSha -Force | Out-Null }
      $archivoSha = Join-Path $dirSha "deployed_sha.txt"
      $shaDesplegado = ""
      if (Test-Path $archivoSha) {
        $shaDesplegado = Get-Content $archivoSha -Raw
        if ($null -eq $shaDesplegado) { $shaDesplegado = "" } else { $shaDesplegado = $shaDesplegado.Trim() }
      }
      if ($shaAhora -and $shaAhora -ne $shaDesplegado) {
        $sintaxisOk = Test-SintaxisPython
        if (-not $sintaxisOk) {
          Log "deploy: validacion Python fallo en $shaAhora; NO se reinicia (se reintenta)"
        } elseif ([string]::IsNullOrWhiteSpace($shaDesplegado)) {
          # Primera corrida con este control: linea base, sin reiniciar.
          Set-Content -Path $archivoSha -Value $shaAhora -NoNewline
          Log "deploy: linea base $shaAhora (sin reinicio)"
        } else {
          Log "deploy: HEAD $shaDesplegado -> $shaAhora, reiniciando la API"
          & schtasks /End /TN $TareaApi | Out-Null
          Start-Sleep -Seconds 3
          & schtasks /Run /TN $TareaApi | Out-Null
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
            # No se escribe el sha: el proximo ciclo vuelve a intentar.
            Log "deploy: la API no volvio tras reiniciar a $shaAhora (se reintenta)"
          }
          $api = $volvio
        }
      }
    }
  } catch {
    Log "deploy: error al reiniciar ($($_.Exception.Message))"
  }

  $sha = (& git -C $Repo rev-parse --short HEAD).Trim()
  $ultimo = (& git -C $Repo log -1 --format="%h %s").Trim()
  $silencio = Minutos-Sin-Dev

  if (Asegurar-Bus) {
    $seq = Siguiente-Seq
    $sello = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmZ")
    $cuerpo = @(
      "FROM: $Nodo-guardian",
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
    $destino = Join-Path $BusWt ("bus\$Nodo\outbox\{0:D4}-guardian-{1}.md" -f $seq, $sello)
    Set-Content -Path $destino -Value ($cuerpo -join "`n") -Encoding utf8
    & git -C $BusWt add bus | Out-Null
    & git -C $BusWt commit -q -m ("bus(guardian): {0:D4} latido" -f $seq) | Out-Null
    & git -C $BusWt push -q $Remoto "HEAD:refs/heads/$BramaBus" | Out-Null
    Log "latido SEQ $seq enviado (push code=$LASTEXITCODE), silencio dev=${silencio}m"
  } else {
    Log "no pude sincronizar el worktree del bus: latido no enviado"
  }

  # El proceso sigue con el guardian viejo aunque el pull traiga uno nuevo. Si
  # cambio en disco y compila, termina aca: el vigia lo arranca en unos minutos.
  if ((Get-FileHash -LiteralPath $PSCommandPath).Hash -ne $hashPropio -and
      (Get-ScheduledTask -TaskName "MasVitalVigia" -ErrorAction SilentlyContinue)) {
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
