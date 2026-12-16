"""Selección de herramientas: ofrecer al modelo las relevantes, no las 40.

Con todas las herramientas cada llamada lleva ~25 mil caracteres de esquemas
y el modelo elige entre 32-38 opciones parecidas (get_top_skus frente a
get_top_productos_periodo, get_dormidos frente a get_inventario_overview).
Aquí se ordenan por dos señales y se fusionan por posición (RRF):

1. BM25 sobre la ficha de cada herramienta: nombre, descripción, palabras
   clave curadas y las preguntas de ejemplo que la usan.
2. Votos de los ejemplos más parecidos (knowledge/ejemplos.yaml).

Al resultado se suman: herramientas base (buscar productos, frescura), las
del turno anterior (los seguimientos suelen repetir), las del plan y sus
compañeras habituales. Si la pregunta no se parece a nada conocido se
ofrecen todas: equivocarse eligiendo es peor que gastar tokens.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from motoshop_api.llm.examples_bank import examples_by_tool, similar_examples
from motoshop_api.llm.lexical import BM25Index, rrf, tokens

DEFAULT_K = 8
MAX_TOOLS = 16
# Por debajo de este puntaje BM25 la pregunta no se parece a ninguna ficha.
_MIN_CONFIDENCE = 2.0

CORE_TOOLS = ("search_products", "get_data_freshness")
# Nunca menos de MIN_TOOLS: si la pregunta casi no se parece a ninguna
# herramienta («ficha del 04-118»), se completa con las de uso general.
MIN_TOOLS = 8
GENERAL_TOOLS = (
    "get_producto_detalle", "get_kpis_month", "get_kpis_today", "get_top_productos_periodo",
    "get_inventario_overview", "get_productos_para_reponer", "get_compras_periodo",
    "get_analisis_modulo",
)

# Vocabulario del negocio que las descripciones no siempre usan.
KEYWORDS: dict[str, str] = {
    "get_kpis_today": "hoy ayer día ventas del día cuánto vendimos facturas ticket promedio",
    "get_kpis_month": "mes ventas del mes cuánto llevamos vendido acumulado mensual resultados cómo nos fue cuánto vendimos en el mes",
    "compare_periods": "comparar comparación frente versus vs mes pasado anterior crecimiento caída subieron bajaron por qué",
    "get_top_skus": "más vendidos referencias top semana día ranking rápido",
    "get_top_productos_periodo": "más vendido ranking top productos unidades valor facturado año mes período",
    "get_productos_para_reponer": "reponer agotados acabados se acabó no hay sin stock en cero pedido comprar a proveedor qué pedir faltantes surtir",
    "get_inventario_overview": "comprar ya liquidar rematar sobrestock exceso zombie estrategia inventario vender rápido qué comprar y qué vender",
    "get_dormidos": "dormidos quietos sin venta sin movimiento días sin vender estancados",
    "get_alerts_by_urgency": "alertas quiebre riesgo agotarse urgencia",
    "get_inventory_value": "valor inventario plata metida capital stock total",
    "get_inventario_por_bodega": "bodega bodegas sede almacén ubicación",
    "search_products": "producto buscar tenemos hay precio stock referencia código repuesto artículo",
    "get_producto_detalle": "ficha producto margen costo precio rotación detalle código",
    "get_productos_comportamiento": "cómo se mueve cómo va se vende comportamiento producto ventas de un producto",
    "get_productos_catalogo": "catálogo categoría abc lista productos página",
    "get_listado_productos": "listado completo todos los productos catálogo entero proveedor",
    "get_abc_distribution": "abc pareto categoría a b c distribución",
    "get_abc_xyz_distribution": "xyz variabilidad estable errática demanda",
    "get_forecast_summary": "proyección pronóstico forecast predicción demanda",
    "get_drift_alerts": "drift desviación proyección real predicho",
    "get_vendedor_performance": "vendedor vendedores asesor empleado desempeño quién vende",
    "get_top_clientes": "clientes mejores clientes quién compra más",
    "get_clientes_recurrentes": "recurrentes frecuentes vuelven repiten talleres fieles varias veces",
    "get_cohortes_clientes": "cohortes retención regresan primera compra",
    "get_ultima_compra": "última compra reciente mercancía llegó",
    "get_compras_recientes": "compras recientes últimas facturas de compra",
    "get_compras_periodo": "compras del mes compras de período facturas de compra hubo compras",
    "get_top_compras_periodos": "compras más grandes mayores compras ranking compras",
    "buscar_compras_por_proveedor": "compras a proveedor cuánto le compramos facturas proveedor",
    "get_detalle_compra": "detalle factura de compra qué traía productos de la compra",
    "analizar_compras_periodo": "compras se vendieron se están vendiendo auditar compras salida de lo comprado",
    "evaluar_compra_planeada": "voy a pedir voy a comprar cantidades está bien la cantidad evaluar pedido",
    "get_proveedores_resumen": "proveedores todos participación dependencia concentración cuánto a cada proveedor",
    "get_analisis_modulo": "análisis balance utilidad margen horas pico proyección gastos proveedores panorama resumen ejecutivo vamos a cerrar el mes si seguimos así cierre proyectado",
    "get_cash_closure": "caja cierre arqueo efectivo datáfono tarjeta transferencia forma de pago cuadre",
    "get_expiry_alerts": "vencer vencimiento lotes vencidos caducidad fecha de vencimiento",
    "generate_report": "excel pdf word archivo descargar reporte informe documento",
    "get_data_freshness": "actualizado fecha de corte hasta cuándo datos al día",
    "get_estado_pipeline": "actualización pipeline corrida sincronización no aparecen ventas de hoy datos atrasados",
    "search_business_knowledge": "qué significa cómo se calcula definición política garantía devolución explicación regla",
    "consultar_datos_sql": "consulta personalizada cruce de datos que ninguna herramienta cubre",
    "describir_tablas_sql": "tablas columnas datos disponibles",
}

# Herramientas que casi siempre se necesitan juntas.
COMPANIONS: dict[str, tuple[str, ...]] = {
    "get_producto_detalle": ("search_products",),
    "get_productos_comportamiento": ("search_products",),
    "get_detalle_compra": ("buscar_compras_por_proveedor", "get_compras_periodo",
                           "get_productos_comportamiento"),
    "analizar_compras_periodo": ("get_detalle_compra",),
    "compare_periods": ("get_kpis_month",),
    "get_productos_para_reponer": ("get_inventario_overview",),
    "get_inventario_overview": ("get_productos_para_reponer",),
    "consultar_datos_sql": ("describir_tablas_sql",),
}

# Asistente v4 (`familias_tools`): herramientas que se usan en cadena. Si una de
# las mejores de la selección es de una familia, se ofrece la familia entera:
# «Hice una compra a SUBLIME, ¿se vendió?» necesita buscar las compras del
# proveedor aunque nada en la pregunta diga que SUBLIME es un proveedor.
FAMILIES: dict[str, tuple[str, ...]] = {
    "compras": (
        "get_compras_periodo", "buscar_compras_por_proveedor", "get_detalle_compra",
        "analizar_compras_periodo", "get_productos_comportamiento",
    ),
    "proveedores": ("get_proveedores_resumen", "buscar_compras_por_proveedor"),
    "ventas": ("get_kpis_today", "get_kpis_month", "compare_periods"),
    "productos": ("search_products", "get_producto_detalle", "get_listado_productos"),
    "clientes": ("get_top_clientes", "get_clientes_recurrentes", "get_cohortes_clientes"),
}
FAMILY_TOP = 4
MAX_TOOLS_WITH_FAMILIES = 18


@dataclass
class Selection:
    tools: list[dict]
    mode: str                       # "subset" | "all"
    ranked: list[str] = field(default_factory=list)
    reason: str = ""
    top_score: float = 0.0

    @property
    def names(self) -> list[str]:
        return [t["function"]["name"] for t in self.tools]

    def trace(self) -> dict[str, Any]:
        return {
            "modo": self.mode,
            "ofrecidas": self.names if self.mode == "subset" else len(self.tools),
            "razon": self.reason,
            "confianza": round(self.top_score, 2),
        }


def _tool_text(definition: dict, examples: dict[str, list[str]]) -> str:
    function = definition["function"]
    name = function["name"]
    return " ".join(
        [
            name.replace("_", " "),
            str(function.get("description", ""))[:600],
            KEYWORDS.get(name, ""),
            KEYWORDS.get(name, ""),
            " ".join(examples.get(name, [])),
        ]
    )


def select_tools(
    question: str,
    tool_defs: Sequence[dict],
    *,
    tenant_id: str,
    k: int = DEFAULT_K,
    history_tools: Iterable[str] = (),
    plan_tools: Iterable[str] = (),
    exclude_example_ids: Iterable[str] = (),
    families: bool = False,
) -> Selection:
    by_name = {d["function"]["name"]: d for d in tool_defs}
    if len(by_name) <= k + len(CORE_TOOLS):
        return Selection(list(tool_defs), "all", reason="pocas_tools")
    if not tokens(question):
        return Selection(list(tool_defs), "all", reason="pregunta_vacia")

    excluded = tuple(exclude_example_ids)
    examples = examples_by_tool(excluded)
    index = BM25Index.build((name, _tool_text(d, examples)) for name, d in by_name.items())
    bm25 = index.search(question, limit=len(by_name))
    top_score = bm25[0][1] if bm25 else 0.0

    similar = similar_examples(
        question, tenant_id, by_name, limit=6, exclude_ids=excluded
    )
    example_ranking: list[str] = []
    for item in similar:
        if item["tool"] not in example_ranking:
            example_ranking.append(item["tool"])

    if top_score < _MIN_CONFIDENCE and not example_ranking:
        return Selection(list(tool_defs), "all", reason="baja_confianza", top_score=top_score)

    fused = [name for name, _ in rrf([[n for n, _ in bm25], example_ranking])]
    chosen: list[str] = []

    def add(name: str, depth: int = 0) -> None:
        if name in by_name and name not in chosen:
            chosen.append(name)
        if depth < 1:
            for companion in COMPANIONS.get(name, ()):
                add(companion, depth + 1)

    # Prioridad: base, las k mejores (cada una con sus compañeras), las del
    # plan y las del turno anterior. El tope corta por el final.
    for name in CORE_TOOLS:
        add(name)
    for name in [*fused[:k], *plan_tools, *history_tools]:
        add(name)
    if families:
        leaders = [*fused[:FAMILY_TOP], *plan_tools, *history_tools]
        for members in FAMILIES.values():
            if any(name in members for name in leaders):
                for member in members:
                    add(member, depth=1)
    for name in [*fused[k:], *GENERAL_TOOLS]:
        if len(chosen) >= MIN_TOOLS:
            break
        add(name, depth=1)
    chosen = chosen[:MAX_TOOLS_WITH_FAMILIES if families else MAX_TOOLS]
    # Mismo orden que TOOL_DEFINITIONS: estable para la caché del proveedor.
    selected = [d for d in tool_defs if d["function"]["name"] in set(chosen)]
    return Selection(selected, "subset", ranked=fused, reason="bm25+ejemplos", top_score=top_score)
