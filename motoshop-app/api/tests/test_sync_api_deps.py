"""Sincronización de dependencias del .venv en cada arranque de la API.

`infra/sync_api_deps.py` es lo que hace que una dependencia nueva del repo
(p. ej. `patchright` para el scraper bancario) llegue a las dos PC con el
despliegue normal, sin pasos a mano.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

RAIZ = Path(__file__).resolve().parents[3]

PYPROJECT = """
[project]
name = "x"
dependencies = ["fastapi>=0.115", "duckdb>=1.0"]

[project.optional-dependencies]
dev = ["pytest>=8"]
bank = ["playwright>=1.47", "patchright==1.64.4"]
"""


@pytest.fixture
def sync() -> ModuleType:
    ruta = RAIZ / "infra" / "sync_api_deps.py"
    spec = importlib.util.spec_from_file_location("sync_api_deps", ruta)
    assert spec and spec.loader
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


@pytest.fixture
def api(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    return tmp_path, python


class _Corridas:
    def __init__(self, fallan: tuple[str, ...] = ()) -> None:
        self.cmds: list[list[str]] = []
        self.fallan = fallan

    def __call__(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.cmds.append(list(cmd))
        codigo = 1 if any(f in " ".join(cmd) for f in self.fallan) else 0
        return subprocess.CompletedProcess(cmd, codigo, stdout="", stderr="error simulado")


def test_requisitos_son_nucleo_mas_extra_bank_sin_dev(
    sync: ModuleType, api: tuple[Path, Path]
) -> None:
    raiz, _ = api
    reqs = sync.requisitos(raiz / "pyproject.toml")
    assert reqs == ["fastapi>=0.115", "duckdb>=1.0", "playwright>=1.47", "patchright==1.64.4"]


def test_instala_con_uv_en_el_venv_y_deja_marcador(
    sync: ModuleType, api: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    raiz, python = api
    corridas = _Corridas()
    monkeypatch.setattr(sync.shutil, "which", lambda _n: "C:/uv/uv.exe")
    monkeypatch.setattr(sync.subprocess, "run", corridas)

    assert sync.sincronizar(api_dir=raiz, python=python) is True

    assert corridas.cmds == [
        [
            "C:/uv/uv.exe", "pip", "install", "--python", str(python),
            "fastapi>=0.115", "duckdb>=1.0", "playwright>=1.47", "patchright==1.64.4",
        ]
    ]
    marcador = python.parent.parent / sync.MARCADOR
    assert marcador.read_text(encoding="ascii") == sync.huella(raiz / "pyproject.toml")


def test_con_pyproject_sin_cambios_no_instala_nada(
    sync: ModuleType, api: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    raiz, python = api
    (python.parent.parent / sync.MARCADOR).write_text(
        sync.huella(raiz / "pyproject.toml"), encoding="ascii"
    )
    corridas = _Corridas()
    monkeypatch.setattr(sync.subprocess, "run", corridas)

    assert sync.sincronizar(api_dir=raiz, python=python) is True
    assert corridas.cmds == []


def test_si_cambia_pyproject_vuelve_a_instalar(
    sync: ModuleType, api: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    raiz, python = api
    (python.parent.parent / sync.MARCADOR).write_text("hash-viejo", encoding="ascii")
    corridas = _Corridas()
    monkeypatch.setattr(sync.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(sync.subprocess, "run", corridas)

    assert sync.sincronizar(api_dir=raiz, python=python) is True
    assert len(corridas.cmds) == 1


def test_sin_uv_usa_el_pip_del_venv_y_lo_crea_si_falta(
    sync: ModuleType, api: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    raiz, python = api
    corridas = _Corridas(fallan=("-m pip --version",))
    monkeypatch.setattr(sync.shutil, "which", lambda _n: None)
    monkeypatch.setattr(sync.subprocess, "run", corridas)

    assert sync.sincronizar(api_dir=raiz, python=python) is True

    assert [c[1:3] for c in corridas.cmds] == [
        ["-m", "pip"],
        ["-m", "ensurepip"],
        ["-m", "pip"],
    ]
    assert corridas.cmds[0][0] == str(python), "nunca el pip del PATH"
    assert corridas.cmds[-1][3] == "install"


def test_si_la_instalacion_falla_no_deja_marcador_y_se_reintenta(
    sync: ModuleType, api: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    raiz, python = api
    monkeypatch.setattr(sync.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(sync.subprocess, "run", _Corridas(fallan=("install",)))

    assert sync.sincronizar(api_dir=raiz, python=python) is False
    assert not (python.parent.parent / sync.MARCADOR).exists()


def test_nunca_lanza_aunque_el_comando_reviente(
    sync: ModuleType, api: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    raiz, python = api

    def _revienta(*_a: object, **_k: object) -> None:
        raise subprocess.TimeoutExpired(cmd="uv", timeout=1)

    monkeypatch.setattr(sync.shutil, "which", lambda _n: "uv")
    monkeypatch.setattr(sync.subprocess, "run", _revienta)

    assert sync.sincronizar(api_dir=raiz, python=python) is False


def test_sin_venv_no_hace_nada(sync: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    assert sync.sincronizar(api_dir=tmp_path, python=tmp_path / "no" / "python.exe") is False


def test_el_pyproject_real_tiene_el_extra_bank(sync: ModuleType) -> None:
    reqs = sync.requisitos(RAIZ / "motoshop-app" / "api" / "pyproject.toml")
    assert any(r.startswith("playwright") for r in reqs)
