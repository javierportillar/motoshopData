"""Pruebas de visibilidad en tiempo real para facturas creadas en Hermes (MySQL)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb
from fastapi import Response
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from motoshop_api.metrics import repo_duckdb as repo_mod
from motoshop_api.metrics.mysql_live_sales import (
    hoy_bogota,
    mysql_vivo_disponible,
)
from motoshop_api.metrics.repo_duckdb import DuckDBMetricsRepo
from motoshop_api.metrics.router import _ttl_ventas_en_vivo


def _crear_duckdb_prueba(tmp_path: Path, ayer: date) -> Path:
    db_path = tmp_path / "motoshop_gold.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE silver_fact_ventas (
                num_documento VARCHAR,
                cod_clase VARCHAR,
                prefijo VARCHAR,
                fecha_documento_ts TIMESTAMP,
                business_date DATE,
                nit_cliente VARCHAR,
                nombre_cliente VARCHAR,
                nit_vendedor VARCHAR,
                nombre_vendedor VARCHAR,
                cod_formapago VARCHAR,
                subtotal DOUBLE,
                total_descuentos DOUBLE,
                total_iva DOUBLE,
                total_factura DOUBLE,
                estado_documento VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE silver_fact_ventas_detalle (
                num_documento VARCHAR,
                cod_clase VARCHAR,
                cod_producto VARCHAR,
                nombre_detalle VARCHAR,
                cantidad DOUBLE,
                valor_unitario DOUBLE,
                descuento_valor DOUBLE,
                iva_valor DOUBLE,
                total_detalle DOUBLE,
                costo_producto DOUBLE,
                num_item INTEGER,
                cod_bodega VARCHAR,
                business_date DATE
            )
            """
        )
        con.execute(
            """
            CREATE TABLE silver_fact_ventas_pagos (
                num_documento VARCHAR,
                cod_clase VARCHAR,
                prefijo VARCHAR,
                num_item INTEGER,
                fecha_documento_ts TIMESTAMP,
                business_date DATE,
                cod_formapago VARCHAR,
                valor DOUBLE,
                referencia VARCHAR,
                estado VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE silver_fact_compras_detalle (
                cod_producto VARCHAR,
                costo_producto DOUBLE,
                business_date DATE
            )
            """
        )
        con.execute(
            """
            CREATE TABLE silver_dim_producto (
                cod_producto VARCHAR,
                presentacion VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE gold_mart_ventas_diarias_sku (
                business_date DATE,
                cod_producto VARCHAR,
                nom_producto VARCHAR,
                cantidad_total DOUBLE,
                valor_total DOUBLE
            )
            """
        )

        # DuckDB sólo tiene ventas hasta ayer (capture_new_sales aún no corre hoy)
        con.execute(
            """
            INSERT INTO silver_fact_ventas VALUES
            ('100', 'FVP', 'FVP', ?, ?, '222222222', 'CONSUMIDOR FINAL', 'V1', 'Ana', 'F01',
             50000, 0, 0, 50000, 'B')
            """,
            [f"{ayer.isoformat()} 10:00:00", ayer.isoformat()],
        )
        con.execute(
            """
            INSERT INTO silver_fact_compras_detalle VALUES
            ('SKU-CHIA', 2500.0, ?)
            """,
            [ayer.isoformat()],
        )
        con.execute(
            """
            INSERT INTO silver_dim_producto VALUES
            ('SKU-CHIA', 'GRAMO')
            """
        )
    finally:
        con.close()
    return db_path


