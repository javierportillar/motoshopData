"""Movimientos → Compras cuenta solo compras reales: clase S18 y no anulada.

En la tabla de compras de SgHermes también viven documentos que no son una
compra: la cotización S09 (casi siempre a "CONSUMIDOR FINAL") y la clase S12.
Las facturas anuladas (estado 'A') tampoco son compras. Ninguno debe sumar en
los totales, la serie mensual, el calendario, los tops ni los detalles.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from motoshop_api.metrics.repo_duckdb import (
    CLASES_COMPRA,
    FORMA_PAGO_SIN_REGISTRAR,
    DuckDBMetricsRepo,
    _forma_pago_compra,
    close_all_shared_connections,
)

PROVEEDOR = "900111111"
OTRO_PROVEEDOR = "900222222"
CONSUMIDOR_FINAL = "222222222"

# (fecha, número, clase, nit, nombre, total, estado, forma de pago)
ENCABEZADOS = [
    ("2026-11-05", "100", "S18", PROVEEDOR, "COEXITO SAS", 1000.0, "B", "F11"),
    ("2026-11-05", "101", "S18", PROVEEDOR, "COEXITO SAS", 500.0, "A", "F01"),
    ("2026-11-05", "394", "S09", CONSUMIDOR_FINAL, "CONSUMIDOR FINAL", 300.0, "B", "F01"),
    ("2026-11-06", "1", "S12", CONSUMIDOR_FINAL, "CONSUMIDOR FINAL", 200.0, "B", "F01"),
    ("2026-10-10", "200", "S18", OTRO_PROVEEDOR, "HERO COLOMBIA SAS", 700.0, "B", "F99"),
    ("2026-10-10", "8", "S09", "", "", 50.0, "B", "F01"),
]

# (sku, fecha, cantidad, costo, total, número, clase, nombre, valor unitario)
LINEAS = [
    ("SKU-A", "2026-11-05", 2.0, 500.0, 1000.0, "100", "S18", "Kit arrastre", 500.0),
    ("SKU-A", "2026-11-05", 5.0, 100.0, 500.0, "101", "S18", "Kit arrastre", 100.0),
    ("SKU-B", "2026-11-05", 3.0, 100.0, 300.0, "394", "S09", "Balinera", 100.0),
    ("SKU-B", "2026-11-06", 1.0, 200.0, 200.0, "1", "S12", "Balinera", 200.0),
    ("SKU-C", "2026-10-10", 7.0, 100.0, 700.0, "200", "S18", "Llanta", 100.0),
    ("SKU-C", "2026-10-10", 1.0, 50.0, 50.0, "8", "S09", "Llanta", 50.0),
]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    db_path = tmp_path / "compras.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            CREATE TABLE silver_fact_compras (
                business_date DATE, num_documento VARCHAR, cod_clase VARCHAR,
                nit_proveedor VARCHAR, nombre_proveedor VARCHAR, total_factura DOUBLE,
                estado_documento VARCHAR, cod_formapago VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE silver_fact_compras_detalle (
                cod_producto VARCHAR, business_date DATE, cantidad DOUBLE,
                costo_producto DOUBLE, total_detalle DOUBLE, num_documento VARCHAR,
                cod_clase VARCHAR, nombre_detalle VARCHAR, valor_unitario DOUBLE
            )
            """
        )
        con.execute(
            """
            CREATE TABLE silver_dim_producto (
                cod_producto VARCHAR, nombre_producto VARCHAR, presentacion VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE silver_fact_ventas_detalle (
                cod_producto VARCHAR, business_date DATE, cantidad DOUBLE,
                total_detalle DOUBLE, costo_producto DOUBLE, num_documento VARCHAR,
                cod_clase VARCHAR, nombre_detalle VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE silver_fact_ventas (
                business_date DATE, num_documento VARCHAR, cod_clase VARCHAR,
                estado_documento VARCHAR
            )
            """
        )
        con.executemany(
            "INSERT INTO silver_fact_compras VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ENCABEZADOS
        )
        con.executemany(
            "INSERT INTO silver_fact_compras_detalle VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            LINEAS,
        )
        con.executemany(
            "INSERT INTO silver_dim_producto VALUES (?, ?, ?)",
            [
                ("SKU-A", "Kit arrastre", "UND"),
                ("SKU-B", "Balinera", "UND"),
                ("SKU-C", "Llanta", "UND"),
            ],
        )
        con.execute(
            "INSERT INTO silver_fact_ventas_detalle VALUES "
            "('SKU-A', '2026-11-20', 1, 900, 500, 'V-1', 'S04', 'Kit arrastre')"
        )
        con.execute("INSERT INTO silver_fact_ventas VALUES ('2026-11-20', 'V-1', 'S04', 'B')")
    return db_path


