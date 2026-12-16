"""Gastos del balance: egresos de SgHermes + lo que se carga a mano en Supabase.

Cada (mes, categoría) toma el monto de UNA sola fuente, así nada se cuenta dos
veces:

- ``auto`` (por defecto): SgHermes si ese mes tiene egresos de la categoría;
  si no, lo cargado a mano. Los meses viejos sin egresos siguen con lo manual.
- ``sghermes``: sólo SgHermes, aunque haya filas manuales (se ven, no suman).
- ``manual``: sólo lo cargado a mano (p. ej. salarios pagados por fuera).

Qué egreso es gasto y de qué categoría lo decide
:mod:`motoshop_api.gastos.clasificacion`: por la cuenta débito, salvo que el
tercero tenga regla propia, que gana para todos sus egresos. Lo "por
clasificar" no se cuenta: se informa para que el negocio lo asigne una vez.
"""

from __future__ import annotations

import logging
import threading
import time
from calendar import monthrange
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from fastapi import HTTPException

from motoshop_api.config import settings
from motoshop_api.gastos.clasificacion import (
    Clasificacion,
    clasificacion_de_regla,
    clasificar_cuenta,
    misma_cuenta,
)
from motoshop_api.gastos.schemas import CATEGORIAS_VALIDAS

logger = logging.getLogger(__name__)

CERO = Decimal("0")
FUENTES_CATEGORIA = ("auto", "sghermes", "manual")
FUENTE_POR_DEFECTO = "auto"
CATEGORIAS = tuple(sorted(CATEGORIAS_VALIDAS))

AVISO_SIN_EGRESOS = (
    "No se pudieron leer los egresos de SgHermes: el balance usa sólo los gastos "
    "cargados a mano."
)
AVISO_SIN_MANUALES = "No se pudieron leer los gastos cargados a mano."

_TTL_EGRESOS_SEG = 120
_cache_egresos: dict[tuple[str, str, str], tuple[float, Any]] = {}
_cache_lock = threading.Lock()


# ─── agrupación de egresos ────────────────────────────────────────────


PREFIJO_MISMA_CUENTA = "misma:"


@dataclass
class CuentaResumen:
    cuenta: str
    nombre: str
    clasificacion: Clasificacion
    total: Decimal = CERO
    documentos: set[str] = field(default_factory=set)
    por_mes: dict[str, Decimal] = field(default_factory=dict)
    #: Clave única de la fila: la cuenta; ``"misma:<cuenta>"`` para los egresos
    #: que salen y entran a esa cuenta; ``""`` sin detalle contable.
    clave: str = ""

    @property
    def editable(self) -> bool:
        """Se le puede poner regla de cuenta (no a las filas sin cuenta de gasto)."""
        return bool(self.cuenta) and self.clave == self.cuenta


@dataclass
class TerceroResumen:
    nit: str
    nombre: str
    #: Valor de la regla del tercero (categoría o "no_gasto"); ``None`` = según la cuenta.
    regla: str | None = None
    clasificacion: Clasificacion | None = None
    total: Decimal = CERO
    documentos: set[str] = field(default_factory=set)
    por_mes: dict[str, Decimal] = field(default_factory=dict)
    por_clasificar_por_mes: dict[str, Decimal] = field(default_factory=dict)


@dataclass
class GastosSgHermes:
    por_mes_categoria: dict[str, dict[str, Decimal]] = field(default_factory=dict)
    no_gasto_por_mes: dict[str, Decimal] = field(default_factory=dict)
    por_clasificar_por_mes: dict[str, Decimal] = field(default_factory=dict)
    cuentas: dict[str, CuentaResumen] = field(default_factory=dict)
    terceros: dict[str, TerceroResumen] = field(default_factory=dict)


def _sumar(destino: dict[str, Decimal], mes: str, valor: Decimal) -> None:
    destino[mes] = destino.get(mes, CERO) + valor


