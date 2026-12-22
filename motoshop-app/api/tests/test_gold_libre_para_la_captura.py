"""La captura de ventas escribe el gold mientras la API lo está leyendo.

En la PC de MotoShop (Windows) la API dejaba abierto ``motoshop_gold.duckdb``
desde la primera lectura y la captura, que corre en otro proceso, fallaba hasta
el siguiente reinicio. Los escritores de estas pruebas son procesos de verdad.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
from motoshop_api.metrics import repo_duckdb
from motoshop_api.metrics.repo_duckdb import (
    close_all_shared_connections,
    get_shared_connection,
    publish_duckdb_snapshot,
)

_ESCRIBIR = """
import duckdb, sys
con = duckdb.connect(sys.argv[1])
con.execute("INSERT INTO ventas VALUES (?)", [sys.argv[2]])
con.close()
"""

#: Igual, pero se queda con el archivo abierto hasta que le cierran la entrada.
_ESCRIBIR_DESPACIO = """
import duckdb, sys
con = duckdb.connect(sys.argv[1])
con.execute("INSERT INTO ventas VALUES (?)", [sys.argv[2]])
con.execute("CHECKPOINT")
print("escribiendo", flush=True)
sys.stdin.read()
con.close()
"""

_solo_windows = pytest.mark.skipif(os.name != "nt", reason="el bloqueo es de Windows")


@pytest.fixture
def gold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(repo_duckdb, "_LEER_DE_COPIA", True)
    close_all_shared_connections()
    path = tmp_path / "motoshop_gold.duckdb"
    _crear(path, "FVP1")
    yield path
    close_all_shared_connections()


def _crear(path: Path, factura: str) -> None:
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE ventas (factura VARCHAR)")
    con.execute("INSERT INTO ventas VALUES (?)", [factura])
    con.close()


def _capturar(path: Path, factura: str) -> None:
    hecho = subprocess.run(
        [sys.executable, "-c", _ESCRIBIR, str(path), factura],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert hecho.returncode == 0, hecho.stderr[-400:]


def _facturas(con) -> list[str]:
    return [f for (f,) in con.execute("SELECT factura FROM ventas ORDER BY 1").fetchall()]


def _copias(path: Path) -> list[Path]:
    return list(path.parent.glob(".motoshop_gold.snapshot-*"))


def test_la_captura_escribe_con_la_api_leyendo(gold: Path) -> None:
    con = get_shared_connection(gold)
    assert _facturas(con) == ["FVP1"]
    lectura_abierta = con.execute("SELECT factura FROM ventas")

    _capturar(gold, "FVP2")

    assert _facturas(con) == ["FVP1", "FVP2"]
    assert lectura_abierta.fetchall() == [("FVP1",)]
    assert len(_copias(gold)) == 1


def test_la_captura_escribe_despues_de_publicar_una_version_nueva(gold: Path) -> None:
    con = get_shared_connection(gold)
    assert _facturas(con) == ["FVP1"]
    descarga = gold.with_name(".motoshop_gold.duckdb.downloading")
    _crear(descarga, "FVP5")
    publish_duckdb_snapshot(descarga, gold)
    assert _facturas(con) == ["FVP5"]

    _capturar(gold, "FVP6")

    assert _facturas(con) == ["FVP5", "FVP6"]


@_solo_windows
def test_mientras_escriben_la_api_sigue_con_la_copia_anterior(gold: Path) -> None:
    con = get_shared_connection(gold)
    assert _facturas(con) == ["FVP1"]
    captura = subprocess.Popen(
        [sys.executable, "-c", _ESCRIBIR_DESPACIO, str(gold), "FVP2"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert captura.stdout.readline().strip() == "escribiendo"
        os.utime(gold)  # ya cambió en disco, pero todavía lo tiene la captura
        assert _facturas(con) == ["FVP1"]
    finally:
        captura.communicate(timeout=30)
    assert _facturas(con) == ["FVP1", "FVP2"]


@_solo_windows
def test_si_la_captura_lo_suelta_pronto_la_version_nueva_lo_reemplaza(
    gold: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    con = get_shared_connection(gold)
    descarga = gold.with_name(".motoshop_gold.duckdb.downloading")
    _crear(descarga, "FVP5")
    captura = subprocess.Popen(
        [sys.executable, "-c", _ESCRIBIR_DESPACIO, str(gold), "FVP2"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert captura.stdout.readline().strip() == "escribiendo"
    # La primera pausa es el momento en que la captura termina.
    monkeypatch.setattr(repo_duckdb, "_ESPERAS_REEMPLAZO", (0.1,))
    monkeypatch.setattr(repo_duckdb, "sleep", lambda _s: captura.communicate(timeout=30))

    publish_duckdb_snapshot(descarga, gold)

    assert _facturas(con) == ["FVP5"]
    _capturar(gold, "FVP6")  # el archivo original quedó en la versión nueva
    assert _facturas(con) == ["FVP5", "FVP6"]


def test_borra_las_copias_de_un_proceso_que_termino_mal(gold: Path) -> None:
    huerfana = gold.with_name(".motoshop_gold.snapshot-abandonada.duckdb")
    otra_base = gold.with_name(".masvital_gold.snapshot-ajena.duckdb")
    for path in (huerfana, otra_base):
        path.write_bytes(b"x")

    con = get_shared_connection(gold)

    assert _facturas(con) == ["FVP1"]
    assert not huerfana.exists()
    assert otra_base.exists()
    assert len(_copias(gold)) == 1
    close_all_shared_connections()
    assert _copias(gold) == []


def test_sin_espacio_para_la_copia_lee_el_original(
    gold: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disco_lleno(*_args: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copy2", disco_lleno)
    assert _facturas(get_shared_connection(gold)) == ["FVP1"]
    assert _copias(gold) == []
