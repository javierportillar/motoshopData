"""Generadores deterministas de reportes en Excel, PDF y Word con diseño de marca.

Cada columna declara su tipo (texto, dinero, cantidad, entero, porcentaje,
fecha o número): el formato y la fila TOTAL salen de ese tipo, nunca del
nombre de la columna. Las columnas sin tipo se infieren de sus valores y
nunca se totalizan.
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

import docx
import openpyxl
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, TableStyle
from reportlab.platypus import Table as PdfTable

ColumnKind = Literal["text", "money", "quantity", "integer", "percent", "date", "number"]
NUMERIC_KINDS = frozenset({"money", "quantity", "integer", "percent", "number"})


@dataclass
class ReportColumn:
    """Columna tipada. ``total`` solo debe activarse en columnas aditivas."""

    name: str
    kind: ColumnKind = "text"
    total: bool = False


@dataclass
class ReportMetric:
    """KPI tipado: se escribe como número con formato, no como texto."""

    value: Any
    kind: ColumnKind = "text"


@dataclass
class ReportTable:
    """Tabla adicional; en Excel va en su propia hoja."""

    name: str
    columns: list[ReportColumn | str]
    rows: list[list[Any]]
    title: str | None = None


@dataclass
class ReportData:
    title: str
    subtitle: str
    tenant_name: str
    brand_color: str = "#7B1818"
    columns: list[ReportColumn | str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    summary_metrics: dict[str, Any] = field(default_factory=dict)
    sheet_name: str | None = None
    extra_tables: list[ReportTable] = field(default_factory=list)
    notes: list[tuple[str, str]] = field(default_factory=list)


# ── Normalización compartida ─────────────────────────────────────────────────

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_SHEET_FORBIDDEN = re.compile(r"[\[\]:*?/\\]")
_WHITESPACE = re.compile(r"\s+")


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    clean = (hex_color or "").lstrip("#")
    if len(clean) != 6 or any(c not in "0123456789abcdefABCDEF" for c in clean):
        clean = "7B1818"
    return tuple(int(clean[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _brand_hex(hex_color: str) -> str:
    r, g, b = _hex_to_rgb(hex_color)
    return f"{r:02X}{g:02X}{b:02X}"


def clean_text(value: Any) -> str:
    """Texto seguro para cualquier formato: sin caracteres de control ni saltos.

    Los datos del ERP traen códigos con saltos de línea y caracteres de control
    que openpyxl rechaza; un solo valor sucio no debe tumbar el reporte entero.
    """
    text = "" if value is None else str(value)
    text = ILLEGAL_CHARACTERS_RE.sub("", text)
    return _WHITESPACE.sub(" ", text).strip()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and not (
        isinstance(value, float) and (math.isnan(value) or math.isinf(value))
    )


def _to_number(value: Any) -> float | None:
    if _is_number(value):
        return float(value)
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return number if not (math.isnan(number) or math.isinf(number)) else None
    return None


def _to_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and _ISO_DATE.match(value.strip()):
        try:
            return datetime.fromisoformat(value.strip()[:10]).date()
        except ValueError:
            return None
    return None


def coerce_value(value: Any, kind: ColumnKind) -> Any:
    """Convierte un valor al tipo de su columna; lo que no encaja queda como texto."""
    if value is None or value == "":
        return None
    if kind == "text":
        return clean_text(value)
    if kind == "date":
        parsed = _to_date(value)
        return parsed if parsed is not None else clean_text(value)
    number = _to_number(value)
    if number is None:
        return clean_text(value)
    if kind == "integer":
        return int(round(number))
    return number


def _infer_kind(values: list[Any]) -> ColumnKind:
    present = [v for v in values if v is not None and v != ""]
    if not present:
        return "text"
    if all(isinstance(v, (date, datetime)) for v in present):
        return "date"
    if all(_is_number(v) for v in present):
        if all(isinstance(v, int) for v in present):
            return "integer"
        return "number"
    return "text"


def _unique_names(names: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    result = []
    for raw in names:
        name = clean_text(raw) or "Columna"
        count = seen.get(name.lower(), 0)
        seen[name.lower()] = count + 1
        result.append(name if count == 0 else f"{name} ({count + 1})")
    return result


def normalize_columns(columns: list[ReportColumn | str], rows: list[list[Any]]) -> list[ReportColumn]:
    """Acepta nombres sueltos (compatibilidad) o columnas tipadas."""
    width = max([len(columns)] + [len(r) for r in rows]) if (columns or rows) else 0
    normalized: list[ReportColumn] = []
    for index in range(width):
        spec = columns[index] if index < len(columns) else f"Columna {index + 1}"
        if isinstance(spec, ReportColumn):
            normalized.append(ReportColumn(spec.name, spec.kind, spec.total and spec.kind in NUMERIC_KINDS))
        else:
            values = [r[index] for r in rows if index < len(r)]
            normalized.append(ReportColumn(str(spec), _infer_kind(values), False))
    for column, name in zip(normalized, _unique_names([c.name for c in normalized]), strict=True):
        column.name = name
    return normalized


def normalize_rows(columns: list[ReportColumn], rows: list[list[Any]]) -> list[list[Any]]:
    width = len(columns)
    return [
        [coerce_value(row[i] if i < len(row) else None, columns[i].kind) for i in range(width)]
        for row in rows
    ]


def column_totals(columns: list[ReportColumn], rows: list[list[Any]]) -> dict[int, float]:
    totals: dict[int, float] = {}
    for index, column in enumerate(columns):
        if not column.total:
            continue
        totals[index] = sum(row[index] for row in rows if _is_number(row[index]))
    return totals


def _all_integral(values: list[Any]) -> bool:
    return all(float(v).is_integer() for v in values if _is_number(v))


# ── Formato de texto (PDF / Word) ────────────────────────────────────────────


def _co_number(value: float, decimals: int) -> str:
    text = f"{value:,.{decimals}f}"
    text = text.replace(",", "§").replace(".", ",").replace("§", ".")
    if decimals and "," in text:
        text = text.rstrip("0").rstrip(",")
    return text


def format_value(value: Any, kind: ColumnKind) -> str:
    """Formato es-CO legible para PDF y Word."""
    if value is None or value == "":
        return ""
    if kind == "date":
        parsed = _to_date(value)
        return parsed.strftime("%d/%m/%Y") if parsed else clean_text(value)
    if kind in NUMERIC_KINDS and _is_number(value):
        number = float(value)
        if kind == "money":
            return f"${_co_number(number, 0)}"
        if kind == "integer":
            return _co_number(round(number), 0)
        if kind == "percent":
            return f"{_co_number(number, 1)} %"
        return _co_number(number, 0 if number.is_integer() else 2)
    return clean_text(value)


def _metric_parts(value: Any) -> tuple[Any, ColumnKind]:
    if isinstance(value, ReportMetric):
        return value.value, value.kind
    return value, "text"


# ── Excel Generator (.xlsx) ──────────────────────────────────────────────────

_EXCEL_FORMATS = {
    "money": '"$"#,##0',
    "integer": "#,##0",
    "percent": '0.0"%"',
    "date": "dd/mm/yyyy",
}
_MAX_COL_WIDTH = 50
_MIN_COL_WIDTH = 9
_WIDTH_SAMPLE_ROWS = 500


def _excel_format(kind: ColumnKind, values: list[Any]) -> str | None:
    if kind in _EXCEL_FORMATS:
        return _EXCEL_FORMATS[kind]
    if kind in {"quantity", "number"}:
        return "#,##0" if _all_integral(values) else "#,##0.00"
    return None


def safe_sheet_title(name: str | None, used: set[str]) -> str:
    base = _WHITESPACE.sub(" ", _SHEET_FORBIDDEN.sub(" ", clean_text(name or ""))).strip(" '") or "Datos"
    base = base[:31].strip() or "Datos"
    candidate, counter = base, 2
    while candidate.lower() in used:
        suffix = f" {counter}"
        candidate = f"{base[: 31 - len(suffix)].strip()}{suffix}"
        counter += 1
    used.add(candidate.lower())
    return candidate


def _set_text(cell, value: Any) -> None:
    """Escribe texto que nunca se interpreta como fórmula."""
    cell.value = value
    if isinstance(value, str) and value.startswith("="):
        cell.data_type = "s"


def _display_len(value: Any, kind: ColumnKind) -> int:
    return len(format_value(value, kind)) if value is not None else 0


class _ExcelStyles:
    def __init__(self, brand_color: str) -> None:
        brand = _brand_hex(brand_color)
        self.header_fill = PatternFill(start_color=brand, end_color=brand, fill_type="solid")
        self.header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        self.company_font = Font(name="Calibri", size=11, bold=True, color=brand)
        self.title_font = Font(name="Calibri", size=16, bold=True, color="1E293B")
        self.subtitle_font = Font(name="Calibri", size=10, italic=True, color="64748B")
        self.metric_label_font = Font(name="Calibri", size=9, bold=True, color="64748B")
        self.metric_value_font = Font(name="Calibri", size=12, bold=True, color="0F172A")
        self.body_font = Font(name="Calibri", size=10)
        self.total_font = Font(name="Calibri", size=11, bold=True, color="0F172A")
        self.metric_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
        thin = Side(style="thin", color="E2E8F0")
        self.thin_border = Border(left=thin, right=thin, top=thin, bottom=thin)
        self.total_border = Border(
            top=Side(style="thin", color="0F172A"), bottom=Side(style="double", color="0F172A")
        )


def _write_table_sheet(
    ws,
    *,
    styles: _ExcelStyles,
    header_lines: list[tuple[str, Font]],
    metrics: dict[str, Any],
    columns: list[ReportColumn],
    rows: list[list[Any]],
    table_name: str,
) -> None:
    ws.sheet_view.showGridLines = False
    current_row = 1
    for text, font in header_lines:
        cell = ws.cell(row=current_row, column=1)
        _set_text(cell, clean_text(text))
        cell.font = font
        current_row += 1
    current_row += 1

    widths = [max(_MIN_COL_WIDTH, len(c.name) + 4) for c in columns]

    # KPIs en horizontal: etiqueta arriba, valor tipado abajo.
    if metrics:
        for offset, (label, raw) in enumerate(metrics.items()):
            value, kind = _metric_parts(raw)
            value = coerce_value(value, kind)
            label_cell = ws.cell(row=current_row, column=offset + 1)
            _set_text(label_cell, clean_text(label))
            label_cell.font = styles.metric_label_font
            label_cell.fill = styles.metric_fill
            label_cell.border = styles.thin_border
            value_cell = ws.cell(row=current_row + 1, column=offset + 1)
            _set_text(value_cell, value)
            value_cell.font = styles.metric_value_font
            value_cell.border = styles.thin_border
            number_format = _excel_format(kind, [value])
            if number_format and kind != "text":
                value_cell.number_format = number_format
            if offset >= len(widths):
                widths.append(_MIN_COL_WIDTH)
            widths[offset] = max(
                widths[offset], len(clean_text(label)) + 2, _display_len(value, kind) + 3
            )
        current_row += 3

    header_row = current_row
    for index, column in enumerate(columns, start=1):
        cell = ws.cell(row=header_row, column=index)
        _set_text(cell, column.name)
        cell.font = styles.header_font
        cell.fill = styles.header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = styles.thin_border

    formats = [
        _excel_format(column.kind, [r[i] for r in rows]) for i, column in enumerate(columns)
    ]
    for row_values in rows:
        current_row += 1
        for index, (column, value) in enumerate(zip(columns, row_values, strict=False), start=1):
            cell = ws.cell(row=current_row, column=index)
            _set_text(cell, value)
            cell.font = styles.body_font
            cell.border = styles.thin_border
            if formats[index - 1] and value is not None and not isinstance(value, str):
                cell.number_format = formats[index - 1]
            if column.kind in NUMERIC_KINDS:
                cell.alignment = Alignment(horizontal="right")
    for row_values in rows[:_WIDTH_SAMPLE_ROWS]:
        for index, (column, value) in enumerate(zip(columns, row_values, strict=False)):
            widths[index] = max(widths[index], _display_len(value, column.kind) + 2)

    if rows:
        last_col = get_column_letter(len(columns))
        table = Table(displayName=table_name, ref=f"A{header_row}:{last_col}{current_row}")
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleLight1", showRowStripes=True, showColumnStripes=False
        )
        ws.add_table(table)

        totals = column_totals(columns, rows)
        if totals:
            current_row += 1
            label_index = next(
                (i for i in range(len(columns)) if i not in totals), None
            )
            if label_index is not None:
                label_cell = ws.cell(row=current_row, column=label_index + 1, value="TOTAL")
                label_cell.font = styles.total_font
            for index in range(len(columns)):
                cell = ws.cell(row=current_row, column=index + 1)
                cell.border = styles.total_border
                if index in totals:
                    cell.value = totals[index]
                    cell.font = styles.total_font
                    cell.alignment = Alignment(horizontal="right")
                    total_format = _excel_format(columns[index].kind, [totals[index]])
                    if total_format:
                        cell.number_format = total_format
                    widths[index] = max(
                        widths[index], _display_len(totals[index], columns[index].kind) + 3
                    )
    else:
        empty = ws.cell(row=header_row + 1, column=1, value="Sin datos para los filtros y el período pedidos.")
        empty.font = styles.subtitle_font

    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(index)].width = min(_MAX_COL_WIDTH, width)
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = f"{header_row}:{header_row}"


def _write_notes_sheet(ws, report: ReportData, styles: _ExcelStyles) -> None:
    ws.sheet_view.showGridLines = False
    title = ws.cell(row=1, column=1, value="Acerca de este reporte")
    title.font = styles.title_font
    rows = [("Empresa", report.tenant_name), ("Reporte", report.title), ("Detalle", report.subtitle)]
    rows.extend(report.notes)
    for offset, (label, detail) in enumerate(rows, start=3):
        label_cell = ws.cell(row=offset, column=1)
        _set_text(label_cell, clean_text(label))
        label_cell.font = styles.metric_label_font
        label_cell.alignment = Alignment(vertical="top")
        detail_cell = ws.cell(row=offset, column=2)
        _set_text(detail_cell, ILLEGAL_CHARACTERS_RE.sub("", str(detail or "")).strip())
        detail_cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 100


def generate_excel(report: ReportData) -> bytes:
    styles = _ExcelStyles(report.brand_color)
    wb = openpyxl.Workbook()
    used_titles: set[str] = set()

    columns = normalize_columns(report.columns, report.rows)
    rows = normalize_rows(columns, report.rows)
    ws = wb.active
    ws.title = safe_sheet_title(report.sheet_name or report.title, used_titles)
    _write_table_sheet(
        ws,
        styles=styles,
        header_lines=[
            (report.tenant_name.upper(), styles.company_font),
            (report.title, styles.title_font),
            (report.subtitle, styles.subtitle_font),
        ],
        metrics=report.summary_metrics,
        columns=columns,
        rows=rows,
        table_name="Tabla1",
    )

    for index, extra in enumerate(report.extra_tables, start=2):
        extra_columns = normalize_columns(extra.columns, extra.rows)
        extra_rows = normalize_rows(extra_columns, extra.rows)
        sheet = wb.create_sheet(safe_sheet_title(extra.name, used_titles))
        _write_table_sheet(
            sheet,
            styles=styles,
            header_lines=[
                (report.tenant_name.upper(), styles.company_font),
                (extra.title or extra.name, styles.title_font),
                (report.subtitle, styles.subtitle_font),
            ],
            metrics={},
            columns=extra_columns,
            rows=extra_rows,
            table_name=f"Tabla{index}",
        )

    _write_notes_sheet(wb.create_sheet(safe_sheet_title("Acerca de este reporte", used_titles)), report, styles)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── PDF Generator (.pdf) ─────────────────────────────────────────────────────


def _pdf_col_widths(columns: list[ReportColumn], available: float) -> list[float]:
    weights = [1.2 if c.kind in NUMERIC_KINDS or c.kind == "date" else 2.2 for c in columns]
    text_indexes = [i for i, c in enumerate(columns) if c.kind == "text"]
    if len(text_indexes) >= 2:
        weights[text_indexes[1]] = 3.6  # normalmente el nombre del producto
    total = sum(weights) or 1
    return [available * w / total for w in weights]


def generate_pdf(report: ReportData) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=letter, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36
    )

    styles = getSampleStyleSheet()
    r, g, b = _hex_to_rgb(report.brand_color)
    brand_col = colors.Color(r / 255.0, g / 255.0, b / 255.0)

    title_style = ParagraphStyle(
        "ReportTitle", parent=styles["Heading1"], fontName="Helvetica-Bold", fontSize=18,
        leading=22, textColor=colors.HexColor("#0F172A"), spaceAfter=4,
    )
    section_style = ParagraphStyle(
        "SectionTitle", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=12,
        leading=15, textColor=colors.HexColor("#0F172A"), spaceBefore=12, spaceAfter=6,
    )
    company_style = ParagraphStyle(
        "CompanyHeader", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=11,
        leading=14, textColor=brand_col, spaceAfter=2,
    )
    subtitle_style = ParagraphStyle(
        "ReportSubtitle", parent=styles["Normal"], fontName="Helvetica-Oblique", fontSize=9,
        leading=12, textColor=colors.HexColor("#64748B"), spaceAfter=14,
    )
    th_style = ParagraphStyle(
        "THStyle", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=9, leading=11,
        textColor=colors.white, alignment=1,
    )
    td_style = ParagraphStyle(
        "TDStyle", parent=styles["Normal"], fontName="Helvetica", fontSize=8, leading=10,
        textColor=colors.HexColor("#1E293B"),
    )
    td_num_style = ParagraphStyle("TDNumStyle", parent=td_style, alignment=2)
    td_total_style = ParagraphStyle("TDTotalStyle", parent=td_num_style, fontName="Helvetica-Bold")
    note_style = ParagraphStyle(
        "NoteStyle", parent=styles["Normal"], fontName="Helvetica", fontSize=8, leading=10,
        textColor=colors.HexColor("#475569"),
    )

    def esc(value: Any) -> str:
        return (
            clean_text(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )

    def table_flowable(columns: list[ReportColumn], rows: list[list[Any]]) -> PdfTable:
        data = [[Paragraph(esc(c.name), th_style) for c in columns]]
        for row in rows:
            data.append([
                Paragraph(
                    esc(format_value(value, column.kind)),
                    td_num_style if column.kind in NUMERIC_KINDS else td_style,
                )
                for column, value in zip(columns, row, strict=False)
            ])
        totals = column_totals(columns, rows)
        if totals and rows:
            label_index = next((i for i in range(len(columns)) if i not in totals), None)
            data.append([
                Paragraph(format_value(totals[i], columns[i].kind), td_total_style)
                if i in totals
                else Paragraph("<b>TOTAL</b>" if i == label_index else "", td_style)
                for i in range(len(columns))
            ])
        widths = _pdf_col_widths(columns, 540)
        flow = PdfTable(data, colWidths=widths, repeatRows=1)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), brand_col),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        if totals and rows:
            style.append(("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor("#0F172A")))
        flow.setStyle(TableStyle(style))
        return flow

    elements: list[Any] = [
        Paragraph(esc(report.tenant_name.upper()), company_style),
        Paragraph(esc(report.title), title_style),
        Paragraph(esc(report.subtitle), subtitle_style),
    ]

    if report.summary_metrics:
        kpi_data = []
        for label, raw in report.summary_metrics.items():
            value, kind = _metric_parts(raw)
            kpi_data.append([
                Paragraph(f"<b>{esc(label)}</b>", ParagraphStyle("KPIKey", parent=styles["Normal"], fontSize=8, textColor=colors.HexColor("#64748B"))),
                Paragraph(f"<b>{esc(format_value(coerce_value(value, kind), kind))}</b>", ParagraphStyle("KPIVal", parent=styles["Normal"], fontSize=10, textColor=brand_col)),
            ])
        kpi_table = PdfTable(kpi_data, colWidths=[170, 200])
        kpi_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        elements.extend([kpi_table, Spacer(1, 14)])

    columns = normalize_columns(report.columns, report.rows)
    elements.append(table_flowable(columns, normalize_rows(columns, report.rows)))

    for extra in report.extra_tables:
        extra_columns = normalize_columns(extra.columns, extra.rows)
        elements.append(Paragraph(esc(extra.title or extra.name), section_style))
        elements.append(table_flowable(extra_columns, normalize_rows(extra_columns, extra.rows)))

    if report.notes:
        elements.append(Paragraph("Acerca de este reporte", section_style))
        for label, detail in report.notes:
            elements.append(Paragraph(f"<b>{esc(label)}:</b> {esc(detail)}", note_style))

    def add_footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#94A3B8"))
        canvas.drawRightString(
            doc.pagesize[0] - 36, 20,
            f"Página {d.page} · Sistema de Inteligencia de Negocio {clean_text(report.tenant_name)}",
        )
        canvas.drawString(36, 20, "Confidencial · Datos del corte indicado")
        canvas.restoreState()

    doc.build(elements, onFirstPage=add_footer, onLaterPages=add_footer)
    return buf.getvalue()


# ── Word Generator (.docx) ───────────────────────────────────────────────────


def _set_cell_background(cell, hex_color: str):
    tc_pr = cell._element.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color.lstrip("#"))
    tc_pr.append(shd)


def _word_run(paragraph, text: str, *, size: float, bold: bool = False, italic: bool = False, color: RGBColor | None = None):
    run = paragraph.add_run(text)
    run.font.name = "Calibri"
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.italic = italic
    if color is not None:
        run.font.color.rgb = color
    return run


def _word_table(doc, columns: list[ReportColumn], rows: list[list[Any]], brand_hex: str) -> None:
    totals = column_totals(columns, rows) if rows else {}
    table = doc.add_table(rows=1 + len(rows) + (1 if totals else 0), cols=max(len(columns), 1))
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, column in enumerate(columns):
        cell = table.rows[0].cells[i]
        _set_cell_background(cell, brand_hex)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _word_run(p, column.name, size=10, bold=True, color=RGBColor(255, 255, 255))
    for r_idx, row in enumerate(rows):
        cells = table.rows[r_idx + 1].cells
        background = "F8FAFC" if r_idx % 2 == 1 else "FFFFFF"
        for c_idx, (column, value) in enumerate(zip(columns, row, strict=False)):
            _set_cell_background(cells[c_idx], background)
            p = cells[c_idx].paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.RIGHT if column.kind in NUMERIC_KINDS else WD_ALIGN_PARAGRAPH.LEFT
            _word_run(p, format_value(value, column.kind), size=9, color=RGBColor(30, 41, 59))
    if totals:
        cells = table.rows[-1].cells
        label_index = next((i for i in range(len(columns)) if i not in totals), None)
        for i, column in enumerate(columns):
            p = cells[i].paragraphs[0]
            if i in totals:
                p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                _word_run(p, format_value(totals[i], column.kind), size=9, bold=True)
            elif i == label_index:
                _word_run(p, "TOTAL", size=9, bold=True)


def generate_word(report: ReportData) -> bytes:
    doc = docx.Document()
    for section in doc.sections:
        section.top_margin = Inches(0.8)
        section.bottom_margin = Inches(0.8)
        section.left_margin = Inches(0.8)
        section.right_margin = Inches(0.8)

    r, g, b = _hex_to_rgb(report.brand_color)
    brand_rgb = RGBColor(r, g, b)
    brand_hex = _brand_hex(report.brand_color)

    p = doc.add_paragraph()
    _word_run(p, clean_text(report.tenant_name).upper(), size=11, bold=True, color=brand_rgb)
    p.paragraph_format.space_after = Pt(2)
    p = doc.add_paragraph()
    _word_run(p, clean_text(report.title), size=18, bold=True, color=RGBColor(15, 23, 42))
    p.paragraph_format.space_after = Pt(2)
    p = doc.add_paragraph()
    _word_run(p, clean_text(report.subtitle), size=10, italic=True, color=RGBColor(100, 116, 139))
    p.paragraph_format.space_after = Pt(14)

    if report.summary_metrics:
        p = doc.add_paragraph()
        _word_run(p, "Resumen", size=12, bold=True)
        kpi_table = doc.add_table(rows=len(report.summary_metrics), cols=2)
        kpi_table.alignment = WD_TABLE_ALIGNMENT.LEFT
        for idx, (label, raw) in enumerate(report.summary_metrics.items()):
            value, kind = _metric_parts(raw)
            cell_k, cell_v = kpi_table.rows[idx].cells
            _set_cell_background(cell_k, "F8FAFC")
            _word_run(cell_k.paragraphs[0], clean_text(label), size=9, bold=True, color=RGBColor(71, 85, 105))
            _word_run(cell_v.paragraphs[0], format_value(coerce_value(value, kind), kind), size=11, bold=True, color=brand_rgb)
        doc.add_paragraph().paragraph_format.space_after = Pt(10)

    columns = normalize_columns(report.columns, report.rows)
    _word_table(doc, columns, normalize_rows(columns, report.rows), brand_hex)

    for extra in report.extra_tables:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(12)
        _word_run(p, clean_text(extra.title or extra.name), size=12, bold=True)
        extra_columns = normalize_columns(extra.columns, extra.rows)
        _word_table(doc, extra_columns, normalize_rows(extra_columns, extra.rows), brand_hex)

    if report.notes:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(12)
        _word_run(p, "Acerca de este reporte", size=12, bold=True)
        for label, detail in report.notes:
            p = doc.add_paragraph()
            _word_run(p, f"{clean_text(label)}: ", size=8, bold=True, color=RGBColor(71, 85, 105))
            _word_run(p, clean_text(detail), size=8, color=RGBColor(71, 85, 105))

    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(12)
    _word_run(
        p,
        f"Documento confidencial generado por el Asistente IA de {clean_text(report.tenant_name)}.",
        size=8, italic=True, color=RGBColor(148, 163, 184),
    )

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