def _partes(egreso: Any) -> list[tuple[str, str, str, Decimal]]:
    """Qué se pagó en un egreso: [(clave, cuenta, nombre, valor)].

    Cuenta lo que cada cuenta recibe neto (débito − crédito): lo que sale y
    vuelve a entrar a la misma cuenta no es un pago. Si nada queda neto a
    favor de una cuenta (débito y crédito a la caja), el total va a una fila
    ``"misma:<cuenta>"``; sin detalle contable, a la fila ``""``.
    """
    netos: dict[str, Decimal] = {}
    nombres: dict[str, str] = {}
    for linea in egreso.lineas:
        netos[linea.cuenta] = netos.get(linea.cuenta, CERO) + linea.debito - linea.credito
        nombres.setdefault(linea.cuenta, linea.nombre_cuenta)
        if linea.nombre_cuenta and not nombres[linea.cuenta]:
            nombres[linea.cuenta] = linea.nombre_cuenta
    partes = [
        (cuenta, cuenta, nombres[cuenta], neto) for cuenta, neto in netos.items() if neto > 0
    ]
    if partes:
        return partes
    debitos = [linea for linea in egreso.lineas if linea.debito > 0]
    total = egreso.total if egreso.total > 0 else sum(
        (linea.debito for linea in debitos), CERO
    )
    if total <= 0:
        return []
    if debitos:
        principal = max(debitos, key=lambda linea: linea.debito)
        cuenta = principal.cuenta
        return [(f"{PREFIJO_MISMA_CUENTA}{cuenta}", cuenta, nombres.get(cuenta, ""), total)]
    return [("", "", "", total)]


def agrupar_egresos(
    egresos: list[Any],
    reglas_cuenta: dict[str, str],
    reglas_tercero: dict[str, str] | None = None,
) -> GastosSgHermes:
    """Suma lo pagado en los egresos vigentes por mes y clasificación.

    Un tercero con regla propia clasifica todos sus egresos (y no aparecen en
    las cuentas); si no, decide la cuenta de cada parte del egreso.
    """
    salida = GastosSgHermes()
    reglas_tercero = reglas_tercero or {}
    for egreso in egresos:
        if egreso.anulado:
            continue
        mes = egreso.fecha.strftime("%Y-%m")
        nit = (egreso.nit or "").strip().lower()
        valor_regla = reglas_tercero.get(nit) if nit else None
        de_tercero = clasificacion_de_regla(valor_regla, regla="tercero") if valor_regla else None
        tercero = None
        if nit:
            tercero = salida.terceros.get(nit)
            if tercero is None:
                tercero = salida.terceros[nit] = TerceroResumen(
                    nit=nit,
                    nombre=" ".join((egreso.tercero or "").split()),
                    regla=valor_regla if de_tercero else None,
                    clasificacion=de_tercero,
                )
            tercero.documentos.add(egreso.numero)

        for clave, cuenta, nombre, valor in _partes(egreso):
            if de_tercero is not None:
                clasificacion = de_tercero
            elif clave.startswith(PREFIJO_MISMA_CUENTA):
                clasificacion = misma_cuenta()
            else:
                clasificacion = clasificar_cuenta(cuenta, nombre, reglas_cuenta)

            if clasificacion.tipo == "gasto":
                cats = salida.por_mes_categoria.setdefault(mes, {})
                _sumar(cats, clasificacion.categoria or "otros", valor)
            elif clasificacion.tipo == "no_gasto":
                _sumar(salida.no_gasto_por_mes, mes, valor)
            else:
                _sumar(salida.por_clasificar_por_mes, mes, valor)

            if tercero is not None:
                tercero.total += valor
                _sumar(tercero.por_mes, mes, valor)
                if clasificacion.tipo == "por_clasificar":
                    _sumar(tercero.por_clasificar_por_mes, mes, valor)
            if de_tercero is not None:
                continue
            resumen = salida.cuentas.get(clave)
            if resumen is None:
                resumen = salida.cuentas[clave] = CuentaResumen(
                    cuenta, nombre, clasificacion, clave=clave
                )
            resumen.total += valor
            resumen.documentos.add(egreso.numero)
            _sumar(resumen.por_mes, mes, valor)
    return salida


