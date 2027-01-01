"""Productos agotados y por agotarse del briefing diario.

El stock es la existencia que lleva SgHermes (``silver_dim_producto.existencia``),
no el cálculo compras - ventas del portal: ese no ve las entradas y salidas
manuales. Tampoco sale de ``gold_alertas_quiebre``, que en MasVital toma como
agotado todo lo que no está en ``silver_fact_inventario`` (sólo 16 productos).

La lista la arma este módulo, no el LLM: nombres y cantidades salen tal cual.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import duckdb

from motoshop_api.metrics.repo_duckdb import _COMPRAS_REALES_CTE, _presentacion_to_unidad

VENTANA_DIAS = 90
#: "Se vende" = al menos una factura por mes en la ventana.
MIN_FACTURAS = 3
#: Por agotarse: no cubre la entrega (7 días) más el colchón (14), igual que
#: "comprar pronto" en Inventario.
COBERTURA_MINIMA_DIAS = 21
MAX_POR_LISTA = 60
MAX_NOMBRE = 48

_MESES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")

# Algunos códigos traen saltos de línea ocultos, distintos en cada tabla.
_SKU = "TRIM(cod_producto, ' ' || chr(9) || chr(10) || chr(13))"

# La captura del día trae ventas nuevas pero no vuelve a leer la existencia.
# ``gold_mart_rotacion_abc`` se reconstruye junto con la existencia, así que lo
# que un producto vendió de más frente a esa tabla es posterior a la lectura y
# hay que descontarlo.
_SQL = f"""
    WITH lectura AS (
        SELECT MAX(snapshot_date) AS dia FROM silver_dim_producto
    ),
    productos AS (
        SELECT {_SKU} AS sku,
               ARG_MAX(nombre_producto, existencia) AS nombre,
               ARG_MAX(presentacion, existencia) AS presentacion,
               SUM(COALESCE(existencia, 0)) AS existencia
        FROM silver_dim_producto
        GROUP BY 1
    ),
    ventas AS (
        SELECT {_SKU} AS sku,
               SUM(cantidad_total) AS vendidas,
               SUM(valor_total) AS valor,
               SUM(num_facturas) AS facturas,
               MAX(business_date) FILTER (num_facturas > 0) AS ultima_venta
        FROM gold_mart_ventas_diarias_sku
        WHERE business_date > CAST($desde AS DATE)
          AND business_date <= CAST($hasta AS DATE)
        GROUP BY 1
        HAVING SUM(cantidad_total) > 0
    ),
    valor_ahora AS (
        SELECT {_SKU} AS sku, SUM(valor_total) AS valor
        FROM gold_mart_ventas_diarias_sku, lectura
        WHERE STRFTIME(business_date, '%Y-%m-01') >= STRFTIME(lectura.dia, '%Y-%m-01')
        GROUP BY 1
    ),
    valor_en_lectura AS (
        SELECT {_SKU} AS sku, SUM(valor_total) AS valor
        FROM gold_mart_rotacion_abc, lectura
        WHERE business_month >= STRFTIME(lectura.dia, '%Y-%m-01')
        GROUP BY 1
    ),
    dias_desde_lectura AS (
        SELECT {_SKU} AS sku, SUM(cantidad_total) AS unidades, SUM(valor_total) AS valor
        FROM gold_mart_ventas_diarias_sku, lectura
        WHERE business_date >= lectura.dia
        GROUP BY 1
        HAVING SUM(valor_total) > 0
    ),
    vendido_tras_lectura AS (
        -- Si sólo una parte de esas ventas es posterior, se reparte por valor.
        SELECT d.sku,
               CASE WHEN COALESCE(a.valor, 0) - COALESCE(l.valor, 0) >= d.valor THEN d.unidades
                    ELSE ROUND(d.unidades * GREATEST(
                        0, COALESCE(a.valor, 0) - COALESCE(l.valor, 0)) / d.valor)
               END AS unidades
        FROM dias_desde_lectura d
        LEFT JOIN valor_ahora a ON a.sku = d.sku
        LEFT JOIN valor_en_lectura l ON l.sku = d.sku
    ),
    comprados AS (
        SELECT DISTINCT TRIM(d.cod_producto, ' ' || chr(9) || chr(10) || chr(13)) AS sku
        FROM silver_fact_compras_detalle d
        INNER JOIN ({_COMPRAS_REALES_CTE}) c
            ON c.business_date = d.business_date
           AND c.cod_clase = d.cod_clase
           AND c.num_documento = d.num_documento
    )
    SELECT p.sku, p.nombre, p.presentacion, v.vendidas, v.valor, v.facturas, v.ultima_venta,
           ROUND(p.existencia - COALESCE(t.unidades, 0), 2) AS stock,
           c.sku IS NOT NULL AS comprado,
           lectura.dia AS dia_lectura
    FROM ventas v
    INNER JOIN productos p ON p.sku = v.sku
    LEFT JOIN vendido_tras_lectura t ON t.sku = v.sku
    LEFT JOIN comprados c ON c.sku = v.sku
    CROSS JOIN lectura
    WHERE UPPER(COALESCE(p.nombre, '')) NOT LIKE '%SERVICIO%'
