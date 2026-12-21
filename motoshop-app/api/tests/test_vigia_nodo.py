r"""El vigía levanta al guardián y al túnel cuando nadie más lo hace.

El 2026-12-21 un reinicio de Windows cancelado cerró la API y el guardián de
MasVital; las dos tareas arrancan sólo al iniciar sesión y nada las levantó.

Se corre el script real con las tareas de Windows reemplazadas por dobles: no
registra, arranca ni termina nada en esta máquina.
"""

# ruff: noqa: E501
from __future__ import annotations

import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parents[3] / "infra"
VIGIA = INFRA / "vigia_nodo.ps1"

solo_windows = pytest.mark.skipif(sys.platform != "win32", reason="usa Windows PowerShell")

_ARNES = r"""
$tmp = '@TMP@'
$logG = Join-Path $tmp 'guardian.log'
. '@VIGIA@' -Nodo masvital -SoloFunciones -LogGuardian $logG -LogVigia (Join-Path $tmp 'vigia.log') `
  -ArchivoEstado (Join-Path $tmp 'estado.json') -EsperaSeg 1

$script:tareas = @{}; $script:hechos = @(); $script:web = @{}; $script:rebelde = $false; $script:colgado = $false
function Get-ScheduledTask { param($TaskName, $ErrorAction)
  if (-not $TaskName) { return $script:tareas.Values }
  return $script:tareas[$TaskName] }
function Start-ScheduledTask { param($TaskName, $ErrorAction)
  $script:hechos += "arranca $TaskName"
  if (-not $script:colgado) { $script:tareas[$TaskName].State = 'Running' } }
function Stop-ScheduledTask { param($TaskName, $ErrorAction)
  if ($script:rebelde) { throw 'Acceso denegado' }
  $script:hechos += "termina $TaskName"; $script:tareas[$TaskName].State = 'Ready' }
function Get-CimInstance { param($ClassName, $Filter, $ErrorAction)
  [pscustomobject]@{ ProcessId = 4242; CommandLine = 'powershell.exe -File "C:\x\infra\guardian-bus-masvital.ps1"' }
  [pscustomobject]@{ ProcessId = 5151; CommandLine = 'powershell.exe -File "C:\x\infra\otra-cosa.ps1"' } }
function Stop-Process { param($Id, [switch]$Force, $ErrorAction) $script:hechos += "mata $Id" }
function Get-Service { param($Name, $ErrorAction) $script:servicio }
function Restart-Service { param($Name, [switch]$Force, $ErrorAction) $script:hechos += "servicio $Name" }
function Codigo-Http([string]$Url) {
  foreach ($k in $script:web.Keys) { if ($Url -like "*$k*") { return $script:web[$k] } }
  return 200 }

$salida = [ordered]@{}
function Caso([string]$nombre, [string]$estado, [double]$minutos, [hashtable]$web = @{}, [string]$linea = 'sync: main al dia con origin/main',
              [int]$vueltas = 1, [string]$servicio = '', [switch]$Rebelde, [switch]$Colgado) {
  Remove-Item (Join-Path $tmp '*') -Force -ErrorAction SilentlyContinue
  Set-Content $logG "[x] $linea"; (Get-Item $logG).LastWriteTime = (Get-Date).AddMinutes(-$minutos)
  $script:tareas = @{}
  if ($estado) { $script:tareas['MasVitalBusGuardian'] = [pscustomobject]@{ TaskName = 'MasVitalBusGuardian'; State = $estado; Actions = @() } }
  $script:hechos = @(); $script:web = $web; $script:rebelde = $Rebelde; $script:colgado = $Colgado
  $script:servicio = if ($servicio) { [pscustomobject]@{ Name = $servicio } } else { $null }
  for ($i = 0; $i -lt $vueltas; $i++) { Vuelta | Out-Null }
  $salida[$nombre] = @{ estado = (Get-Content (Join-Path $tmp 'estado.json') -Raw | ConvertFrom-Json); hechos = @($script:hechos) }
}
$caido = @{ 'masvital-local' = 530 }
Caso 'sano' 'Running' 3
Caso 'apagado' 'Ready' 65
Caso 'recien_cerrado' 'Ready' 2
Caso 'congelado' 'Running' 45
Caso 'congelado_sin_permiso' 'Running' 45 -Rebelde
Caso 'no_arranca' 'Ready' 65 -Colgado
Caso 'desactivado' 'Disabled' 65
Caso 'sin_tarea' '' 65
Caso 'tunel_una' 'Running' 3 $caido -servicio 'cloudflared'
Caso 'tunel_dos' 'Running' 3 $caido -servicio 'cloudflared' -vueltas 2
Caso 'tunel_cuatro' 'Running' 3 $caido -servicio 'cloudflared' -vueltas 4
Caso 'tunel_desconocido' 'Running' 3 $caido -vueltas 2
Caso 'sin_internet' 'Running' 3 @{ 'masvital-local' = 0; 'cdn-cgi' = 0 } -servicio 'cloudflared' -vueltas 3
Caso 'api_caida' 'Running' 3 @{ '127.0.0.1' = 0; 'masvital-local' = 502 } -servicio 'cloudflared' -vueltas 3
Caso 'sin_avance' 'Running' 3 -linea 'sin fast-forward en main: no se rebasea'
Caso 'moto_al_dia' 'Running' 3 -linea 'TRACE_B pull code=0'
[Console]::Out.Write(($salida | ConvertTo-Json -Depth 6))
"""


def _powershell(*argumentos: str) -> str:
    hecho = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
        + list(argumentos),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert hecho.returncode == 0, hecho.stderr
    return hecho.stdout