def manuales_por_mes(filas: list[dict[str, Any]]) -> dict[str, dict[str, Decimal]]:
    salida: dict[str, dict[str, Decimal]] = {}
    for fila in filas:
        cats = salida.setdefault(str(fila["mes"]), {})
        categoria = str(fila["categoria"])
        cats[categoria] = cats.get(categoria, CERO) + Decimal(str(fila["monto"]))
    return salida


# ─── combinación ───────────────────────────────────────────────────────


def fuente_usada(configurada: str, sghermes: Decimal, manual: Decimal) -> str | None:
    """De qué fuente sale el monto de un (mes, categoría)."""
    if configurada == "sghermes":
        return "sghermes"
    if configurada == "manual":
        return "manual"
    if sghermes > 0:
        return "sghermes"
    return "manual" if manual > 0 else None


def combinar(
    meses: list[str],
    manual: dict[str, dict[str, Decimal]],
    sghermes: GastosSgHermes,
    fuentes_categoria: dict[str, str],
) -> list[dict[str, Any]]:
    """Por mes y categoría: SgHermes, manual, la fuente que se usa y el monto."""
    salida = []
    for mes in meses:
        categorias = []
        total = total_sg = total_manual = CERO
        for categoria in CATEGORIAS:
            monto_sg = sghermes.por_mes_categoria.get(mes, {}).get(categoria, CERO)
            monto_manual = manual.get(mes, {}).get(categoria, CERO)
            configurada = fuentes_categoria.get(categoria, FUENTE_POR_DEFECTO)
            usa = fuente_usada(configurada, monto_sg, monto_manual)
            monto = monto_sg if usa == "sghermes" else monto_manual if usa == "manual" else CERO
            if monto_sg == 0 and monto_manual == 0:
                continue
            categorias.append({
                "categoria": categoria,
                "sghermes": float(monto_sg),
                "manual": float(monto_manual),
                "fuente": configurada,
                "usa": usa,
                "monto": float(monto),
            })
            total += monto
            if usa == "sghermes":
                total_sg += monto
            elif usa == "manual":
                total_manual += monto
        salida.append({
            "mes": mes,
            "categorias": categorias,
            "total": float(total),
            "total_sghermes": float(total_sg),
            "total_manual": float(total_manual),
            "no_gasto": float(sghermes.no_gasto_por_mes.get(mes, CERO)),
            "por_clasificar": float(sghermes.por_clasificar_por_mes.get(mes, CERO)),
        })
    return salida


def prorratear(
    totales_por_mes: dict[str, Decimal], fecha_inicio: str, fecha_fin: str
) -> dict[str, float]:
    """Reparte el total de cada mes entre sus días calendario (ver balance)."""
    salida: dict[str, float] = {}
    for mes, total in totales_por_mes.items():
        if not total:
            continue
        año, numero_mes = (int(parte) for parte in mes.split("-"))
        dias = monthrange(año, numero_mes)[1]
        diario = float(total) / dias
        for dia in range(1, dias + 1):
            fecha = f"{mes}-{dia:02d}"
            if fecha_inicio <= fecha <= fecha_fin:
                salida[fecha] = round(salida.get(fecha, 0.0) + diario, 2)
    return salida


def meses_entre(desde: str, hasta: str) -> list[str]:
    """Meses YYYY-MM de ``desde`` a ``hasta`` (fechas o meses), inclusive."""
    año, mes = int(desde[:4]), int(desde[5:7])
    fin = (int(hasta[:4]), int(hasta[5:7]))
    salida = []
    while (año, mes) <= fin:
        salida.append(f"{año:04d}-{mes:02d}")
        año, mes = (año + 1, 1) if mes == 12 else (año, mes + 1)
    return salida


