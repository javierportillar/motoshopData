"""Reportes Excel/PDF/Word: tipos de columna, datos correctos y exportación desde el chat."""

from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path

import duckdb
import openpyxl
import pytest

from motoshop_api import tenants
from motoshop_api.llm.conversations.repository import InMemoryConversationRepository
from motoshop_api.llm.qa_chat import (
    ConversationManager,
    QAChat,
    _explicit_file_request,
    _requested_file_format,
)
from motoshop_api.llm.tools import ToolExecutor
from motoshop_api.reports import storage as storage_module
from motoshop_api.reports.generator import (
    ReportColumn,
    ReportData,
    ReportMetric,
    ReportTable,
    generate_excel,
    generate_pdf,
    generate_word,
)
from motoshop_api.reports.storage import ReportStorage
from motoshop_api.reports.tool_export import (
    build_report,
    classify_column,
    exportable_result,
    extract_tables,
)

LONG_SUBTITLE = (
    "Período analizado: 2026-11-15 a 2026-12-14 (últimos 30 días) · Generado el 15/12/2026 18:00"
)


@pytest.fixture(autouse=True)
def _tenants():
    tenants.load_tenants(Path(__file__).parents[1] / "tenants.yaml")


@pytest.fixture()
def report_storage(tmp_path, monkeypatch):
    store = ReportStorage(base_dir=tmp_path / "reports")
    monkeypatch.setattr(storage_module, "get_report_storage", lambda: store)
    return store


def _sheet(raw: bytes, index: int = 0):
    return openpyxl.load_workbook(io.BytesIO(raw)).worksheets[index]


def _row_values(ws, row: int) -> list:
    return [c.value for c in ws[row] if c.value is not None]


def _find_row(ws, first_value) -> int:
    for row in ws.iter_rows():
        if row[0].value == first_value:
            return row[0].row
    raise AssertionError(f"no row starts with {first_value!r}")


def _cell_by_header(ws, header_row: int, header: str, data_row: int):
    for cell in ws[header_row]:
        if cell.value == header:
            return ws.cell(row=data_row, column=cell.column)
    raise AssertionError(f"no header {header!r}")


# ── Generador ────────────────────────────────────────────────────────────────


def _typed_report(**overrides) -> ReportData:
    data = {
        "title": "Reporte de prueba",
        "subtitle": LONG_SUBTITLE,
        "tenant_name": "MasVital",
        "columns": [
            ReportColumn("Código", "text"),
            ReportColumn("Producto", "text"),
            ReportColumn("Cantidad vendida", "quantity"),
            ReportColumn("Ventas", "money", total=True),
            ReportColumn("Días sin venta", "integer"),
            ReportColumn("% de las ventas", "percent"),
        ],
        "rows": [
            ["A1", "ACEITE 20W50", 12.0, 250000.0, 120, 84.7],
            ["B2", "FILTRO", 3.5, 45000.0, 300, 15.3],
        ],
        "summary_metrics": {
            "Ventas": ReportMetric(295000, "money"),
            "Facturas": ReportMetric(41, "integer"),
        },
    }
    data.update(overrides)
    return ReportData(**data)


def test_excel_number_formats_follow_the_column_kind_not_its_name():
    ws = _sheet(generate_excel(_typed_report()))
    header = _find_row(ws, "Código")
    first = header + 1

    assert "$" not in _cell_by_header(ws, header, "Cantidad vendida", first).number_format
    assert "$" not in _cell_by_header(ws, header, "Días sin venta", first).number_format
    assert "$" in _cell_by_header(ws, header, "Ventas", first).number_format
    assert "%" in _cell_by_header(ws, header, "% de las ventas", first).number_format


def test_excel_total_row_only_sums_additive_columns():
    ws = _sheet(generate_excel(_typed_report()))
    header = _find_row(ws, "Código")
    total_row = _find_row(ws, "TOTAL")

    assert total_row == header + 3
    assert _cell_by_header(ws, header, "Ventas", total_row).value == 295000
    assert _cell_by_header(ws, header, "Cantidad vendida", total_row).value is None
    assert _cell_by_header(ws, header, "Días sin venta", total_row).value is None