@pytest.fixture
def repo(db_path: Path) -> DuckDBMetricsRepo:
    close_all_shared_connections()
    yield DuckDBMetricsRepo(db_path=db_path, tenant="motoshop")
    close_all_shared_connections()


def _agregar_compras(db_path: Path, filas: list[tuple]) -> None:
    close_all_shared_connections()
    with duckdb.connect(str(db_path)) as con:
        con.executemany(
            "INSERT INTO silver_fact_compras VALUES (?, ?, ?, ?, ?, ?, ?, ?)", filas
        )


def test_solo_la_clase_s18_es_compra() -> None:
    assert CLASES_COMPRA == ("S18",)


def test_resumen_del_mes_ignora_anuladas_cotizaciones_y_s12(repo: DuckDBMetricsRepo) -> None:
    mes = repo.get_compras_overview("2026-11")

    assert mes["total_compras"] == 1000
    assert mes["total_documentos"] == 1
    assert mes["proveedores_unicos"] == 1
    assert mes["ticket_promedio"] == 1000
    # El 6 de noviembre solo tiene el S12: no aparece en el calendario.
    assert mes["dias"] == [
        {"date": "2026-11-05", "day": 5, "total": 1000.0, "num_documentos": 1}
    ]
    assert [(p["nit"], p["num_documentos"], p["total_compras"]) for p in mes["top_proveedores"]] == [
        (PROVEEDOR, 1, 1000.0)
    ]
    assert [(p["cod_producto"], p["cantidad_total"], p["valor_total"]) for p in mes["top_productos"]] == [
        ("SKU-A", 2.0, 1000.0)
    ]


def test_historico_ignora_anuladas_cotizaciones_y_s12(repo: DuckDBMetricsRepo) -> None:
    historico = repo.get_compras_historico()

    assert historico["total_compras"] == 1700
    assert historico["total_documentos"] == 2
    assert historico["proveedores_totales"] == 2
    assert [(s["mes"], s["total"], s["num_documentos"]) for s in historico["serie"]] == [
        ("2026-10", 700.0, 1),
        ("2026-11", 1000.0, 1),
    ]
    assert {p["nit"] for p in historico["top_proveedores"]} == {PROVEEDOR, OTRO_PROVEEDOR}
    assert [(p["cod_producto"], p["cantidad_total"], p["veces_comprado"]) for p in historico["top_productos"]] == [
        ("SKU-A", 2.0, 1),
        ("SKU-C", 7.0, 1),
    ]


def test_compras_por_proveedor_no_lista_al_consumidor_final(repo: DuckDBMetricsRepo) -> None:
    por_proveedor = repo.get_compras_por_proveedor("2026-01-01", "2026-12-31")

    assert [(p["nit"], p["num_documentos"], p["total_compras"]) for p in por_proveedor["proveedores"]] == [
        (PROVEEDOR, 1, 1000.0),
        (OTRO_PROVEEDOR, 1, 700.0),
    ]


def test_detalle_del_dia_solo_muestra_compras_reales(repo: DuckDBMetricsRepo) -> None:
    agrupado = repo.get_purchases_day_grouped("2026-11-05")
    assert agrupado["total_compras"] == 1000
    assert agrupado["total_documentos"] == 1
    assert [(d["num_documento"], d["cod_clase"], d["num_items"]) for d in agrupado["documentos"]] == [
        ("100", "S18", 1)
    ]

    plano = repo.get_purchases_day_detail("2026-11-05")
    assert plano["total_compras"] == 1000
    assert plano["total_documentos"] == 1
    assert [item["num_documento"] for item in plano["items"]] == ["100"]

    assert repo.get_purchases_day_grouped("2026-11-06")["documentos"] == []


def test_detalle_del_proveedor_solo_cuenta_compras_reales(repo: DuckDBMetricsRepo) -> None:
    detalle = repo.get_compras_proveedor_detalle(PROVEEDOR, "2026-01-01", "2026-12-31")
    assert detalle["total_compras"] == 1000
    assert detalle["total_documentos"] == 1
    assert [d["num_documento"] for d in detalle["documentos"]] == ["100"]
    assert [(p["cod_producto"], p["cantidad_total"]) for p in detalle["productos_resumen"]] == [
        ("SKU-A", 2.0)
    ]

    cotizaciones = repo.get_compras_proveedor_detalle(CONSUMIDOR_FINAL, "2026-01-01", "2026-12-31")
    assert cotizaciones["total_documentos"] == 0
    assert cotizaciones["documentos"] == []