# ─── carga ─────────────────────────────────────────────────────────────


def _cargar_egresos_real(tenant: str, desde: date, hasta: date) -> Any:
    from motoshop_api.erp.cash.egresos_lectura import cargar_egresos, get_lector_egresos
    from motoshop_api.metrics.mysql_live_sales import fecha_inicio_ventana_mysql, hoy_bogota

    return cargar_egresos(
        get_lector_egresos(tenant),
        desde,
        hasta,
        inicio_ventana=fecha_inicio_ventana_mysql(hoy=hoy_bogota()),
    )


def cargar_egresos_cacheado(
    tenant: str,
    desde: date,
    hasta: date,
    *,
    cargador: Callable[[str, date, date], Any] = _cargar_egresos_real,
) -> Any | None:
    """Egresos del rango (en vivo + respaldo), cacheados un par de minutos.

    Devuelve ``None`` si no se pudieron leer: el balance sigue con lo manual.
    """
    clave = (tenant, desde.isoformat(), hasta.isoformat())
    ahora = time.monotonic()
    with _cache_lock:
        guardado = _cache_egresos.get(clave)
        if guardado and ahora - guardado[0] < _TTL_EGRESOS_SEG:
            return guardado[1]
    try:
        carga = cargador(tenant, desde, hasta)
    except Exception as exc:  # noqa: BLE001 — sin egresos el balance sigue con lo manual.
        logger.warning(
            "gastos: egresos no disponibles tenant=%s error=%s", tenant, type(exc).__name__
        )
        return None
    with _cache_lock:
        _cache_egresos[clave] = (ahora, carga)
    return carga


def _leer_manuales(tenant: str, desde: str, hasta: str) -> tuple[list[dict[str, Any]], bool]:
    from motoshop_api.gastos.supabase_client import list_gastos

    if not settings.supabase_url or not settings.supabase_service_key:
        return [], True
    try:
        return list_gastos(tenant=tenant, fecha_inicio=desde, fecha_fin=hasta), True
    except HTTPException:
        logger.warning("gastos: no se pudieron leer los gastos manuales tenant=%s", tenant)
        return [], False


def _hoy() -> date:
    from motoshop_api.metrics.mysql_live_sales import hoy_bogota

    return hoy_bogota()


@dataclass
class GastosCombinados:
    meses: list[dict[str, Any]]
    sghermes: GastosSgHermes
    reglas: dict[str, dict[str, str]]
    fuente_egresos: str | None
    avisos: list[str]


def calcular(
    tenant: str,
    mes_desde: str,
    mes_hasta: str,
    *,
    cargador: Callable[[str, date, date], Any] | None = None,
    leer_manuales: Callable[[str, str, str], tuple[list[dict[str, Any]], bool]] | None = None,
    leer_reglas: Callable[[str], dict[str, dict[str, str]]] | None = None,
    hoy: date | None = None,
) -> GastosCombinados:
    """Gastos por mes y categoría de ``mes_desde`` a ``mes_hasta`` (YYYY-MM)."""
    from motoshop_api.gastos.supabase_client import list_reglas

    hoy = hoy or _hoy()
    meses = meses_entre(mes_desde, mes_hasta)
    primer_dia = date(int(mes_desde[:4]), int(mes_desde[5:7]), 1)
    año_fin, mes_fin = int(mes_hasta[:4]), int(mes_hasta[5:7])
    ultimo_dia = min(date(año_fin, mes_fin, monthrange(año_fin, mes_fin)[1]), hoy)

    reglas = (leer_reglas or list_reglas)(tenant)
    filas, manuales_ok = (leer_manuales or _leer_manuales)(
        tenant, primer_dia.isoformat(), f"{mes_hasta}-28"
    )
    avisos = [] if manuales_ok else [AVISO_SIN_MANUALES]

    carga = None
    if primer_dia <= ultimo_dia:
        kwargs = {"cargador": cargador} if cargador else {}
        carga = cargar_egresos_cacheado(tenant, primer_dia, ultimo_dia, **kwargs)
        if carga is None:
            avisos.append(AVISO_SIN_EGRESOS)
        elif carga.aviso:
            avisos.append(carga.aviso)
    sghermes = agrupar_egresos(
        carga.egresos if carga else [], reglas.get("cuenta", {}), reglas.get("tercero", {})
    )
    combinados = combinar(meses, manuales_por_mes(filas), sghermes, reglas.get("categoria", {}))
    return GastosCombinados(
        meses=combinados,
        sghermes=sghermes,
        reglas=reglas,
        fuente_egresos=carga.fuente if carga else None,
        avisos=avisos,
    )