def test_excel_kpis_are_numbers_and_column_width_ignores_the_title():
    ws = _sheet(generate_excel(_typed_report()))
    kpi_values = ws[_find_row(ws, "Ventas") + 1]

    assert kpi_values[0].value == 295000 and "$" in kpi_values[0].number_format
    assert ws.column_dimensions["A"].width < 20


def test_excel_is_a_filterable_table_with_a_frozen_header():
    ws = _sheet(generate_excel(_typed_report()))
    header = _find_row(ws, "Código")

    assert list(ws.tables) == ["Tabla1"]
    assert ws.tables["Tabla1"].ref.startswith(f"A{header}:")
    assert ws.freeze_panes == f"A{header + 1}"


def test_excel_survives_dirty_erp_text_and_never_writes_formulas():
    report = _typed_report(
        rows=[["A1\n", "ACEITE\x0b 20W50", 1, 10.0, 1, 1.0], ["B2", '=HYPERLINK("http://x","x")', 1, 1.0, 1, 1.0]],
        sheet_name="Ventas: 11/12 [x]",
    )
    ws = _sheet(generate_excel(report))
    header = _find_row(ws, "Código")

    assert ws.title == "Ventas 11 12 x"
    assert ws.cell(row=header + 1, column=1).value == "A1"
    assert ws.cell(row=header + 1, column=2).value == "ACEITE 20W50"
    assert ws.cell(row=header + 2, column=2).data_type == "s"


def test_excel_writes_extra_tables_and_an_about_sheet():
    report = _typed_report(
        extra_tables=[
            ReportTable(
                "Por día",
                [ReportColumn("Fecha", "date"), ReportColumn("Ventas", "money", total=True)],
                [[date(2026, 12, 1), 1000.0], ["2026-12-02", 500.0]],
            )
        ],
        notes=[("Definiciones", "Ventas netas de devoluciones")],
    )
    wb = openpyxl.load_workbook(io.BytesIO(generate_excel(report)))

    assert [ws.title for ws in wb.worksheets][1:] == ["Por día", "Acerca de este reporte"]
    day_sheet = wb["Por día"]
    header = _find_row(day_sheet, "Fecha")
    assert day_sheet.cell(row=header + 2, column=1).number_format == "dd/mm/yyyy"
    about = [row[1].value for row in wb["Acerca de este reporte"].iter_rows(min_row=3)]
    assert "Ventas netas de devoluciones" in about


def test_legacy_string_columns_never_get_currency_or_totals():
    report = ReportData(
        title="t", subtitle="s", tenant_name="x",
        columns=["SKU", "Producto", "Total"],
        rows=[["S1", "Batería", 150000.0], ["S2", "Aceite", 45000.0]],
    )
    ws = _sheet(generate_excel(report))

    assert all("$" not in (c.number_format or "") for row in ws.iter_rows() for c in row)
    with pytest.raises(AssertionError):
        _find_row(ws, "TOTAL")


def test_pdf_and_word_render_typed_tables():
    report = _typed_report(extra_tables=[ReportTable("Extra", ["a"], [["b"]])], notes=[("n", "d")])
    assert generate_pdf(report).startswith(b"%PDF")
    assert len(generate_word(report)) > 1000


# ── generate_report sobre una base DuckDB sintética ─────────────────────────


