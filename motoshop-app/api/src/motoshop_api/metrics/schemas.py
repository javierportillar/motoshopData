"""Schemas Pydantic para los endpoints /metrics/*.

Contrato entre Track T (PWA) y Track A (Gold marts). Dev A construye
los marts con exactamente estos campos. Dev T los consume.

Cuando los marts reales no estén disponibles, FakeMetricsRepo
devuelve datos realistas de demo.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

# ── Shared ────────────────────────────────────────────────────────────────

class TopSkuItem(BaseModel):
    cod_producto: str
    nom_producto: str
    cantidad_total: float
    valor_total: float
    porcentaje_ingreso: float | None = None
    # V1.15: unidad de medida del producto (UNIDAD, GRAMO, KILO, etc.)
    # Necesaria para distinguir "1310 g de maní" de "5 u de aceite".
    # Default "u" si la dimensión no tiene presentación cargada.
    unidad_medida: str = "u"
    presentacion: str | None = None


class BodegaItem(BaseModel):
    cod_bodega: str
    nom_bodega: str
    cantidad: float
    porcentaje: float


class DormidoItem(BaseModel):
    cod_producto: str
    nom_producto: str
    ultima_compra: str | None = None
    ultima_venta: str | None = None
    dias_sin_venta: int
    stock_actual: float | None = None


class CohorteItem(BaseModel):
    cohorte_mes: str               # YYYY-MM, mes de primera compra
    mes_observacion: str           # YYYY-MM, mes observado
    num_clientes: int
    ticket_promedio: float
    tasa_recurrencia: float | None = None  # % que compró otra vez
    muestra_pequena: bool = False  # True si num_clientes < 5, para advertencia en frontend


class AbcBucket(BaseModel):
    categoria: str                 # A / B / C
    num_skus: int
    valor_total: float
    porcentaje_ingreso: float


# ── Sales Daily / Monthly / Historical ───────────────────────────────────

class SalesDailyItem(BaseModel):
    sku: str
    nombre: str
    cantidad: float
    valor: float


class SalesDailyResponse(BaseModel):
    date: str
    total_ventas: float
    total_facturas: int
    productos_vendidos: list[SalesDailyItem]


class SalesDailyMonthDay(BaseModel):
    date: date
    day: int
    sales: float
    invoices: int
    avg_ticket: float
    accumulated: float


class SalesDailyMonthResponse(BaseModel):
    month: str
    days: list[SalesDailyMonthDay]
    total_days_with_sales: int
    as_of_business_date: date | None


class SalesSummaryV2PreviousWindow(BaseModel):
    from_date: date | None = Field(alias="from")
    to: date | None
    amount: float
    delta_pct: float | None


class SalesSummaryV2PreviousYear(BaseModel):
    year: int
    same_day_window_amount: float
    full_month_amount: float
    delta_same_window_pct: float | None


class SalesSummaryV2Response(BaseModel):
    business_month: str | None
    max_sales_date: date | None
    as_of_business_date: date | None
    current_month_accumulated: float
    current_month_days_with_sales: int
    previous_month_same_window: SalesSummaryV2PreviousWindow
    same_month_previous_years: list[SalesSummaryV2PreviousYear]
    ticket_promedio: float
    num_facturas: int


# ── Sales Day Detail (V1.9 — popup detallado por día) ─────────────────────

class SalesHourBucket(BaseModel):
    """Ventas agregadas por hora del día (0-23)."""
    hour: int
    total_ventas: float
    num_facturas: int
    ticket_promedio: float


class VendedorDayItem(BaseModel):
    """Vendedor con sus ventas del día/mes."""
    nombre_vendedor: str
    nit_vendedor: str | None = None
    total_ventas: float
    num_facturas: int
    porcentaje: float | None = None  # % del total


class FormaPagoItem(BaseModel):
    """Forma de pago con su volumen."""
    cod_formapago: str
    nombre: str  # Etiqueta legible
    total_ventas: float
    num_facturas: int
    porcentaje: float


class DayComparativa(BaseModel):
    """Comparativa de un día contra otro periodo (semana, mes, año)."""
    label: str  # "semana pasada", "mes pasado", "año pasado"
    fecha_comparada: str
    total_ventas: float
    delta_porcentaje: float | None  # null si el comparado fue 0


class SalesDayDetailResponse(BaseModel):
    """Detalle completo de un día específico para el popup del calendario."""
    date: str
    # KPIs principales
    total_ventas: float
    total_facturas: int
    ticket_promedio: float
    margen_bruto: float  # total_ventas - sum(costo)
    margen_porcentaje: float | None  # null si total_ventas == 0
    items_por_factura: float  # promedio
    ticket_mas_alto: float
    # Distribución horaria
    distribucion_horaria: list[SalesHourBucket]
    hora_pico: int | None  # hora con más ventas
    # Productos top del día (hasta 30)
    productos_top: list[SalesDailyItem]
    # Vendedores del día
    vendedores_top: list[VendedorDayItem]
    # Forma de pago breakdown
    formas_pago: list[FormaPagoItem]
    # Comparativas
    comparativas: list[DayComparativa]


# ── Sales Month Detail (V1.9 — detalle enriquecido del mes) ────────────────

class SalesMonthDetailResponse(BaseModel):
    """Detalle enriquecido del mes: complementa a sales-summary."""
    month: str
    # Métricas de rentabilidad
    margen_bruto: float
    margen_porcentaje: float | None
    # Vendedores top
    vendedores_top: list[VendedorDayItem]
    # Forma de pago breakdown
    formas_pago: list[FormaPagoItem]
    # Mejores y peores días del mes
    mejor_dia: dict | None  # {"date": "YYYY-MM-DD", "total_ventas": ..., "num_facturas": ...}
    peor_dia: dict | None
    # Productos en aceleración / desaceleración vs mes anterior
    aceleradores: list[TopSkuItem]  # top 3 que más crecieron
    frenadores: list[TopSkuItem]    # top 3 que más cayeron


# ── Cash Closure (V1.9.1 — cierre de caja del día) ────────────────────────

class CashClosureFormaPago(BaseModel):
    """Forma de pago dentro del cierre del día (con ticket promedio)."""
    cod_formapago: str
    nombre: str
    total_ventas: float
    num_facturas: int
    ticket_promedio: float
    porcentaje: float


class DayInvoicePayment(BaseModel):
    cod_formapago: str
    nombre_formapago: str
    valor: float
    referencia: str | None = None
    es_transferencia: bool = False


class CashClosureFactura(BaseModel):
    """Factura individual del cierre."""
    num_documento: str
    cod_clase: str = ""
    prefijo: str | None = None
    hora: str  # HH:MM
    cliente: str
    vendedor: str
    cod_formapago: str
    nombre_formapago: str
    total: float
    pagos: list[DayInvoicePayment] = []


class CashClosureResponse(BaseModel):
    """Cierre de caja del día — tipo Z-report del POS."""
    date: str
    total_dia: float
    total_facturas: int
    formas_pago: list[CashClosureFormaPago]
    facturas: list[CashClosureFactura]
    top_facturas_grandes: list[CashClosureFactura]


# ── Payments History (V1.9.1 — tendencia histórica formas de pago) ────────

class PaymentsHistoryFormaPago(BaseModel):
    cod_formapago: str
    nombre: str


class PaymentsHistoryMonthEntry(BaseModel):
    month: str  # YYYY-MM
    total: float
    formas_pago: list[FormaPagoItem]  # reusamos el schema (con porcentaje)


class PaymentsHistoryMonthSimple(BaseModel):
    """Entrada de serie mensual sin porcentaje (solo total bruto por forma)."""
    cod_formapago: str
    nombre: str
    total_ventas: float


class PaymentsHistoryMonth(BaseModel):
    month: str
    total: float
    formas_pago: list[PaymentsHistoryMonthSimple]


class PaymentsVariacionItem(BaseModel):
    cod_formapago: str
    nombre: str
    pct_actual: float
    pct_seis_meses_atras: float
    delta_puntos: float


class PaymentsHistoryResponse(BaseModel):
    months: int
    formas_pago: list[PaymentsHistoryFormaPago]  # universo de codigos vistos
    series: list[PaymentsHistoryMonth]  # serie mensual stacked
    variacion_seis_meses: list[PaymentsVariacionItem]


# ── Sales Day Invoices (V1.9.2 — facturas con items expandidos) ───────────

class InvoiceItem(BaseModel):
    num_item: int
    cod_producto: str
    nombre: str
    cantidad: float
    valor_unitario: float
    descuento_valor: float
    iva_valor: float
    total_detalle: float
    # V1.10.2: costo y ganancia (costo con fallback a ultima compra)
    costo_unitario: float = 0.0
    costo_total: float = 0.0
    ganancia: float | None = None
    margen_pct: float | None = None
    cod_bodega: str | None = None
    tipo_movimiento: str | None = None
    documento_devolucion: str | None = None


class DayInvoice(BaseModel):
    num_documento: str
    cod_clase: str
    prefijo: str | None = None
    hora: str  # HH:MM
    cliente: str
    vendedor: str
    cod_formapago: str
    nombre_formapago: str
    subtotal: float
    total_descuentos: float
    total_iva: float
    total: float
    total_devoluciones: float = 0.0
    costo_total: float = 0.0
    ganancia: float | None = None
    margen_pct: float | None = None
    items: list[InvoiceItem]
    pagos: list[DayInvoicePayment] = []
    valor_transferencia: float | None = None


class SalesDayInvoicesResponse(BaseModel):
    date: str
    total_facturas: int
    total_dia: float
    total_costo: float = 0.0
    total_ganancia: float | None = None
    total_items: int
    invoices: list[DayInvoice]


class SalesMonthlyResponse(BaseModel):
    month: str
    total_ventas: float
    total_facturas: int
    delta_porcentaje: float | None = None
    productos_top: list[TopSkuItem]
    # V1.33: total de SKUs distintos vendidos en el mes (para que el front sepa
    # cuántos hay más allá del preview de `productos_top` y muestre "Ver todos").
    total_productos: int = 0


class SalesHistoricalResponse(BaseModel):
    total_ventas: float
    total_facturas: int
    meses: list[SalesTrendItem]
    fecha_primera_venta: str | None = None


# ── Stable monthly sales forecast ────────────────────────────────────────

class SalesForecastCurrentMonth(BaseModel):
    month: str
    observed_amount: float
    projected_amount: float
    initial_forecast_amount: float | None = None
    remaining_forecast_amount: float | None = None
    forecast_origin_date: date | None = None
    forecast_status: Literal["issued", "reconstructed", "frozen", "provisional"] | None = None
    vintage_persisted: bool = False
    forecast_model_version: str | None = None
    calibration_version: str | None = None
    daily_rate: float
    days_observed: int
    days_total: int
    confidence: Literal["high", "medium", "low"]


class SalesForecastNextMonth(BaseModel):
    month: str
    projected_amount: float
    initial_forecast_amount: float | None = None
    remaining_forecast_amount: float | None = None
    forecast_origin_date: date | None = None
    forecast_status: Literal["provisional"] | None = None
    forecast_model_version: str | None = None
    calibration_version: str | None = None
    days_total: int
    last_year_same_month: float
    confidence: Literal["high", "medium", "low"]


class SalesForecastHistoryItem(BaseModel):
    month: str
    actual_amount: float
    projected_amount: float
    error_pct: float | None
    days_total: int


class SalesForecastRateWindow(BaseModel):
    start: str
    end: str
    days_with_sales: int


class SalesForecastBacktestAccuracy(BaseModel):
    confidence: Literal["high", "medium", "low"]
    sample_months: int
    median_absolute_error_pct: float | None
    note: str


class SalesForecastStockAdjustedMonth(BaseModel):
    month: str
    observed_amount: float
    projected_amount: float
    days_total: int


class SalesForecastStockAdjusted(BaseModel):
    current_month: SalesForecastStockAdjustedMonth
    next_month: SalesForecastStockAdjustedMonth
    confidence: Literal["high", "medium", "low"]
    confidence_note: str
    inventory_source: str
    no_future_replenishment: bool
    inventory_controlled_skus: int
    uncapped_service_skus: int
    insufficient_evidence_skus: int


class SalesForecastDailyItem(BaseModel):
    date: date
    actual_amount: float | None
    base_projected_amount: float | None
    revised_projected_amount: float | None = None
    stock_adjusted_projected_amount: float | None


class SalesForecastDailyPattern(BaseModel):
    method: Literal["weekday_week_of_month", "flat_daily_fallback"]
    history_days: int
    days_with_sales: int
    seasonal_window_days: int
    note: str


class SalesForecastCalibration(BaseModel):
    status: Literal["calibrated", "baseline_retained", "insufficient_history"]
    training_months: int
    holdout_months: int
    monthly_level_factor: float
    weekday_factors: list[float]
    week_of_month_factors: list[float]
    baseline_wape_pct: float | None = None
    calibrated_wape_pct: float | None = None
    last_training_month: str | None = None
    note: str


class SalesForecastSourceCutoffs(BaseModel):
    sales_date: date | None
    inventory_date: date | None
    purchases_date: date | None


class SalesForecastStaleness(BaseModel):
    as_of_date: date
    sales_days_behind: int | None
    inventory_days_behind: int | None
    purchases_days_behind: int | None
    sales_is_stale: bool
    inventory_is_stale: bool
    purchases_are_stale: bool


class SalesForecastMonthlyResponse(BaseModel):
    current_month: SalesForecastCurrentMonth
    next_month: SalesForecastNextMonth
    history: list[SalesForecastHistoryItem]
    rate_basis: Literal[
        "rolling_90d_complete",
        "previous_month_complete",
        "current_month_run_rate",
    ]
    rate_window: SalesForecastRateWindow | None
    backtest_accuracy: SalesForecastBacktestAccuracy | None = None
    stock_adjusted: SalesForecastStockAdjusted
    daily_series: list[SalesForecastDailyItem]
    daily_pattern: SalesForecastDailyPattern
    calibration: SalesForecastCalibration | None = None
    source_cutoffs: SalesForecastSourceCutoffs
    staleness: SalesForecastStaleness
    business_timezone: str
    model_version: str
    drivers: list[str]


# ── Response models ──────────────────────────────────────────────────────

class SalesSummary(BaseModel):
    business_month: str            # YYYY-MM
    ventas_mes_actual: float
    ventas_mes_anterior: float
    delta_porcentual: float | None = None
    ticket_promedio: float
    num_facturas: int
    top_skus: list[TopSkuItem]


class InventorySummary(BaseModel):
    stock_total: float
    valor_total: float
    num_productos: int
    por_bodega: list[BodegaItem]


class AbcSegmentation(BaseModel):
    business_month: str
    total_skus: int
    total_ingresos: float
    bucket_a: AbcBucket
    bucket_b: AbcBucket
    bucket_c: AbcBucket


class DormidosResponse(BaseModel):
    page: int
    page_size: int
    total: int
    items: list[DormidoItem]
    productos: list[DormidoItem]


class CohortesResponse(BaseModel):
    cohortes: list[CohorteItem]


class SalesTrendItem(BaseModel):
    year: int
    month: int
    total_ventas: float
    num_facturas: int
    ticket_promedio: float


class SalesTrendResponse(BaseModel):
    periods: int
    items: list[SalesTrendItem]


class VendedorItem(BaseModel):
    nit_vendedor: str
    nombre_vendedor: str
    facturas: int
    total_ventas: float
    ticket_promedio: float


class VendedoresSummaryResponse(BaseModel):
    items: list[VendedorItem]


class VendedorCategoriaItem(BaseModel):
    categoria: str
    total: float


class VendedorComparacion(BaseModel):
    actual: float
    anterior: float
    delta: float | None = None


class VendedorDetailResponse(BaseModel):
    vendedor_id: str
    nombre: str
    ventas_total: float
    ventas_por_categoria: list[VendedorCategoriaItem]
    ticket_promedio: float
    productos_vendidos: int
    comparacion_mes_anterior: VendedorComparacion


class CohorteRetencionItem(BaseModel):
    mes_observacion: str
    num_clientes: int
    tasa_recurrencia: float


class CohorteDetailItem(BaseModel):
    cohorte_mes: str
    total_clientes: int
    ltv_promedio: float
    retencion: list[CohorteRetencionItem]


class CohortesDetailResponse(BaseModel):
    cohortes: list[CohorteDetailItem]
    total_cohortes: int
    nuevos_este_mes: int
    recurrentes_este_mes: int
    top_recurrentes: int


class DriftSummaryItem(BaseModel):
    metric_name: str
    detected_at: str
    drift_magnitude: float
    threshold: float
    status: str  # active | resolved | warning
    recommended_action: str


class DriftSummaryResponse(BaseModel):
    items: list[DriftSummaryItem]
    total_alerts: int
    active_count: int
    warning_count: int
    current_threshold: float


class PlanCompraItem(BaseModel):
    sku: str
    nombre: str
    stock_actual: float
    demanda_7d: float
    cantidad_a_comprar: float
    abc: str  # A | B | C
    urgencia: str | None = None  # alta | media | baja
    dormido: bool
    supplier: str


class PlanComprasResponse(BaseModel):
    items: list[PlanCompraItem]
    total_skus: int
    total_unidades: float
    total_valor_estimado: float
    skus_urgentes: int
    skus_dormidos: int


class ForecastCategoriaItem(BaseModel):
    cod_grupo: str
    demanda_real: float
    demanda_predicha: float
    desviacion_pct: float
    metodo: str


class ForecastCategoriaResponse(BaseModel):
    items: list[ForecastCategoriaItem]
    total_categorias: int
    wape_promedio: float
    cobertura_pct: float


class AbcDetalleItem(BaseModel):
    cod_producto: str
    nom_producto: str
    valor_total: float
    porcentaje_bucket: float


class AbcDetalleResponse(BaseModel):
    bucket: str
    total_skus: int
    total_valor: float
    items: list[AbcDetalleItem]


class ActionRecommendationItem(BaseModel):
    sku: str
    nom_producto: str
    reason: str
    priority: Literal["alta", "media", "baja"]
    period: str
    status: Literal["open", "monitor", "scheduled"]
    action_type: Literal["reponer", "liquidar", "comprar"]


class ActionRecommendationsResponse(BaseModel):
    period: str
    total: int
    items: list[ActionRecommendationItem]


# ── Purchases Day Detail (V2.0 — detalle de compras por día) ────────────────

class PurchaseDayDocument(BaseModel):
    """Documento de compra con sus items."""
    num_documento: str
    cod_producto: str
    nom_producto: str
    cantidad: float
    valor_unitario: float
    costo_producto: float | None = None
    total: float


class PurchasesDayDetailResponse(BaseModel):
    """Resumen de compras de un día específico."""
    date: str
    total_compras: float
    total_documentos: int
    items: list[PurchaseDayDocument]


class SupplierProfileProduct(BaseModel):
    cod_producto: str
    nombre: str
    unidades: float
    total_compras: float
    documentos: int


class SupplierProfileSalesAttribution(BaseModel):
    id: str
    descripcion: str


class SupplierProfileIdentity(BaseModel):
    nit: str
    nombre: str


class SupplierProfilePeriod(BaseModel):
    fecha_inicio: str
    fecha_fin: str


class SupplierProfilePurchases(BaseModel):
    total_compras: float
    num_documentos: int
    ticket_promedio: float
    primera_compra: str | None
    ultima_compra: str | None
    skus_distintos: int
    productos_top: list[SupplierProfileProduct]


class SupplierProfileEstimatedSales(BaseModel):
    revenue: float
    revenue_with_cost: float
    lineas_venta: int
    lineas_con_costo: int
    margen_cobertura_pct: float | None
    margen: float | None
    margen_pct: float | None
    skus_vendidos: int
    skus_con_costo: int
    metodo_atribucion: SupplierProfileSalesAttribution


class MetricsPagination(BaseModel):
    page: int
    page_size: int
    total_documentos: int
    has_more: bool


class SupplierProfileDocument(BaseModel):
    business_date: str
    cod_clase: str
    num_documento: str
    total_factura: float
    num_items: int


class SupplierProfileResponse(BaseModel):
    proveedor: SupplierProfileIdentity
    periodo: SupplierProfilePeriod
    compras: SupplierProfilePurchases
    ventas_estimadas: SupplierProfileEstimatedSales
    documentos: list[SupplierProfileDocument]
    paginacion: MetricsPagination


class PurchaseSearchDocument(BaseModel):
    business_date: str
    cod_clase: str
    num_documento: str
    nit_proveedor: str | None = None
    nombre_proveedor: str
    total_factura: float
    num_items: int
    productos_coincidentes: str = ""
    tipo_coincidencia: Literal["factura", "proveedor", "producto"]


class PurchaseSearchResponse(BaseModel):
    query: str
    periodo: SupplierProfilePeriod
    documentos: list[PurchaseSearchDocument]
    paginacion: MetricsPagination


# ── Análisis financiero (V1.11: horas-pico + balance) ───────────────────────

class HoraPicoItem(BaseModel):
    """Ventas y pedidos agregados por hora del día (0-23)."""
    hour: int
    total_ventas: float
    num_facturas: int
    ticket_promedio: float


class HoraPicoResponse(BaseModel):
    fecha_inicio: str
    fecha_fin: str
    items: list[HoraPicoItem]
    hora_pico_facturas: int | None = None
    hora_pico_ventas: int | None = None


class BalanceDiaItem(BaseModel):
    """Un día del balance: ventas, costo mercancía vendida, gastos operativos."""
    date: str
    ventas: float
    costo_mercancia: float
    gastos_operativos: float
    ganancia_bruta: float       # ventas - costo_mercancia
    ganancia_neta: float        # ganancia_bruta - gastos_operativos
    balance_acumulado: float    # acumulado de ganancia_neta


class BalanceGastosFuentes(BaseModel):
    """De dónde salieron los gastos operativos del balance (ver gastos/fuentes)."""

    sghermes: float = 0.0
    manual: float = 0.0
    por_clasificar: float = 0.0
    fuente_egresos: str | None = None
    aviso: str | None = None


class BalanceResponse(BaseModel):
    fecha_inicio: str
    fecha_fin: str
    items: list[BalanceDiaItem]
    total_ventas: float
    total_costo_mercancia: float
    total_gastos_operativos: float
    total_ganancia_bruta: float
    total_ganancia_neta: float
    margen_bruto_pct: float | None = None
    margen_neto_pct: float | None = None
    gastos_fuentes: BalanceGastosFuentes | None = None

# ── Customer directory and profiles (V1.22) ──────────────────────────────
#
# "Best customers" = identified customers ranked by valid invoiced sales in the
# selected period. Invoiced sales are aggregated from invoice HEADERS
# (silver_fact_ventas) so one invoice total is counted once even when it has
# many product lines. Product-level aggregation reads the detail table
# (silver_fact_ventas_detalle) and never re-sums header totals after the join.
#
# The generic walk-in customer (NIT 222222222 / "CONSUMIDOR FINAL") and rows
# with a null/empty identifier are treated as UNIDENTIFIED: they are excluded
# from the ranking and profiles and reported only in the summary counters.


class ClientePeriodo(BaseModel):
    fecha_inicio: date
    fecha_fin: date


class ClienteItem(BaseModel):
    customer_id: str
    nombre_canonico: str
    ventas_total: float
    facturas: int
    ticket_promedio: float
    primera_compra: date | None = None
    ultima_compra: date | None = None


class ClientesResumen(BaseModel):
    clientes_identificados: int
    ventas_totales_validas: float
    ventas_identificadas: float
    facturas_totales: int
    ticket_promedio_global: float
    # Top-10 is computed over the full identified-customer ranking for the
    # period; it is independent of search, page, and sort.
    top10_ventas_suma: float
    # Share of ALL valid sales in the period (unidentified included) as a 0..1
    # ratio. Multiply by 100 for a percentage in the UI.
    top10_participacion: float
    ventas_sin_identificar: float
    facturas_sin_identificar: int


class ClientesPaginacion(BaseModel):
    pagina: int
    tamano_pagina: int
    total_filas: int
    total_paginas: int


class ClientesResponse(BaseModel):
    periodo: ClientePeriodo
    resumen: ClientesResumen
    items: list[ClienteItem]
    paginacion: ClientesPaginacion


class ClientePerfilResumen(BaseModel):
    ventas_total: float
    facturas: int
    ticket_promedio: float
    primera_compra: date | None = None
    ultima_compra: date | None = None
    unidades_vendidas: float


class ClienteProductoTop(BaseModel):
    sku: str | None = None
    nombre_producto: str
    unidades: float
    ventas_valor: float
    facturas: int


class ClientePerfil(BaseModel):
    customer_id: str
    nombre_canonico: str


class ClientePerfilResponse(BaseModel):
    cliente: ClientePerfil
    resumen: ClientePerfilResumen
    productos_top: list[ClienteProductoTop]
    periodo: ClientePeriodo


class ClienteFacturaItem(BaseModel):
    fecha_negocio: date
    cod_clase: str
    num_documento: str
    total_factura: float = 0.0
    lineas: int = 0


class ClienteFacturasResponse(BaseModel):
    items: list[ClienteFacturaItem]
    total: int
    total_lineas: int = 0
    total_paginas: int
    pagina: int
    tamano_pagina: int