def _crear_mysql_simulado(ayer: date, hoy: date):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE facventas (
                    numfven TEXT,
                    codclas TEXT,
                    prefven TEXT,
                    fecfven TEXT,
                    nitter TEXT,
                    clifven TEXT,
                    nitvend TEXT,
                    venfven TEXT,
                    codpag TEXT,
                    subfven REAL,
                    totdct REAL,
                    totiva REAL,
                    totfven REAL,
                    estfven TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE detfventas (
                    numfven TEXT,
                    codclas TEXT,
                    codprod TEXT,
                    nomdet TEXT,
                    candet REAL,
                    valuni REAL,
                    dctpes REAL,
                    ivapes REAL,
                    totdet REAL,
                    cosprod REAL,
                    numite INTEGER,
                    codbod TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE detapago (
                    numnum TEXT,
                    codclas TEXT,
                    numite INTEGER,
                    fecdoc TEXT,
                    codpag TEXT,
                    valpag REAL,
                    numpag TEXT,
                    estado TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE formapago (
                    codpag TEXT,
                    forpag TEXT
                )
                """
            )
        )
        conn.execute(text("INSERT INTO formapago VALUES ('F01', 'Efectivo'), ('F07', 'Transferencia')"))

        # Ayer en MySQL: factura 100 válida + factura 101 anulada (A)
        conn.execute(
            text(
                """
                INSERT INTO facventas VALUES
                ('100', 'FVP', 'FVP', :ayer_ts, '222222222', 'CONSUMIDOR FINAL', 'V1', 'Ana', 'F01', 50000, 0, 0, 50000, 'B'),
                ('101', 'FVP', 'FVP', :ayer_ts2, '222222222', 'ANULADA', 'V1', 'Ana', 'F01', 10000, 0, 0, 10000, 'A'),
                ('201', 'S15', 'FVP', :hoy_ts, '900123456', 'CARLOS RUIZ', 'V2', 'Luis', 'F07', 40000, 0, 0, 40000, 'B')
                """
            ),
            {
                "ayer_ts": f"{ayer.isoformat()} 10:00:00",
                "ayer_ts2": f"{ayer.isoformat()} 11:00:00",
                "hoy_ts": f"{hoy.isoformat()} 10:45:00",
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO detfventas VALUES
                ('201', 'S15', 'SKU-CHIA', 'Chía x gramo', 10, 4000, 0, 0, 40000, 0, 1, 'BD01')
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO detapago VALUES
                ('201', 'S15', 1, :hoy_ts, 'F07', 25000, 'QR-1', 'B'),
                ('201', 'S15', 2, :hoy_ts, 'F01', 15000, '', 'B')
                """
            ),
            {"hoy_ts": f"{hoy.isoformat()} 10:45:00"},
        )
    return engine


def test_factura_nueva_de_hermes_se_ve_al_instante_en_resumen_detalle_y_caja(tmp_path: Path) -> None:
    hoy = hoy_bogota()
    ayer = hoy - timedelta(days=1)
    # Si hoy es día 1 del mes, ayer pertenece al mes anterior; igual verificamos ambos.
    db_path = _crear_duckdb_prueba(tmp_path, ayer)
    mysql_engine = _crear_mysql_simulado(ayer, hoy)

    repo = DuckDBMetricsRepo(
        db_path=db_path,
        tenant="masvital",
        mysql_engine_factory=lambda: mysql_engine,
    )
    try:
        # 1. Summary V2 incluye hoy como max_sales_date aunque DuckDB no tenga hoy
        summary = repo.get_sales_summary_v2()
        assert str(summary["max_sales_date"]) == hoy.isoformat()
        if hoy.month == ayer.month:
            assert summary["current_month_accumulated"] == 90000.0
            assert summary["num_facturas"] == 2
        else:
            assert summary["current_month_accumulated"] == 40000.0
            assert summary["num_facturas"] == 1

        # 2. Serie diaria del mes incluye hoy con la venta de Hermes
        daily_month = repo.get_sales_daily_month(hoy.strftime("%Y-%m"))
        assert str(daily_month["as_of_business_date"]) == hoy.isoformat()
        dia_hoy = next(d for d in daily_month["days"] if str(d["date"]) == hoy.isoformat())
        assert dia_hoy["sales"] == 40000.0
        assert dia_hoy["invoices"] == 1

        # 3. Lista de facturas del día (sales-day-invoices) con pago mixto + costo fallback
        invoices = repo.get_sales_day_invoices(hoy.isoformat())
        assert invoices["total_facturas"] == 1
        assert invoices["total_dia"] == 40000.0
        assert invoices["total_costo"] == 25000.0  # 10 * 2500 de silver_fact_compras_detalle
        assert invoices["total_ganancia"] == 15000.0
        inv = invoices["invoices"][0]
        assert inv["num_documento"] == "201"
        assert inv["cliente"] == "CARLOS RUIZ"
        assert inv["valor_transferencia"] == 25000.0
        assert len(inv["pagos"]) == 2
        assert inv["items"][0]["cod_producto"] == "SKU-CHIA"

        # 4. Detalle del día (sales-day-detail) incluye KPIs, unidad g, hora pico y formas
        detail = repo.get_sales_day_detail(hoy.isoformat())
        assert detail["total_ventas"] == 40000.0
        assert detail["total_facturas"] == 1
        assert detail["margen_bruto"] == 15000.0
        assert detail["hora_pico"] == 10
        assert detail["productos_top"][0]["unidad_medida"] == "g"
        assert detail["vendedores_top"][0]["nombre_vendedor"] == "Luis"

        # 5. Cierre de caja (cash-closure) incluye la factura y sus pagos mixtos
        closure = repo.get_cash_closure(hoy.isoformat())
        assert closure["total_dia"] == 40000.0
        assert closure["total_facturas"] == 1
        assert closure["facturas"][0]["num_documento"] == "201"
        assert closure["facturas"][0]["nombre_formapago"] == "Transferencia Banco + Efectivo"

        # 6. Ayer excluye factura 101 anulada en MySQL y conserva factura 100 válida
        invoices_ayer = repo.get_sales_day_invoices(ayer.isoformat())
        assert [inv["num_documento"] for inv in invoices_ayer["invoices"]] == ["100"]
    finally:
        repo_mod.close_all_shared_connections()
        mysql_engine.dispose()


def test_aislamiento_multitenant_bloquea_mysql_de_otro_tenant(monkeypatch) -> None:
    monkeypatch.setattr("motoshop_api.metrics.mysql_live_sales.settings.env", "prod")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("BANK_TENANT", "motoshop")

    assert mysql_vivo_disponible("motoshop") is True
    assert mysql_vivo_disponible("masvital") is False


def test_router_bypassea_cache_solo_para_ventana_en_vivo(tmp_path: Path) -> None:
    hoy = hoy_bogota()
    db_path = _crear_duckdb_prueba(tmp_path, hoy - timedelta(days=1))
    mysql_engine = _crear_mysql_simulado(hoy - timedelta(days=1), hoy)
    repo = DuckDBMetricsRepo(
        db_path=db_path,
        tenant="masvital",
        mysql_engine_factory=lambda: mysql_engine,
    )
    try:
        resp_hoy = Response()
        assert _ttl_ventas_en_vivo(repo, resp_hoy, date_str=hoy.isoformat()) == 0
        assert "no-store" in resp_hoy.headers.get("Cache-Control", "")

        resp_viejo = Response()
        assert _ttl_ventas_en_vivo(repo, resp_viejo, date_str="2025-01-10") == 300
        assert "Cache-Control" not in resp_viejo.headers

        resp_mes = Response()
        assert _ttl_ventas_en_vivo(repo, resp_mes, month_str=hoy.strftime("%Y-%m")) == 0
        assert "no-store" in resp_mes.headers.get("Cache-Control", "")
    finally:
        repo_mod.close_all_shared_connections()
        mysql_engine.dispose()


def _mysql_con_ventas_pos(dia: date):
    """MasVital-like day: old POS sale without venfven, new POS sale with the
    real seller, and a SgHermes sale without seller."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    ts = f"{dia.isoformat()} 09:30:00"
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE facventas (numfven TEXT, codclas TEXT, prefven TEXT, fecfven TEXT, "
            "nitter TEXT, clifven TEXT, nitvend TEXT, venfven TEXT, codpag TEXT, subfven REAL, "
            "totdct REAL, totiva REAL, totfven REAL, estfven TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE detfventas (numfven TEXT, codclas TEXT, codprod TEXT, nomdet TEXT, "
            "candet REAL, valuni REAL, dctpes REAL, ivapes REAL, totdet REAL, cosprod REAL, "
            "numite INTEGER, codbod TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE detapago (numnum TEXT, codclas TEXT, numite INTEGER, fecdoc TEXT, "
            "codpag TEXT, valpag REAL, numpag TEXT, estado TEXT)"
        ))
        conn.execute(text("CREATE TABLE formapago (codpag TEXT, forpag TEXT)"))
        conn.execute(text(
            "CREATE TABLE app_doc_journal (id INTEGER PRIMARY KEY, codclas TEXT, docnum INTEGER, "
            "status TEXT, doc_type TEXT, tenant TEXT, actor TEXT)"
        ))
        conn.execute(
            text(
                """
                INSERT INTO facventas VALUES
                ('4899', 'S15', 'FVP', :ts, '222222222', 'CF', '1151970853', '', 'F01', 20000, 0, 0, 20000, 'B'),
                ('4900', 'S15', 'FVP', :ts, '222222222', 'CF', '59312669', 'KAROLINA MOSQUERA CABRERA', 'F01', 15000, 0, 0, 15000, 'B'),
                ('4901', 'S15', 'FVP', :ts, '222222222', 'CF', '', '', 'F01', 5000, 0, 0, 5000, 'B'),
                ('4902', 'S15', 'FVP', :ts, '222222222', 'CF', '', ' ', 'F01', 1000, 0, 0, 1000, 'B')
                """
            ),
            {"ts": ts},
        )
        conn.execute(text(
            """
            INSERT INTO app_doc_journal (codclas, docnum, status, doc_type, tenant, actor) VALUES
            ('S15', 4899, 'COMMITTED', 'invoice', 'masvital', 'karolina'),
            ('S15', 4900, 'COMMITTED', 'invoice', 'masvital', 'karolina'),
            ('S15', 4901, 'COMMITTED', 'invoice', 'motoshop', 'intruso'),
            ('S15', 4902, 'FAILED', 'invoice', 'masvital', 'karolina')
            """
        ))
    return engine


def test_ventas_pos_sin_venfven_muestran_el_cajero_del_journal() -> None:
    from motoshop_api.auth.users import User, _users_cache
    from motoshop_api.metrics.mysql_live_sales import (
        build_live_cash_closure,
        build_live_day_detail,
        build_live_day_invoices,
        fetch_mysql_day_bundle,
    )

    dia = date(2026, 12, 12)
    _users_cache["karolina"] = User(
        username="karolina",
        display_name="KAROLINA MOSQUERA CABRERA",
        hashed_password="x",
        email="",
        role="vendedor",
    )
    try:
        with _mysql_con_ventas_pos(dia).connect() as conn:
            bundle = fetch_mysql_day_bundle(conn, dia.isoformat(), tenant="masvital")

        # Only COMMITTED rows of this business name a cashier.
        assert bundle["cajeros"] == {("4899", "S15"): "karolina", ("4900", "S15"): "karolina"}

        def label(code: str) -> str:
            return code

        detail = build_live_day_detail(
            dia.isoformat(), bundle, {}, {}, [], label, lambda _p: "und"
        )
        vendedores = {v["nombre_vendedor"]: v for v in detail["vendedores_top"]}
        assert set(vendedores) == {"KAROLINA MOSQUERA CABRERA", "(sin asignar)"}
        karolina = vendedores["KAROLINA MOSQUERA CABRERA"]
        assert karolina["num_facturas"] == 2
        assert karolina["total_ventas"] == 35000.0
        # The row keeps the NIT of the invoice that really carries the seller.
        assert karolina["nit_vendedor"] == "59312669"
        # Every sale without a seller lands in one row, not one per NIT.
        assert vendedores["(sin asignar)"]["num_facturas"] == 2

        invoices = build_live_day_invoices(
            dia.isoformat(), bundle, {}, label, lambda _c, _l: False
        )
        by_doc = {inv["num_documento"]: inv["vendedor"] for inv in invoices["invoices"]}
        assert by_doc == {
            "4899": "KAROLINA MOSQUERA CABRERA",
            "4900": "KAROLINA MOSQUERA CABRERA",
            "4901": "(sin asignar)",
            "4902": "(sin asignar)",
        }

        closure = build_live_cash_closure(dia.isoformat(), bundle, label, lambda _c, _l: False)
        assert {f["num_documento"]: f["vendedor"] for f in closure["facturas"]}["4899"] == (
            "KAROLINA MOSQUERA CABRERA"
        )
    finally:
        _users_cache.pop("karolina", None)


def test_sin_tabla_journal_las_ventas_quedan_sin_asignar() -> None:
    from motoshop_api.metrics.mysql_live_sales import build_live_day_detail, fetch_mysql_day_bundle

    dia = date(2026, 12, 12)
    engine = _mysql_con_ventas_pos(dia)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE app_doc_journal"))
    with engine.connect() as conn:
        bundle = fetch_mysql_day_bundle(conn, dia.isoformat(), tenant="masvital")
    assert bundle["cajeros"] == {}
    detail = build_live_day_detail(
        dia.isoformat(), bundle, {}, {}, [], lambda c: c, lambda _p: "und"
    )
    nombres = {v["nombre_vendedor"] for v in detail["vendedores_top"]}
    assert nombres == {"KAROLINA MOSQUERA CABRERA", "(sin asignar)"}