"""


@dataclass(frozen=True)
class ProductoStock:
    sku: str
    nombre: str
    unidad: str
    stock: float
    vendidas: float
    valor: float
    ultima_venta: date | None

    @property
    def dias_restantes(self) -> int:
        """Días que alcanza el stock al ritmo de venta de la ventana."""
        return max(0, int(self.stock / (self.vendidas / VENTANA_DIAS)))


@dataclass
class StockBriefing:
    dia_lectura: date | None = None
    #: Los de mayor venta primero.
    agotados: list[ProductoStock] = field(default_factory=list)
    #: Los que se acaban antes primero.
    por_agotarse: list[ProductoStock] = field(default_factory=list)
    #: Agotados o por agotarse que se venden menos de una vez al mes.
    venta_ocasional: int = 0
    #: Se venden sin ninguna compra registrada: SgHermes no lleva su stock.
    sin_control: list[str] = field(default_factory=list)


def _limpiar(nombre: Any, sku: str) -> str:
    texto = " ".join(str(nombre or "").split()) or sku
    return texto if len(texto) <= MAX_NOMBRE else texto[: MAX_NOMBRE - 1].rstrip() + "…"


def consultar_stock(con: duckdb.DuckDBPyConnection, hasta: date) -> StockBriefing:
    """Clasifica lo que se vendió en los 90 días que terminan en ``hasta``."""
    filas = con.execute(
        _SQL,
        {
            "desde": (hasta - timedelta(days=VENTANA_DIAS)).isoformat(),
            "hasta": hasta.isoformat(),
        },
    ).fetchall()

    resultado = StockBriefing()
    for (
        sku, nombre, presentacion, vendidas, valor, facturas, ultima, stock, comprado, dia,
    ) in filas:
        resultado.dia_lectura = dia
        producto = ProductoStock(
            sku=sku,
            nombre=_limpiar(nombre, sku),
            unidad=_presentacion_to_unidad(presentacion),
            stock=float(stock),
            vendidas=float(vendidas),
            valor=float(valor or 0),
            ultima_venta=ultima,
        )
        agotado = producto.stock <= 0
        if not agotado and producto.dias_restantes >= COBERTURA_MINIMA_DIAS:
            continue
        if agotado and not comprado:
            resultado.sin_control.append(producto.nombre)
        elif facturas < MIN_FACTURAS:
            resultado.venta_ocasional += 1
        elif agotado:
            resultado.agotados.append(producto)
        else:
            resultado.por_agotarse.append(producto)

    resultado.agotados.sort(key=lambda p: (-p.valor, p.sku))
    resultado.por_agotarse.sort(key=lambda p: (p.dias_restantes, -p.valor, p.sku))
    resultado.sin_control.sort()
    return resultado


def _cantidad(valor: float, unidad: str) -> str:
    numero = f"{valor:,.2f}".rstrip("0").rstrip(".")
    return f"{numero.translate(str.maketrans(',.', '.,'))} {unidad}"


def _dia(fecha: date | None) -> str:
    return f"{fecha.day} {_MESES[fecha.month - 1]}" if fecha else "sin fecha"


def _linea_agotado(p: ProductoStock) -> str:
    linea = (
        f"• {p.nombre} ({p.sku}): vendió {_cantidad(p.vendidas, p.unidad)}, "
        f"última {_dia(p.ultima_venta)}"
    )
    if p.stock < 0:
        linea += f". SgHermes marca {_cantidad(p.stock, p.unidad)}, revisar entradas"
    return linea


def _linea_por_agotarse(p: ProductoStock) -> str:
    dias = p.dias_restantes
    alcanza = "menos de 1 día" if dias < 1 else f"{dias} día{'s' if dias != 1 else ''}"
    return (
        f"• {p.nombre} ({p.sku}): queda{'' if p.stock == 1 else 'n'} "
        f"{_cantidad(p.stock, p.unidad)}, "
        f"alcanza para {alcanza} (vendió {_cantidad(p.vendidas, p.unidad)})"
    )


def _lista(titulo: str, productos: list[ProductoStock], linea: Any) -> list[str]:
    lineas = ["", f"{titulo} ({len(productos)})"]
    lineas += [linea(p) for p in productos[:MAX_POR_LISTA]]
    if len(productos) > MAX_POR_LISTA:
        lineas.append(f"… y {len(productos) - MAX_POR_LISTA} más en Inventario → Comprar")
    return lineas


def texto_stock(stock: StockBriefing) -> str:
    """Texto plano del detalle, un producto por línea."""
    lineas = [
        f"📦 STOCK según SgHermes ({_dia(stock.dia_lectura)})",
        f"Productos que se venden al menos una vez al mes. Ventas de {VENTANA_DIAS} días.",
    ]
    if stock.agotados:
        lineas += _lista("🔴 AGOTADOS", stock.agotados, _linea_agotado)
    if stock.por_agotarse:
        lineas += _lista(
            f"🟡 POR AGOTARSE, menos de {COBERTURA_MINIMA_DIAS} días",
            stock.por_agotarse,
            _linea_por_agotarse,
        )
    if not stock.agotados and not stock.por_agotarse:
        lineas += ["", "✅ Ninguno está agotado ni por agotarse."]
    if stock.venta_ocasional:
        lineas += [
            "",
            f"Aparte, {stock.venta_ocasional} agotados o por agotarse se venden menos de una "
            "vez al mes.",
        ]
    if stock.sin_control:
        lineas += [
            "",
            "Se venden sin compras registradas, así que no se sabe su stock: "
            + ", ".join(stock.sin_control)
            + ".",
        ]
    return "\n".join(lineas)
