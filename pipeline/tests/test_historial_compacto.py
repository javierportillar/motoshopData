"""El historial de corridas se publica compacto, una vez y no en cada captura.

La captura corre cada 2 min y subía ~60 MB dos veces por ciclo (2026-12-22).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import duckdb
import pytest

from scripts import capture_new_sales as captura
from scripts import pipeline_runs_db as historial
from scripts import upload_duckdb_to_r2 as subida

NOMBRE = "motoshop_pipeline_runs.duckdb"


class _S3Falso:
    def __init__(self) -> None:
        self.subidas: list[tuple[str, int]] = []
        self.sin_internet = False

    def upload_file(self, local: str, _bucket: str, clave: str) -> None:
        if self.sin_internet:
            raise ConnectionError("sin internet")
        self.subidas.append((clave, os.path.getsize(local)))


@pytest.fixture
def s3(tmp_path: Path, monkeypatch) -> _S3Falso:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("UPLOAD_PIPELINE_ONLY", raising=False)
    falso = _S3Falso()
    monkeypatch.setattr(subida, "R2_KEY", "clave")
    monkeypatch.setattr(subida, "R2_SECRET", "secreto")
    monkeypatch.setattr(subida, "TENANT", "motoshop")
    monkeypatch.setattr(captura, "TENANT", "motoshop")
    monkeypatch.setattr(subida, "cliente_r2", lambda: falso)
    return falso


def _corridas(path: Path) -> list[tuple]:
    con = duckdb.connect(str(path), read_only=True)
    try:
        return con.execute(
            "SELECT id, pipeline_name, status, error_message FROM app_pipeline_runs ORDER BY id"
        ).fetchall()
    finally:
        con.close()


def _registrar(estado: str = "success", motivo: str | None = None) -> int:
    corrida = historial.start_stats_run("capture_new_sales")
    historial.complete_stats_run(corrida, estado, error_message=motivo)
    return corrida


def test_la_copia_trae_todo_y_pesa_mucho_menos(s3, tmp_path: Path) -> None:
    _registrar()
    con = historial.get_conn()
    con.execute(
        "INSERT INTO app_pipeline_runs (id, pipeline_name, started_at, status, triggered_by) "
        "SELECT i, 'capture_new_sales', NOW(), 'success', 'scheduled' FROM range(2, 40001) t(i)"
    )
    con.close()
    historial.start_step(1, 1, "run_all")
    _registrar("failed", "IOException: ocupado")
    antes = _corridas(historial.DB_PATH)

    copia = historial.preparar_publicacion("motoshop")

    assert copia.name == NOMBRE
    assert _corridas(copia) == antes == _corridas(historial.DB_PATH)
    con = duckdb.connect(str(copia), read_only=True)
    assert con.execute("SELECT id, run_id FROM app_pipeline_steps").fetchall() == [(1, 1)]
    con.close()
    assert copia.stat().st_size < historial.DB_PATH.stat().st_size / 2
    assert not list(tmp_path.rglob("*.tmp*"))


def test_la_api_de_la_misma_pc_recibe_la_copia(s3, tmp_path: Path) -> None:
    de_la_api = tmp_path / "motoshop-app" / "api" / "out"
    de_la_api.mkdir(parents=True)
    (de_la_api / NOMBRE).write_bytes(b"copia vieja")
    _registrar()

    historial.preparar_publicacion("motoshop")

    assert len(_corridas(de_la_api / NOMBRE)) == 1


@pytest.mark.skipif(os.name != "nt", reason="sólo Windows impide reemplazar un archivo abierto")
def test_espera_si_estan_leyendo_la_copia(s3, monkeypatch) -> None:
    _registrar()
    copia = historial.preparar_publicacion("motoshop")
    lector = subprocess.Popen(
        [sys.executable, "-c", "import sys; f=open(sys.argv[1],'rb'); print('si', flush=True); sys.stdin.read()", str(copia)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert lector.stdout.readline().strip() == "si"
    pausas: list[float] = []

    def esperar(segundos: float) -> None:
        pausas.append(segundos)
        if len(pausas) == 2:
            lector.communicate(timeout=30)

    monkeypatch.setattr(historial.time, "sleep", esperar)
    _registrar()
    historial.preparar_publicacion("motoshop")

    assert len(pausas) == 2
    assert len(_corridas(copia)) == 2


def test_se_sube_una_sola_vez_y_con_el_nombre_que_lee_la_app(s3) -> None:
    _registrar()

    subida.subir_historial(s3)

    assert [clave for clave, _ in s3.subidas] == [NOMBRE]


def test_si_no_se_puede_compactar_sube_el_original(s3, monkeypatch) -> None:
    _registrar()

    def falla(_tenant: str) -> Path:
        raise duckdb.IOException("ocupado")

    monkeypatch.setattr(historial, "preparar_publicacion", falla)
    subida.subir_historial(s3)

    assert s3.subidas == [(NOMBRE, historial.DB_PATH.stat().st_size)]


def test_sin_ventas_sube_cada_10_minutos_pero_la_pc_queda_al_dia(s3) -> None:
    for _ in range(5):
        _registrar()
        captura._publicar_historial()
    assert len(s3.subidas) == 1
    assert len(_corridas(Path("out") / NOMBRE)) == 5

    hace_once_minutos = time.time() - 11 * 60
    os.utime(captura.MARCA_HISTORIAL, (hace_once_minutos, hace_once_minutos))
    captura._publicar_historial()
    assert len(s3.subidas) == 2


def test_una_falla_se_sube_sin_esperar(s3) -> None:
    _registrar()
    captura._publicar_historial()
    _registrar("failed", "IOException: ocupado")
    captura._publicar_historial(subir_ya=True)

    assert len(s3.subidas) == 2


def test_un_corte_de_internet_no_rompe_y_se_reintenta(s3) -> None:
    _registrar()
    s3.sin_internet = True
    captura._publicar_historial()
    assert not captura.MARCA_HISTORIAL.exists()

    s3.sin_internet = False
    captura._publicar_historial()
    assert len(s3.subidas) == 1


def _envios() -> list[tuple]:
    con = duckdb.connect(str(Path("out") / NOMBRE), read_only=True)
    try:
        return con.execute(
            "SELECT run_id, status, log_excerpt, error_message FROM app_pipeline_steps "
            "WHERE step_name = ? ORDER BY id",
            [historial.PASO_ENVIO],
        ).fetchall()
    finally:
        con.close()


def test_el_historial_que_se_sube_ya_dice_cuando_salieron_los_datos(s3, monkeypatch) -> None:
    corrida = _registrar()
    ventas = Path("ventas.duckdb")
    ventas.write_bytes(b"x" * 1024)
    monkeypatch.setattr(subida, "DB_PATH", ventas)
    monkeypatch.setattr(subida, "_construir_artefacto_chico", lambda: ventas)

    subida.main(solo_artefacto=True, run_id=corrida)

    assert [clave for clave, _ in s3.subidas] == ["motoshop_metrics.duckdb", NOMBRE]
    assert _envios() == [(corrida, "success", "motoshop_metrics.duckdb (0.0 MB)", None)]


def test_un_envio_que_falla_queda_anotado_y_la_corrida_se_puede_cerrar(s3, monkeypatch) -> None:
    corrida = historial.start_stats_run("run_all")
    ventas = Path("ventas.duckdb")
    ventas.write_bytes(b"x")
    monkeypatch.setattr(subida, "DB_PATH", ventas)
    monkeypatch.setattr(subida, "_construir_artefacto_chico", lambda: ventas)
    s3.sin_internet = True

    with pytest.raises(ConnectionError):
        subida.main()
    historial.complete_stats_run(corrida, "failed", error_message="sin internet")
    historial.preparar_publicacion("motoshop")

    assert _envios() == [(corrida, "failed", None, "ConnectionError: sin internet")]
    assert _corridas(Path("out") / NOMBRE)[0][2] == "failed"


def test_el_registro_viejo_de_una_carga_exitosa_no_se_publica(s3) -> None:
    corrida = _registrar()
    con = historial.get_conn()
    for i, (dias, estado) in enumerate([(20, "success"), (20, "failed"), (1, "success"), (0, "success")], 1):
        con.execute(
            "INSERT INTO app_pipeline_steps (id, run_id, step_order, step_name, started_at, status, log_excerpt) "
            "VALUES (?, ?, 1, 'run_all', NOW()::TIMESTAMP - INTERVAL (?) DAY, ?, 'registro')",
            [i, corrida, dias, estado],
        )
    con.close()

    copia = historial.preparar_publicacion("motoshop")

    con = duckdb.connect(str(copia), read_only=True)
    publicado = con.execute("SELECT log_excerpt FROM app_pipeline_steps ORDER BY id").fetchall()
    con.close()
    assert publicado == [(None,), ("registro",), ("registro",), ("registro",)]
