"""El artefacto chico tiene que ser completo, o el backend se rompe.

Si una consulta usa una tabla que no está en el manifiesto, Render devuelve 500
justo cuando se lo usa de respaldo. Este test cruza el manifiesto con las tablas
que aparecen en los SQL del código.
"""

from __future__ import annotations

import re
from pathlib import Path

import duckdb

from motoshop_api.metrics.artefacto import (
    TABLAS_ARTEFACTO,
    TABLAS_FUERA_DEL_ARTEFACTO,
    TABLAS_OPCIONALES,
    VENTANA_POR_TABLA,
)

SRC = Path(__file__).resolve().parent.parent / "src" / "motoshop_api"


def _tablas_en_sql() -> set[str]:
    patron = re.compile(r"\b(?:silver|gold)_[a-z0-9_]+\b", re.I)
    vistas: set[str] = set()
    for archivo in SRC.rglob("*.py"):
        vistas |= {m.group(0).lower() for m in patron.finditer(archivo.read_text())}
    return vistas


def test_el_manifiesto_cubre_todas_las_tablas_del_codigo() -> None:
    en_codigo = _tablas_en_sql()
    cubiertas = {*TABLAS_ARTEFACTO, *TABLAS_OPCIONALES, *TABLAS_FUERA_DEL_ARTEFACTO}
    faltan = sorted(en_codigo - cubiertas)
    assert not faltan, f"tablas usadas y no incluidas en el artefacto: {faltan}"


def test_el_manifiesto_no_tiene_tablas_de_mas() -> None:
    en_codigo = _tablas_en_sql()
    sobran = sorted((set(TABLAS_ARTEFACTO) | set(TABLAS_OPCIONALES)) - en_codigo)
    assert not sobran, f"tablas del artefacto que nadie lee: {sobran}"


def test_construir_deja_solo_las_tablas_del_manifiesto(tmp_path: Path) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    from build_metrics_duckdb import construir  # type: ignore[import-not-found]

    origen = tmp_path / "gold.duckdb"
    con = duckdb.connect(str(origen))
    for tabla in TABLAS_ARTEFACTO:
        if tabla in VENTANA_POR_TABLA:
            con.execute(f"CREATE TABLE {tabla} (id INTEGER, business_date DATE)")
            con.execute(
                f"INSERT INTO {tabla} VALUES (1, DATE '2026-01-01'), (2, DATE '2026-01-02')"
            )
        else:
            con.execute(f"CREATE TABLE {tabla} (id INTEGER)")
    con.execute("CREATE TABLE tabla_que_nadie_usa (id INTEGER)")
    con.close()

    destino = tmp_path / "metrics.duckdb"
    tamanos = construir(origen, destino)

    assert set(tamanos) == set(TABLAS_ARTEFACTO)
    verif = duckdb.connect(str(destino), read_only=True)
    presentes = {
        fila[0]
        for fila in verif.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()
    }
    verif.close()
    assert "tabla_que_nadie_usa" not in presentes


def test_construir_copia_las_opcionales_que_existan(tmp_path: Path) -> None:
    """Los egresos viajan al respaldo si el gold ya los tiene; si no, no se frena."""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    from build_metrics_duckdb import construir  # type: ignore[import-not-found]

    origen = tmp_path / "gold.duckdb"
    con = duckdb.connect(str(origen))
    for tabla in TABLAS_ARTEFACTO:
        con.execute(f"CREATE TABLE {tabla} (id INTEGER, business_date DATE)")
    con.execute("CREATE TABLE silver_fact_egresos (id INTEGER)")
    con.execute("INSERT INTO silver_fact_egresos VALUES (1), (2)")
    con.close()

    tamanos = construir(origen, tmp_path / "metrics.duckdb")

    assert tamanos["silver_fact_egresos"] == 2
    assert "silver_fact_egresos_detalle" not in tamanos
    assert set(tamanos) == {*TABLAS_ARTEFACTO, "silver_fact_egresos"}


def test_construir_falla_si_falta_una_tabla(tmp_path: Path) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    from build_metrics_duckdb import construir  # type: ignore[import-not-found]

    origen = tmp_path / "gold_incompleto.duckdb"
    con = duckdb.connect(str(origen))
    con.execute("CREATE TABLE silver_fact_ventas (id INTEGER)")
    con.close()

    import pytest

    with pytest.raises(SystemExit):
        construir(origen, tmp_path / "salida.duckdb")


def test_el_script_corre_con_el_python_de_los_pcs(tmp_path: Path) -> None:
    """Los PCs publican con ``.venv-infra``, donde la API no está instalada.

    Si el script no encuentra ``motoshop_api``, el uploader avisa con un WARN,
    sube sólo el gold completo y Render lo carga entero: así se quedaba sin
    memoria (2026-12-12). Se simula ese Python: con ``-S`` no se procesa el
    ``.pth`` del paquete editable, y las librerías se agregan como ruta simple.
    """
    import subprocess
    import sys
    import sysconfig

    origen = tmp_path / "gold.duckdb"
    con = duckdb.connect(str(origen))
    for tabla in TABLAS_ARTEFACTO:
        con.execute(f"CREATE TABLE {tabla} (id INTEGER, business_date DATE)")
    con.close()
    destino = tmp_path / "metrics.duckdb"

    script = Path(__file__).resolve().parent.parent / "scripts" / "build_metrics_duckdb.py"
    rutas = sysconfig.get_paths()
    lanzador = (
        "import runpy, sys; sys.path += sys.argv[1:3]; "
        "sys.argv = sys.argv[3:]; runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    resultado = subprocess.run(
        [
            sys.executable, "-S", "-c", lanzador,
            rutas["purelib"], rutas["platlib"],
            str(script), str(origen), str(destino),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert resultado.returncode == 0, resultado.stderr
    assert destino.is_file()