@pytest.fixture()
def sales_db(tmp_path) -> Path:
    path = tmp_path / "motoshop_gold.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        """
        CREATE TABLE gold_mart_ventas_diarias_sku (
            business_date DATE, cod_producto VARCHAR, nom_producto VARCHAR,
            cod_bodega VARCHAR, nom_bodega VARCHAR, cantidad_total DOUBLE,
            valor_total DOUBLE, num_facturas INTEGER)
        """
    )
    # F1 lleva tres productos; F2 y F3 uno cada uno. El mart cuenta una
    # factura por producto, así que su suma da 5 facturas en vez de 3.
    con.execute(
        """
        INSERT INTO gold_mart_ventas_diarias_sku VALUES
        ('2026-12-01', 'A', 'ACEITE', '01', 'PPAL', 3, 30000, 2),
        ('2026-12-01', 'B', 'FILTRO', '01', 'PPAL', 1, 5000, 1),
        ('2026-12-01', 'C', 'GRASA', '01', 'PPAL', 250, 9000, 1),
        ('2026-12-02', 'B', 'FILTRO', '01', 'PPAL', 2, 10000, 1)
        """
    )
    con.execute(
        """
        CREATE TABLE silver_fact_ventas (
            business_date DATE, num_documento VARCHAR, cod_clase VARCHAR,
            estado_documento VARCHAR, total_factura DOUBLE)
        """
    )
    con.execute(
        """
        INSERT INTO silver_fact_ventas VALUES
        ('2026-12-01', 'F1', 'F01', '', 34000),
        ('2026-12-01', 'F2', 'F01', '', 10000),
        ('2026-12-02', 'F3', 'F01', '', 10000),
        ('2026-12-02', 'F4', 'F01', 'A', 99999)
        """
    )
    con.execute(
        "CREATE TABLE silver_dim_producto (cod_producto VARCHAR, nombre_producto VARCHAR, presentacion VARCHAR)"
    )
    con.execute(
        "INSERT INTO silver_dim_producto VALUES ('A', 'ACEITE', 'UNIDAD'), ('B', 'FILTRO', 'UNIDAD'), ('C', 'GRASA', 'GRAMO')"
    )
    con.execute(
        """
        CREATE TABLE gold_mart_productos_dormidos (
            cod_producto VARCHAR, nom_producto VARCHAR, stock_actual DOUBLE, dias_sin_venta INTEGER)
        """
    )
    con.execute(
        """
        INSERT INTO gold_mart_productos_dormidos VALUES
        ('D1', 'CASCO', 5, 400), ('D2', 'GUANTES', 2, 300), ('D3', 'LLANTA', 1, 200),
        ('D4', 'ESPEJO', 3, 90), ('D5', 'CADENA', 4, 61), ('D6', 'NUEVO', 4, 10)
        """
    )
    con.execute(
        """
        CREATE TABLE gold_alertas_quiebre (
            sku VARCHAR, nom_producto VARCHAR, stock_actual DOUBLE, demanda_predicha DOUBLE,
            dias_hasta_quiebre INTEGER, urgencia VARCHAR)
        """
    )
    con.execute(
        "INSERT INTO gold_alertas_quiebre VALUES ('A', 'ACEITE', 1, 9.5, 2, 'ALTA'), ('B', 'FILTRO', 4, 3, 9, 'MEDIA')"
    )
    con.close()
    return path


def _executor(sales_db: Path) -> ToolExecutor:
    return ToolExecutor(duckdb_path=str(sales_db), tenant="motoshop", user_id="tester")


def _downloaded(store: ReportStorage, result: dict):
    record = store.get_report(result["download_url"].rsplit("/", 1)[-1])
    return openpyxl.load_workbook(io.BytesIO(record.file_path.read_bytes()))


def test_sales_report_counts_distinct_invoices_not_product_rows(sales_db, report_storage):
    result = _executor(sales_db).run(
        "generate_report",
        {"format": "excel", "report_type": "top_productos", "period": "custom",
         "date_from": "2026-12-01", "date_to": "2026-12-02"},
    )
    assert result["status"] == "success", result
    ws = _downloaded(report_storage, result).worksheets[0]
    kpis = dict(zip(_row_values(ws, 5), _row_values(ws, 6), strict=False))

    assert kpis["Ventas del período"] == 54000
    assert kpis["Facturas"] == 3
    assert kpis["Ticket promedio"] == 18000


def test_top_products_do_not_total_quantities_of_different_units(sales_db, report_storage):
    result = _executor(sales_db).run(
        "generate_report",
        {"format": "excel", "report_type": "top_productos", "period": "custom", "date_from": "2026-12-01"},
    )
    ws = _downloaded(report_storage, result).worksheets[0]
    header = _find_row(ws, "Código")
    total_row = _find_row(ws, "TOTAL")

    assert _cell_by_header(ws, header, "Unidad", header + 1).value in {"u", "g"}
    assert _cell_by_header(ws, header, "Cantidad vendida", total_row).value is None
    assert _cell_by_header(ws, header, "Ventas", total_row).value == 54000


def test_ventas_resumen_is_a_daily_series_with_a_top_products_sheet(sales_db, report_storage):
    result = _executor(sales_db).run(
        "generate_report",
        {"format": "excel", "report_type": "ventas_resumen", "period": "custom", "date_from": "2026-12-01"},
    )
    wb = _downloaded(report_storage, result)
    series = wb.worksheets[0]
    header = _find_row(series, "Fecha")

    assert series.title == "Ventas por día"
    assert _row_values(series, header + 1)[1:3] == [2, 44000]
    assert _row_values(series, header + 2)[1:3] == [1, 10000]
    assert wb.worksheets[1].title == "Top productos"
    assert wb.worksheets[-1].title == "Acerca de este reporte"


def test_generate_report_rejects_unknown_values_instead_of_substituting(sales_db, report_storage):
    executor = _executor(sales_db)

    bad_type = executor.run("generate_report", {"format": "excel", "report_type": "ventas_por_vendedor"})
    bad_format = executor.run("generate_report", {"format": "csv"})
    bad_period = executor.run("generate_report", {"format": "excel", "period": "semestre"})

    assert "no existe" in bad_type["error"] and "top_productos" in bad_type["error"]
    assert "excel, pdf, word" in bad_format["error"]
    assert "semestre" in bad_period["error"]
    assert not list((report_storage.base_dir).glob("rep_*"))


def test_generate_report_says_when_the_table_was_truncated(sales_db, report_storage):
    result = _executor(sales_db).run(
        "generate_report", {"format": "excel", "report_type": "productos_dormidos", "limit": 2}
    )

    assert (result["records_count"], result["total_disponible"], result["truncado"]) == (2, 5, True)
    assert "2 de 5" in result["advertencias"][0]
    ws = _downloaded(report_storage, result).worksheets[0]
    assert _row_values(ws, 6) == [5]  # KPI: total real de dormidos, no las filas mostradas


# ── Exportación genérica de resultados de tools ─────────────────────────────


@pytest.mark.parametrize(
    ("key", "values", "expected"),
    [
        ("valor_total", [1.0], ("money", True)),
        ("precio_venta", [1.0], ("money", False)),
        ("costo", [1.0], ("money", False)),
        ("total_facturas", [3], ("integer", False)),
        ("num_documento", [123], ("text", False)),
        ("nit_proveedor", [900111111], ("text", False)),
        ("stock_actual", [2.5], ("quantity", False)),
        ("dias_sin_venta", [120], ("integer", False)),
        ("margen_porcentaje", [12.5], ("percent", False)),
        ("ratio_venta_compra", [1.4], ("number", False)),
        ("fecha", ["2026-12-01"], ("date", False)),
        ("nombre", ["ACEITE"], ("text", False)),
    ],
)
def test_classify_column(key, values, expected):
    assert classify_column(key, values) == expected


def test_extract_tables_flattens_nested_lists_with_parent_labels():
    result = {
        "periodos": [
            {"periodo": "2026-10", "productos": [{"cod_producto": "A", "cantidad": 3}]},
            {"periodo": "2026-11", "productos": [{"cod_producto": "B", "cantidad": 1}]},
        ],
        "sources": [{"source_id": "x"}],
    }
    tables = dict(extract_tables(result))

    assert list(tables) == ["Productos"]
    assert tables["Productos"] == [
        {"periodo": "2026-10", "cod_producto": "A", "cantidad": 3},
        {"periodo": "2026-11", "cod_producto": "B", "cantidad": 1},
    ]


def test_build_report_from_a_cash_closure_like_result():
    result = {
        "fecha": "2026-12-14",
        "ventas_totales": 1500000.0,
        "num_facturas": 42,
        "formas_pago": [
            {"forma_pago": "Efectivo", "monto": 900000.0, "porcentaje": 60.0},
            {"forma_pago": "Transferencia", "monto": 600000.0, "porcentaje": 40.0},
        ],
        "facturas_destacadas": [{"num_documento": "F9", "total_factura": 300000.0}],
        "freshness": [{"domain": "sales", "cutoff_at": "2026-12-14"}],
        "respuesta_fallback": "texto largo",
    }
    report = build_report([("get_cash_closure", {"date": "2026-12-14"}, result)], tenant_name="MotoShop")

    assert report.title == "Cierre de caja"
    assert [c.name for c in report.columns] == ["Forma pago", "Monto", "Porcentaje"]
    assert report.columns[1].total and not report.columns[2].total
    assert report.extra_tables[0].name == "Facturas destacadas"
    assert {"Ventas totales", "Facturas", "Fecha"} <= set(report.summary_metrics)
    assert "sales: 2026-12-14" in report.subtitle
    ws = _sheet(generate_excel(report))
    assert ws.title == "Formas pago"


def test_errors_and_clarifications_are_not_exportable():
    assert not exportable_result("get_compras_periodo", {"error": "boom"})
    assert not exportable_result("get_compras_periodo", {"status": "needs_clarification", "compras": [{"a": 1}]})
    assert not exportable_result("generate_report", {"rows": [{"a": 1}]})
    assert exportable_result("get_compras_periodo", {"compras": [{"num_documento": "C1", "valor": 1.0}]})


# ── Chat: intención de archivo y adjuntos ───────────────────────────────────


@pytest.mark.parametrize(
    ("message", "expected", "fmt"),
    [
        ("pasame en excel los 10 productos mas vendidos de noviembre", True, "excel"),
        ("mandame la hoja de cálculo de ventas de la semana", True, "excel"),
        ("Exportame las ventas en PDF", True, "pdf"),
        ("bájame eso en word", True, "word"),
        ("Dame un reporte de stock", False, "excel"),
        ("¿cuándo se descargó la mercancía del proveedor?", False, "excel"),
        ("quiero bajar el precio del aceite", False, "excel"),
    ],
)
def test_file_intent_detection(message, expected, fmt):
    assert _explicit_file_request(message) is expected
    assert _requested_file_format(message) == fmt


class _Executor:
    def __init__(self, results: dict[str, dict]) -> None:
        self.results = results
        self.calls: list[tuple[str, dict]] = []

    def get_data_freshness(self) -> dict:
        return {
            "fecha_maxima": "2026-12-14",
            "por_tabla": {"silver_fact_compras": "2026-12-14", "silver_fact_ventas": "2026-12-14"},
        }

    def run(self, name: str, args: dict) -> dict:
        self.calls.append((name, args))
        return self.results[name]


class _NoProvider:
    def complete_with_tools(self, *args, **kwargs):
        raise AssertionError("la ruta determinista no debe llamar al LLM")


class _ScriptedLLM:
    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        self.calls = 0
        self.seen_tool_messages: list[dict] = []

    def complete_with_tools(self, messages, tools, *, max_tokens):
        self.calls += 1
        if self.calls == 1:
            return {"text": "", "tool_calls": [
                {"id": "c1", "function": {"name": self.tool_name, "arguments": "{\"days\": 90}"}}
            ]}
        self.seen_tool_messages = [m for m in messages if m.get("role") == "tool"]
        return {"text": "Estos son los lotes por vencer.", "tool_calls": []}


def _chat(llm, executor, names) -> QAChat:
    return QAChat(
        llm, ConversationManager(), executor,
        [{"function": {"name": name}} for name in names],
        tenant_id="motoshop", user_id="tester", repository=InMemoryConversationRepository(),
    )


_PURCHASES = {
    "status": "complete",
    "respuesta_fallback": "Compras de noviembre: 2 documentos.",
    "compras": [
        {"num_documento": "C1", "nombre_proveedor": "ATMOPEL", "valor_total": 120000.0},
        {"num_documento": "C2", "nombre_proveedor": "YAMAHA", "valor_total": 80000.0},
    ],
    "sources": [],
    "freshness": [{"domain": "purchases", "cutoff_at": "2026-12-14", "status": "current"}],
}


def test_deterministic_route_attaches_the_file_it_was_asked_for(report_storage):
    executor = _Executor({"get_compras_periodo": _PURCHASES})
    chat = _chat(_NoProvider(), executor, {"get_compras_periodo", "get_top_compras_periodos"})

    reply = chat.chat("exportame a excel las compras de noviembre")

    assert executor.calls[0][0] == "get_compras_periodo"
    assert len(reply["attachments"]) == 1
    assert reply["attachments"][0]["format"] == "excel"
    assert "Archivo adjunto" in reply["text"]
    record = report_storage.get_report(reply["attachments"][0]["download_url"].rsplit("/", 1)[-1])
    ws = _sheet(record.file_path.read_bytes())
    header = _find_row(ws, "Documento")
    assert _row_values(ws, header + 1) == ["C1", "ATMOPEL", 120000]


def test_deterministic_route_without_file_intent_stays_text_only(report_storage):
    executor = _Executor({"get_compras_periodo": _PURCHASES})
    chat = _chat(_NoProvider(), executor, {"get_compras_periodo"})

    reply = chat.chat("muéstrame las compras de noviembre")

    assert reply["attachments"] == []
    assert not list(report_storage.base_dir.glob("rep_*"))


_EXPIRY = {
    "status": "complete",
    "lotes": [{"cod_producto": "M1", "lote": "L-9", "fecha_vencimiento": "2027-01-10", "cantidad": 4}],
    "sources": [],
    "freshness": [],
}


def test_llm_answer_from_a_query_tool_gets_the_file_attached(report_storage):
    llm = _ScriptedLLM("get_expiry_alerts")
    executor = _Executor({"get_expiry_alerts": _EXPIRY})
    chat = _chat(llm, executor, {"get_expiry_alerts", "generate_report"})

    reply = chat.chat("pasame en excel los productos por vencer")

    assert len(reply["attachments"]) == 1
    assert reply["text"].startswith("Estos son los lotes por vencer.")
    assert "Archivo adjunto" in reply["text"]
    tool_payload = json.loads(llm.seen_tool_messages[0]["content"])
    assert "archivo_para_el_usuario" in tool_payload


def test_llm_answer_without_file_intent_attaches_nothing(report_storage):
    llm = _ScriptedLLM("get_expiry_alerts")
    executor = _Executor({"get_expiry_alerts": _EXPIRY})
    chat = _chat(llm, executor, {"get_expiry_alerts"})

    reply = chat.chat("¿qué productos están por vencer?")

    assert reply["attachments"] == []
    assert "archivo_para_el_usuario" not in json.loads(llm.seen_tool_messages[0]["content"])


class _TextOnlyLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete_with_tools(self, messages, tools, **kwargs):
        self.calls += 1
        return {"text": "Listo, te dejo el archivo.", "tool_calls": []}


def test_file_request_after_a_query_exports_what_the_user_saw(report_storage):
    """"Pasame eso en Excel" repite la consulta anterior con sus argumentos."""
    executor = _Executor({"get_compras_periodo": _PURCHASES})
    llm = _TextOnlyLLM()
    repo = InMemoryConversationRepository()
    chat = QAChat(
        llm, ConversationManager(), executor,
        [{"function": {"name": "get_compras_periodo"}}, {"function": {"name": "get_top_compras_periodos"}}],
        tenant_id="motoshop", user_id="tester", repository=repo,
    )
    first = chat.chat("cuáles son las compras de noviembre?")
    assert first["attachments"] == []
    first_args = executor.calls[0][1]

    second = chat.chat("pasame eso en excel", conversation_id=first["conversation_id"])

    # El mensaje solo pide el archivo: se decide en código, sin llamar al modelo.
    assert llm.calls == 0
    assert executor.calls[1] == ("get_compras_periodo", first_args)
    assert len(second["attachments"]) == 1
    assert "mismos datos de mi respuesta anterior" in second["text"]
    assert "Archivo adjunto" in second["text"]