def gastos_del_balance(
    tenant: str, fecha_inicio: str, fecha_fin: str, **kwargs: Any
) -> tuple[dict[str, float], dict[str, Any]]:
    """Gastos diarios prorrateados para el balance y de dónde salieron.

    Devuelve (``{fecha: monto}``, info). En info, ``por_dia_sghermes`` y
    ``por_dia_manual`` permiten sumar cada fuente sobre los días que muestra
    el balance.
    """
    combinados = calcular(tenant, fecha_inicio[:7], fecha_fin[:7], **kwargs)
    totales = {m["mes"]: Decimal(str(m["total"])) for m in combinados.meses}
    totales_sg = {m["mes"]: Decimal(str(m["total_sghermes"])) for m in combinados.meses}
    totales_manual = {m["mes"]: Decimal(str(m["total_manual"])) for m in combinados.meses}
    info = {
        "por_dia_sghermes": prorratear(totales_sg, fecha_inicio, fecha_fin),
        "por_dia_manual": prorratear(totales_manual, fecha_inicio, fecha_fin),
        "por_clasificar": float(sum(
            (Decimal(str(m["por_clasificar"])) for m in combinados.meses), CERO
        )),
        "fuente_egresos": combinados.fuente_egresos,
        "aviso": " ".join(combinados.avisos) or None,
    }
    return prorratear(totales, fecha_inicio, fecha_fin), info


def cuenta_a_json(resumen: CuentaResumen) -> dict[str, Any]:
    clas = resumen.clasificacion
    return {
        "clave": resumen.clave,
        "editable": resumen.editable,
        "cuenta": resumen.cuenta,
        "nombre": resumen.nombre,
        "tipo": clas.tipo,
        "categoria": clas.categoria,
        "motivo": clas.motivo,
        "regla": clas.regla,
        "total": float(resumen.total),
        "documentos": len(resumen.documentos),
        "por_mes": {mes: float(valor) for mes, valor in sorted(resumen.por_mes.items())},
    }


def tercero_a_json(resumen: TerceroResumen) -> dict[str, Any]:
    clas = resumen.clasificacion
    return {
        "nit": resumen.nit,
        "nombre": resumen.nombre,
        "valor": resumen.regla,
        "tipo": clas.tipo if clas else None,
        "categoria": clas.categoria if clas else None,
        "total": float(resumen.total),
        "documentos": len(resumen.documentos),
        "por_mes": {mes: float(valor) for mes, valor in sorted(resumen.por_mes.items())},
        "por_clasificar_por_mes": {
            mes: float(valor) for mes, valor in sorted(resumen.por_clasificar_por_mes.items())
        },
    }


def limpiar_cache() -> None:
    with _cache_lock:
        _cache_egresos.clear()


def mes_actual_menos(meses: int, *, hoy: date | None = None) -> str:
    """YYYY-MM de hace ``meses`` meses (0 = este mes)."""
    referencia = (hoy or _hoy()).replace(day=1)
    for _ in range(meses):
        referencia = (referencia - timedelta(days=1)).replace(day=1)
    return referencia.strftime("%Y-%m")
