"""La captura espera si otro proceso tiene el DuckDB, y deja escrito por qué falló."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from scripts import capture_new_sales as captura
from scripts import pipeline_runs_db

_LEER = """
import duckdb, sys
con = duckdb.connect(sys.argv[1], read_only=True)
con.execute("SELECT 1").fetchall()
print("leyendo", flush=True)
sys.stdin.read()
"""


def test_reintenta_hasta_que_sueltan_el_archivo(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "motoshop_gold.duckdb"
    duckdb.connect(str(path)).close()
    lector = subprocess.Popen(
        [sys.executable, "-c", _LEER, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert lector.stdout.readline().strip() == "leyendo"
    pausas: list[float] = []

    def esperar(segundos: float) -> None:
        pausas.append(segundos)
        if len(pausas) == 2:
            lector.communicate(timeout=30)

    monkeypatch.setattr(captura.time, "sleep", esperar)
    con = captura._abrir_para_escribir(path)
    con.execute("CREATE TABLE t (a INT)")
    con.close()
    assert pausas == [1, 2]


def test_una_corrida_fallida_guarda_el_motivo(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MYSQL_DATABASE", raising=False)
    gold = tmp_path / "motoshop_gold.duckdb"
    duckdb.connect(str(gold)).close()
    monkeypatch.setattr(captura, "DB_PATH", gold)
    publicado: list[dict] = []
    monkeypatch.setattr(captura, "_publicar_historial", lambda **kw: publicado.append(kw))

    def ocupado(_path: Path) -> None:
        raise duckdb.IOException("IO Error: Cannot open file: en uso por otro proceso")

    monkeypatch.setattr(captura, "_abrir_para_escribir", ocupado)
    with pytest.raises(duckdb.IOException):
        captura.main()

    con = duckdb.connect(str(pipeline_runs_db.DB_PATH), read_only=True)
    corridas = con.execute("SELECT status, error_message FROM app_pipeline_runs").fetchall()
    con.close()
    assert corridas == [
        ("failed", "IOException: IO Error: Cannot open file: en uso por otro proceso")
    ]
    # Una falla se publica ya, sin esperar los 10 minutos.
    assert publicado == [{"subir_ya": True}]