def test_buscador_y_perfil_no_encuentran_cotizaciones(repo: DuckDBMetricsRepo) -> None:
    assert repo.get_compras_buscar("394", "2026-01-01", "2026-12-31")["documentos"] == []
    assert repo.get_compras_buscar("CONSUMIDOR", "2026-01-01", "2026-12-31")["documentos"] == []
    encontrados = repo.get_compras_buscar("COEXITO", "2026-01-01", "2026-12-31")
    assert [d["num_documento"] for d in encontrados["documentos"]] == ["100"]

    perfil = repo.get_compras_proveedor_perfil(CONSUMIDOR_FINAL, "2026-01-01", "2026-12-31")
    assert perfil is not None
    assert perfil["compras"]["num_documentos"] == 0
    assert perfil["compras"]["total_compras"] == 0


def test_analisis_de_compras_ignora_anuladas_y_cotizaciones(repo: DuckDBMetricsRepo) -> None:
    proveedores = repo.get_analisis_proveedores("2026-01-01", "2026-12-31")
    assert proveedores["total_compras"] == 1700
    assert {p["nit"] for p in proveedores["proveedores"]} == {PROVEEDOR, OTRO_PROVEEDOR}

    productos = repo.get_analisis_productos("2026-01-01", "2026-12-31")
    assert productos["total_compras_periodo"] == 1700
    assert {
        p["cod_producto"]: p["valor_comprado"] for p in productos["top_compras"]
    } == {"SKU-A": 1000.0, "SKU-C": 700.0}


# ── Forma de pago de cada compra (compras.codpag → cod_formapago) ──────────


@pytest.mark.parametrize(
    ("codigo", "esperado"),
    [
        ("F01", ("F01", "Efectivo")),
        (" f07 ", ("F07", "Transferencia Banco")),
        ("F11", ("F11", "Cuentas por pagar")),
        ("F99", ("F99", "F99")),
        ("", ("", FORMA_PAGO_SIN_REGISTRAR)),
        ("   ", ("", FORMA_PAGO_SIN_REGISTRAR)),
        (None, ("", FORMA_PAGO_SIN_REGISTRAR)),
    ],
)
def test_nombre_de_la_forma_de_pago_nunca_supone_efectivo(codigo, esperado) -> None:
    forma = _forma_pago_compra(codigo)
    assert (forma["cod_formapago"], forma["nombre_formapago"]) == esperado


def test_detalle_del_dia_trae_la_forma_de_pago(repo: DuckDBMetricsRepo) -> None:
    documento = repo.get_purchases_day_grouped("2026-11-05")["documentos"][0]
    assert documento["cod_formapago"] == "F11"
    assert documento["nombre_formapago"] == "Cuentas por pagar"

    desconocido = repo.get_purchases_day_grouped("2026-10-10")["documentos"][0]
    assert (desconocido["cod_formapago"], desconocido["nombre_formapago"]) == ("F99", "F99")


def test_compra_sin_forma_de_pago_se_ve_sin_registrar(
    repo: DuckDBMetricsRepo, db_path: Path
) -> None:
    _agregar_compras(
        db_path,
        [
            ("2026-12-01", "300", "S18", PROVEEDOR, "COEXITO SAS", 90.0, "B", ""),
            ("2026-12-01", "301", "S18", PROVEEDOR, "COEXITO SAS", 10.0, "B", None),
        ],
    )

    dia = repo.get_purchases_day_grouped("2026-12-01")
    assert [
        (d["num_documento"], d["cod_formapago"], d["nombre_formapago"]) for d in dia["documentos"]
    ] == [
        ("300", "", FORMA_PAGO_SIN_REGISTRAR),
        ("301", "", FORMA_PAGO_SIN_REGISTRAR),
    ]


def test_detalle_del_proveedor_trae_la_forma_de_pago(repo: DuckDBMetricsRepo) -> None:
    detalle = repo.get_compras_proveedor_detalle(OTRO_PROVEEDOR, "2026-01-01", "2026-12-31")
    assert [(d["num_documento"], d["cod_formapago"], d["nombre_formapago"]) for d in detalle["documentos"]] == [
        ("200", "F99", "F99")
    ]
    detalle = repo.get_compras_proveedor_detalle(PROVEEDOR, "2026-01-01", "2026-12-31")
    assert [(d["num_documento"], d["nombre_formapago"]) for d in detalle["documentos"]] == [
        ("100", "Cuentas por pagar")
    ]
