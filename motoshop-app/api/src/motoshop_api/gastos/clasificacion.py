"""Qué parte de un egreso de SgHermes es gasto del balance, y de qué categoría.

El balance de Análisis resta de la venta el costo de la mercancía vendida y
los gastos operativos. Un comprobante de egreso (S02/CE) dice en su línea
débito qué se pagó, y eso decide si es gasto:

- 51xx/52xx (administración y ventas), 53xx (financieros) y 54xx (renta) son
  gasto; la categoría sale de la subcuenta o, si no, del nombre de la cuenta.
- 25xx y 2370 (nómina y aportes por pagar) son el pago de la nómina: gasto.
- 22xx (proveedores), 14xx (inventario) y 61/62xx (costo, compras) NO: ese
  costo ya está en el de la mercancía vendida y se contaría dos veces.
- 11xx es plata que cambia de lugar (caja ↔ banco); 12/13/15/16/17/21xx son
  préstamos, anticipos o activos; 3xxx, retiros de los dueños. Ninguno es gasto.
- Lo dudoso (23xx, 24xx, 26/28xx, 4xxx, sin cuenta) queda "por clasificar":
  se muestra con su total y no se cuenta hasta que alguien lo asigne.

Por defecto manda la cuenta, no el tercero: a "FAMILIA MASVITAL" se le pagan
gastos de aseo (519525). Las reglas del usuario (Supabase ``gastos_reglas``)
ganan sobre estas; la regla de prefijo más largo gana.

Un egreso que sale y entra a la misma cuenta (débito y crédito a la caja, visto
en MasVital) no dice en qué se gastó: queda "por clasificar", no como traslado.
Para esos, y para mercancía registrada en una cuenta de gasto (pedidos de
gaseosas en 523550 "fletes"), hay reglas por tercero: ganan sobre la cuenta
para todos los egresos de ese NIT.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Literal

from motoshop_api.gastos.schemas import CATEGORIAS_VALIDAS

Tipo = Literal["gasto", "no_gasto", "por_clasificar"]

NO_GASTO = "no_gasto"
POR_CLASIFICAR = "por_clasificar"

MOTIVO_COSTO = "Ya está en el costo de la mercancía vendida"
MOTIVO_TRASLADO = "Traslado entre caja y bancos"
MOTIVO_PRESTAMO = "Préstamo, anticipo o inversión"
MOTIVO_ACTIVO = "Compra de un activo"
MOTIVO_PAGO_PRESTAMO = "Pago de un préstamo"
MOTIVO_DUENOS = "Retiro o pago a los dueños"
MOTIVO_IMPUESTO_TERCEROS = "IVA o retenciones: plata de terceros, no gasto"
MOTIVO_DUDOSO = "Depende de qué se pagó: asignalo una vez"
MOTIVO_SIN_CUENTA = "El comprobante no tiene detalle contable"
MOTIVO_USUARIO = "Regla del negocio"
MOTIVO_MISMA_CUENTA = (
    "Sale y entra a la misma cuenta: SgHermes no dice en qué se gastó. "
    "Clasificalo por tercero"
)
MOTIVO_TERCERO = "Regla del tercero"


@dataclass(frozen=True)
class Clasificacion:
    tipo: Tipo
    categoria: str | None
    motivo: str
    regla: Literal["usuario", "defecto", "tercero"]


#: Subcuentas con categoría conocida (PUC colombiano). Prefijo más largo gana.
_CATEGORIA_POR_SUBCUENTA: dict[str, str] = {
    "5105": "nomina", "5205": "nomina",          # gastos de personal
    "5110": "nomina", "5210": "nomina",          # honorarios
    "5115": "impuestos", "5215": "impuestos",
    "5120": "arriendo", "5220": "arriendo",
    "5130": "seguros", "5230": "seguros",
    "5135": "servicios", "5235": "servicios",
    "513550": "transporte", "523550": "transporte",   # transporte, fletes y acarreos
    "513560": "marketing", "523560": "marketing",     # publicidad y propaganda
    "5145": "mantenimiento", "5245": "mantenimiento",
    "5150": "mantenimiento", "5250": "mantenimiento",  # adecuación e instalación
    "5155": "transporte", "5255": "transporte",        # gastos de viaje
    "519525": "otros", "529525": "otros",              # elementos de aseo y cafetería
    "519530": "papeleria", "529530": "papeleria",
    "519535": "combustible", "529535": "combustible",
    "519545": "transporte", "529545": "transporte",    # taxis y buses
    "519565": "transporte", "529565": "transporte",    # parqueaderos
    "54": "impuestos",                                 # impuesto de renta
    "25": "nomina", "2370": "nomina",                  # nómina y aportes por pagar
}

#: Palabras del nombre de la cuenta → categoría, para subcuentas propias.
_CATEGORIA_POR_NOMBRE: tuple[tuple[str, str], ...] = (
    ("PUBLICIDAD", "marketing"), ("PROPAGANDA", "marketing"),
    ("COMBUSTIBLE", "combustible"), ("GASOLINA", "combustible"),
    ("PAPELERIA", "papeleria"), ("UTILES", "papeleria"),
    ("ARRENDAMIENTO", "arriendo"), ("ARRIENDO", "arriendo"),
    ("SEGURO", "seguros"),
    ("TRANSPORTE", "transporte"), ("FLETE", "transporte"), ("TAXI", "transporte"),
    ("PARQUEADERO", "transporte"), ("VIAJE", "transporte"),
    ("MANTENIMIENTO", "mantenimiento"), ("REPARACION", "mantenimiento"),
    ("SUELDO", "nomina"), ("SALARIO", "nomina"), ("NOMINA", "nomina"),
    ("PRESTACION", "nomina"), ("CESANTIA", "nomina"), ("HONORARIO", "nomina"),
    ("SEGURIDAD SOCIAL", "nomina"), ("APORTES", "nomina"),
    ("IMPUESTO", "impuestos"), ("INDUSTRIA Y COMERCIO", "impuestos"), ("PREDIAL", "impuestos"),
    ("ENERGIA", "servicios"), ("ACUEDUCTO", "servicios"), ("TELEFONO", "servicios"),
    ("INTERNET", "servicios"), ("SERVICIO", "servicios"), ("ASEO", "servicios"),
)

#: Prefijos que nunca son gasto del balance, con el porqué. Prefijo más largo gana.
_NO_GASTO_POR_PREFIJO: dict[str, str] = {
    "11": MOTIVO_TRASLADO,
    "12": MOTIVO_PRESTAMO, "13": MOTIVO_PRESTAMO,
    "14": MOTIVO_COSTO, "22": MOTIVO_COSTO, "61": MOTIVO_COSTO, "62": MOTIVO_COSTO,
    "15": MOTIVO_ACTIVO, "16": MOTIVO_ACTIVO, "17": MOTIVO_ACTIVO,
    "21": MOTIVO_PAGO_PRESTAMO,
    "2355": MOTIVO_DUENOS, "3": MOTIVO_DUENOS,
    "2365": MOTIVO_IMPUESTO_TERCEROS, "2367": MOTIVO_IMPUESTO_TERCEROS,
    "2368": MOTIVO_IMPUESTO_TERCEROS, "2408": MOTIVO_IMPUESTO_TERCEROS,
}

#: Grupos que son gasto aunque la subcuenta no tenga categoría conocida.
_GRUPOS_GASTO = ("51", "52", "53", "54", "25", "2370")

#: Impuestos por pagar que sí son gasto del negocio (renta, ICA).
_IMPUESTOS_GASTO = ("2404", "2412")


def _prefijo_mas_largo(cuenta: str, tabla: dict[str, str]) -> str | None:
    mejor = None
    for prefijo in tabla:
        if cuenta.startswith(prefijo) and (mejor is None or len(prefijo) > len(mejor)):
            mejor = prefijo
    return mejor


def _normalizar(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in sin_tildes if not unicodedata.combining(c)).upper()


def _categoria_por_defecto(cuenta: str, nombre: str) -> str:
    prefijo = _prefijo_mas_largo(cuenta, _CATEGORIA_POR_SUBCUENTA)
    nombre_norm = _normalizar(nombre)
    # Las subcuentas de 6 dígitos son precisas; las de 2-4 dígitos son de
    # grupo y el nombre propio de la subcuenta puede decir más.
    if prefijo is not None and len(prefijo) >= 6:
        return _CATEGORIA_POR_SUBCUENTA[prefijo]
    for palabra, categoria in _CATEGORIA_POR_NOMBRE:
        if palabra in nombre_norm:
            return categoria
    if prefijo is not None:
        return _CATEGORIA_POR_SUBCUENTA[prefijo]
    return "otros"


def clasificar_cuenta(
    cuenta: str, nombre: str = "", reglas: dict[str, str] | None = None
) -> Clasificacion:
    """Clasifica la cuenta débito de un egreso para el balance.

    ``reglas``: {prefijo de cuenta: categoría | "no_gasto"} del negocio.
    """
    cuenta = (cuenta or "").strip()
    if reglas:
        prefijo = _prefijo_mas_largo(cuenta, reglas) if cuenta else None
        if prefijo is not None:
            de_regla = clasificacion_de_regla(reglas[prefijo])
            if de_regla is not None:
                return de_regla

    if not cuenta:
        return Clasificacion("por_clasificar", None, MOTIVO_SIN_CUENTA, "defecto")

    if cuenta.startswith(_IMPUESTOS_GASTO):
        return Clasificacion("gasto", "impuestos", "", "defecto")
    if cuenta.startswith(_GRUPOS_GASTO):
        return Clasificacion("gasto", _categoria_por_defecto(cuenta, nombre), "", "defecto")
    no_gasto = _prefijo_mas_largo(cuenta, _NO_GASTO_POR_PREFIJO)
    if no_gasto is not None:
        return Clasificacion("no_gasto", None, _NO_GASTO_POR_PREFIJO[no_gasto], "defecto")
    return Clasificacion("por_clasificar", None, MOTIVO_DUDOSO, "defecto")


def valor_de_regla_valido(valor: str) -> bool:
    return valor == NO_GASTO or valor in CATEGORIAS_VALIDAS


def clasificacion_de_regla(
    valor: str, *, regla: Literal["usuario", "tercero"] = "usuario"
) -> Clasificacion | None:
    """Clasificación que pide una regla del negocio; ``None`` si el valor no vale."""
    motivo = MOTIVO_TERCERO if regla == "tercero" else MOTIVO_USUARIO
    if valor == NO_GASTO:
        return Clasificacion("no_gasto", None, motivo, regla)
    if valor in CATEGORIAS_VALIDAS:
        return Clasificacion("gasto", valor, motivo, regla)
    return None


def misma_cuenta() -> Clasificacion:
    """Egreso que sale y entra a la misma cuenta: no se sabe qué se pagó."""
    return Clasificacion("por_clasificar", None, MOTIVO_MISMA_CUENTA, "defecto")
