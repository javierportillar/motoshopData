"""Deja el .venv de la API con las dependencias que declara pyproject.toml.

Corre en cada arranque de la API, en las dos PC:

- MotoShop: ``api_launcher.py`` (tarea MotoShopBackendSvc y ``start_api.ps1``).
- MasVital: ``start_api_masvital.ps1`` (tarea MasVitalBackendService).

Así una dependencia nueva del repo llega a cada nodo con el despliegue normal,
sin pasos a mano. Caso que lo motivó: el motor ``patchright`` del scraper
bancario (extra ``bank``). El auto-pull corría el ``pip`` del PATH, que no es el
del .venv, y el guardián de MasVital no instalaba nada.

Reglas:

- Sólo actúa cuando cambia pyproject.toml: guarda su hash en el .venv.
- Instala las dependencias (núcleo + extra ``bank``), no el proyecto: la API
  corre con ``src`` en el path, no como paquete instalado. No actualiza lo que ya
  cumple la versión pedida.
- Usa ``uv`` si está en el PATH; si no, el pip del .venv (con ensurepip si falta).
- Nunca impide el arranque: si falla, lo registra y se reintenta en el próximo.

Uso manual: ``<api>\\.venv\\Scripts\\python.exe infra\\sync_api_deps.py``.
Log: ``logs\\deps_sync.log``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

INFRA = Path(__file__).resolve().parent
PROJECT = INFRA.parent
API_DIR = PROJECT / "motoshop-app" / "api"
LOG_FILE = PROJECT / "logs" / "deps_sync.log"

EXTRAS: tuple[str, ...] = ("bank",)
MARCADOR = ".motoshop-deps.sha256"
#: Tope por comando. Corto a propósito: el guardián de MasVital espera 150 s a
#: que la API vuelva después de un despliegue.
TIEMPO_MAX_S = 120
ENV_OMITIR = "MOTOSHOP_SKIP_DEPS_SYNC"
_SIN_VENTANA = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def python_del_venv(api_dir: Path = API_DIR) -> Path:
    """El intérprete del .venv de la API (no el que corre este script)."""
    if os.name == "nt":
        return api_dir / ".venv" / "Scripts" / "python.exe"
    return api_dir / ".venv" / "bin" / "python"


def requisitos(pyproject: Path, extras: Sequence[str] = EXTRAS) -> list[str]:
    """Dependencias del núcleo más las de `extras`, tal como las declara pyproject."""
    datos = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    proyecto = datos.get("project", {})
    reqs = list(proyecto.get("dependencies", []))
    opcionales = proyecto.get("optional-dependencies", {})
    for extra in extras:
        reqs.extend(opcionales.get(extra, []))
    return reqs


def huella(pyproject: Path) -> str:
    return hashlib.sha256(pyproject.read_bytes()).hexdigest()


def _correr(
    cmd: Sequence[str], cwd: Path, log: logging.Logger, *, sondeo: bool = False
) -> bool:
    try:
        resultado = subprocess.run(
            list(cmd),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIEMPO_MAX_S,
            creationflags=_SIN_VENTANA,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.error("deps: no se pudo correr %s: %s", Path(cmd[0]).name, exc)
        return False
    if resultado.returncode != 0:
        cola = ((resultado.stdout or "") + (resultado.stderr or "")).strip()[-1500:]
        nivel = logging.INFO if sondeo else logging.ERROR
        log.log(nivel, "deps: %s salió con %s: %s", Path(cmd[0]).name, resultado.returncode, cola)
        return False
    return True


def comando_instalar(
    python: Path, reqs: Sequence[str], cwd: Path, log: logging.Logger
) -> list[str] | None:
    """Comando de instalación: uv si está, si no el pip del .venv."""
    uv = shutil.which("uv")
    if uv:
        return [uv, "pip", "install", "--python", str(python), *reqs]
    if not _correr([str(python), "-m", "pip", "--version"], cwd, log, sondeo=True):
        log.info("deps: el .venv no tiene pip; se instala con ensurepip")
        if not _correr([str(python), "-m", "ensurepip", "--upgrade"], cwd, log):
            return None
    return [str(python), "-m", "pip", "install", "--disable-pip-version-check", *reqs]


def sincronizar(
    api_dir: Path = API_DIR,
    python: Path | None = None,
    log: logging.Logger | None = None,
) -> bool:
    """Instala lo que falte si pyproject.toml cambió. Devuelve si quedó al día."""
    log = log or logging.getLogger("deps")
    try:
        if os.environ.get(ENV_OMITIR, "").strip() == "1":
            log.info("deps: %s=1, no se sincroniza", ENV_OMITIR)
            return True
        python = python or python_del_venv(api_dir)
        pyproject = api_dir / "pyproject.toml"
        if not python.is_file() or not pyproject.is_file():
            log.warning("deps: falta %s o %s; no se sincroniza", python, pyproject)
            return False
        marcador = python.parent.parent / MARCADOR
        actual = huella(pyproject)
        instalado = ""
        if marcador.is_file():
            instalado = marcador.read_text(encoding="ascii", errors="ignore").strip()
        if instalado == actual:
            return True
        reqs = requisitos(pyproject)
        cmd = comando_instalar(python, reqs, api_dir, log)
        if cmd is None:
            return False
        log.info("deps: instalando %d dependencias en %s", len(reqs), python.parent.parent)
        if not _correr(cmd, api_dir, log):
            return False
        marcador.write_text(actual, encoding="ascii")
        log.info("deps: .venv al día con pyproject.toml (%s)", actual[:12])
        return True
    except Exception:
        log.exception("deps: error inesperado; la API arranca igual")
        return False


def main() -> int:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=LOG_FILE,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    sincronizar()
    # Siempre 0: el arranque de la API no depende de esto.
    return 0


if __name__ == "__main__":
    sys.exit(main())