@pytest.fixture(scope="module")
def casos(tmp_path_factory: pytest.TempPathFactory) -> dict:
    datos = tmp_path_factory.mktemp("vigia")
    arnes = tmp_path_factory.mktemp("arnes") / "arnes.ps1"
    texto = _ARNES.replace("@TMP@", str(datos)).replace("@VIGIA@", str(VIGIA))
    arnes.write_text(texto, encoding="ascii")
    return json.loads(_powershell("-File", str(arnes)))


@solo_windows
@pytest.mark.parametrize(
    ("caso", "guardian", "hechos"),
    [
        ("sano", "ok", []),
        # Lo que pasó el 2026-12-21.
        ("apagado", "arrancado", ["arranca MasVitalBusGuardian"]),
        # Alguien lo corre a mano o acaba de cerrarse: arrancar otro daría dos.
        ("recien_cerrado", "ok", []),
        # Lo que pasó el 2026-11-05. Sólo mata al powershell del guardián.
        (
            "congelado",
            "descongelado",
            ["termina MasVitalBusGuardian", "mata 4242", "arranca MasVitalBusGuardian"],
        ),
        ("congelado_sin_permiso", "no_arranca", ["mata 4242"]),
        ("no_arranca", "no_arranca", ["arranca MasVitalBusGuardian"]),
        # Lo apagó una persona a propósito.
        ("desactivado", "desactivado", []),
        ("sin_tarea", "sin_tarea", []),
    ],
)
def test_guardian(casos: dict, caso: str, guardian: str, hechos: list[str]) -> None:
    assert casos[caso]["estado"]["guardian"] == guardian
    assert casos[caso]["hechos"] == hechos


@solo_windows
@pytest.mark.parametrize(
    ("caso", "tunel", "hechos"),
    [
        ("sano", "ok", []),
        ("tunel_una", "fallando", []),
        ("tunel_dos", "reiniciado", ["servicio cloudflared"]),
        # No lo reinicia en cada vuelta: espera 15 minutos.
        ("tunel_cuatro", "fallando", ["servicio cloudflared"]),
        ("tunel_desconocido", "no_reinicia", []),
        ("sin_internet", "sin_internet", []),
        # Con la API caída el que actúa es el guardián.
        ("api_caida", "sin_api", []),
    ],
)
def test_tunel(casos: dict, caso: str, tunel: str, hechos: list[str]) -> None:
    assert casos[caso]["estado"]["tunel"] == tunel
    assert casos[caso]["hechos"] == hechos


@solo_windows
def test_dice_si_el_guardian_no_puede_bajar_versiones(casos: dict) -> None:
    assert casos["sano"]["estado"]["versiones"] == "ok"
    assert casos["moto_al_dia"]["estado"]["versiones"] == "ok"
    assert casos["sin_avance"]["estado"]["versiones"] == "bloqueada"


@solo_windows
@pytest.mark.parametrize("nodo", ["masvital", "motoshop"])
def test_la_tarea_no_depende_de_iniciar_sesion(nodo: str) -> None:
    xml = _powershell("-File", str(INFRA / "asegurar_vigia.ps1"), "-Nodo", nodo, "-SoloMostrar")
    raiz = ET.fromstring(xml.strip().split("?>", 1)[1])
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    disparadores = raiz.find("t:Triggers", ns)
    assert disparadores is not None
    assert [d.tag.split("}")[1] for d in disparadores] == ["TimeTrigger"]
    assert raiz.findtext(".//t:Repetition/t:Interval", namespaces=ns) == "PT5M"
    # Sin Duration, Windows repite para siempre.
    assert raiz.find(".//t:Repetition/t:Duration", ns) is None
    # Una vuelta colgada no bloquea las siguientes.
    assert raiz.findtext(".//t:ExecutionTimeLimit", namespaces=ns) == "PT4M"
    assert f"-Nodo {nodo}" in (raiz.findtext(".//t:Arguments", namespaces=ns) or "")


def test_los_dos_arranques_de_la_api_instalan_el_vigia() -> None:
    masvital = (INFRA / "start_api_masvital.ps1").read_text(encoding="utf-8-sig")
    motoshop = (INFRA / "api_launcher.py").read_text(encoding="utf-8")
    assert "asegurar_vigia.ps1" in masvital and "-Nodo masvital" in masvital
    assert "asegurar_vigia.ps1" in motoshop and '"motoshop"' in motoshop


@pytest.mark.parametrize("nombre", ["vigia_nodo.ps1", "asegurar_vigia.ps1"])
def test_solo_ascii(nombre: str) -> None:
    """PowerShell 5.1 lee un script sin BOM como ANSI y rompe las tildes."""
    (INFRA / nombre).read_bytes().decode("ascii")


def test_health_publica_la_vigilancia(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motoshop_api import main

    falso = tmp_path / "a" / "b" / "c" / "d" / "main.py"
    monkeypatch.setattr(main, "__file__", str(falso))
    assert main._vigilancia() is None

    logs = tmp_path / "infra" / "logs"
    logs.mkdir(parents=True)
    (logs / "vigia_estado.json").write_text(
        json.dumps({"fecha": "2026-12-22T01:00:00Z", "guardian": "ok", "tunel": "ok",
                    "versiones": "ok", "guardian_min": 2}),
        encoding="utf-8",
    )
    estado = main._vigilancia()
    assert estado is not None and estado.guardian == "ok"

    (logs / "vigia_estado.json").write_text("{a medias", encoding="utf-8")
    assert main._vigilancia() is None
