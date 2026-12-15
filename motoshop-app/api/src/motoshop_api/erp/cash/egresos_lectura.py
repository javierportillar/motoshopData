"""Lectura de comprobantes de egreso de SgHermes (S02 / CE) — Movimientos → Egresos.

SgHermes guarda el egreso en ``comprobantes`` (encabezado, filtrado por
``codclas='S02'``) y su causación en ``detcuentas``: la línea débito dice el
tipo real del egreso (cuenta de gasto o de pasivo) y la crédito de dónde salió
la plata (caja 1105, bancos 1110…). El concepto que escribe el usuario
("por concepto de") queda en ``obsegr``.

Fuentes, con el mismo criterio que las métricas de ventas:

- hoy y los ``VENTANA_DIAS_VIVO`` días anteriores: la MySQL del negocio;
- los días más viejos, o todo el rango cuando no hay MySQL (Render, base caída):
  el silver del DuckDB (``silver_fact_egresos`` + ``_detalle``, que llena
  ``pipeline/egresos.py``).

Los importes viajan como texto con dos decimales, igual que el resto de la API
del ERP. Los anulados (``estegr='A'``) se listan pero no suman.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

logger = logging.getLogger("motoshop.erp.cash.egresos")

#: ``comprobantes.codclas`` del comprobante de egreso.
CLASE_EGRESO = "S02"

#: Rango máximo que acepta una consulta (un año y un mes).
MAX_DIAS_RANGO = 400

CERO = Decimal("0")
CENTAVO = Decimal("0.01")

#: Grupos del PUC colombiano (dos primeros dígitos de la cuenta).
GRUPOS_PUC: dict[str, str] = {
    "11": "Disponible (caja y bancos)",
    "12": "Inversiones",
    "13": "Deudores y anticipos",
    "14": "Inventarios",
    "15": "Propiedades, planta y equipo",
    "16": "Intangibles",
    "17": "Diferidos",
    "21": "Obligaciones financieras",
    "22": "Proveedores",
    "23": "Cuentas por pagar",
    "24": "Impuestos por pagar",
    "25": "Obligaciones laborales",
    "26": "Pasivos estimados",
    "28": "Otros pasivos",
    "31": "Capital",
    "33": "Reservas",
    "36": "Resultados del ejercicio",
    "37": "Resultados de ejercicios anteriores",
    "41": "Ingresos operacionales",
    "42": "Ingresos no operacionales",
    "51": "Gastos de administración",
    "52": "Gastos de ventas",
    "53": "Gastos no operacionales",
    "54": "Impuesto de renta",
    "61": "Costo de ventas",
    "62": "Compras",
}

SIN_DETALLE = "Sin detalle contable"


# ─── modelo interno ────────────────────────────────────────────────────


@dataclass
class Linea:
    item: int
    cuenta: str
    nombre_cuenta: str
    detalle: str
    debito: Decimal
    credito: Decimal
    nit: str


@dataclass
class Egreso:
    numero: str
    prefijo: str
    fecha_hora: datetime | None
    fecha: date
    nit: str
    tercero: str
    concepto: str
    total: Decimal
    forma_pago: str
    caja: str
    estado: str
    fuente: str
    lineas: list[Linea] = field(default_factory=list)

    @property
    def anulado(self) -> bool:
        return self.estado == "A"

    def cuenta_principal(self) -> Linea | None:
        debitos = [linea for linea in self.lineas if linea.debito > 0]
        return max(debitos, key=lambda linea: linea.debito) if debitos else None

    def origen_principal(self) -> Linea | None:
        creditos = [linea for linea in self.lineas if linea.credito > 0]
        return max(creditos, key=lambda linea: linea.credito) if creditos else None


@dataclass
class Carga:
    egresos: list[Egreso]
    fuente: str  # "en_vivo" | "respaldo" | "mixto"
    aviso: str | None = None


# ─── utilidades ────────────────────────────────────────────────────────


def _texto(valor: Any) -> str:
    return "" if valor is None else str(valor).strip()


def _dinero(valor: Any) -> Decimal:
    try:
        return Decimal(str(valor or 0)).quantize(CENTAVO, rounding=ROUND_HALF_UP)
    except Exception:  # noqa: BLE001 — basura legacy cuenta como cero
        return CERO


def _importe(valor: Decimal) -> str:
    return f"{valor.quantize(CENTAVO, rounding=ROUND_HALF_UP):.2f}"


def _entero(valor: Any) -> int:
    try:
        return int(float(valor or 0))
    except (TypeError, ValueError):
        return 0


def _fecha_hora(valor: Any) -> datetime | None:
    if isinstance(valor, datetime):
        return valor
    if isinstance(valor, date):
        return datetime(valor.year, valor.month, valor.day)
    texto = _texto(valor)
    if not texto or texto.startswith("0000"):
        return None
    for formato in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(texto[:19], formato)
        except ValueError:
            continue
    return None


def _fecha(valor: Any) -> date | None:
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    ts = _fecha_hora(valor)
    return ts.date() if ts else None


def _clave_numero(numero: str) -> tuple[int, str]:
    return (int(numero), numero) if numero.isdigit() else (0, numero)


def grupo_puc(cuenta: str) -> tuple[str, str]:
    """Grupo de dos dígitos del PUC y su nombre legible."""
    codigo = cuenta[:2]
    if not codigo:
        return "", SIN_DETALLE
    return codigo, GRUPOS_PUC.get(codigo, f"Grupo {codigo}")


def tipo_origen(cuenta: str) -> str:
    """De dónde salió la plata según la cuenta acreditada."""
    if cuenta.startswith("1105"):
        return "caja"
    if cuenta.startswith(("1110", "1115", "1120", "1125")):
        return "banco"
    return "otro" if cuenta else "sin_detalle"


# ─── normalización ─────────────────────────────────────────────────────


def egresos_desde_filas(
    encabezados: Iterable[dict[str, Any]],
    lineas: Iterable[dict[str, Any]],
    *,
    fuente: str,
) -> list[Egreso]:
    """Filas de MySQL o del silver (ya con nombres comunes) → ``Egreso``.

    Claves esperadas en ``encabezados``: numero, prefijo, fecha_hora, fecha,
    nit, tercero, concepto, total, forma_pago, caja, estado. En ``lineas``:
    numero, item, cuenta, nombre_cuenta, detalle, debito, credito, nit.

    Un número repetido (``comprobantes`` no tiene PK) se queda con el
    encabezado más reciente, para no contar dos veces el mismo egreso.
    """
    por_numero: dict[str, Egreso] = {}
    for fila in encabezados:
        numero = _texto(fila.get("numero"))
        fecha_hora = _fecha_hora(fila.get("fecha_hora"))
        fecha = _fecha(fila.get("fecha")) or (fecha_hora.date() if fecha_hora else None)
        if not numero or fecha is None:
            continue
        egreso = Egreso(
            numero=numero,
            prefijo=_texto(fila.get("prefijo")) or "CE",
            fecha_hora=fecha_hora,
            fecha=fecha,
            nit=_texto(fila.get("nit")),
            tercero=_texto(fila.get("tercero")),
            concepto=_texto(fila.get("concepto")),
            total=_dinero(fila.get("total")),
            forma_pago=_texto(fila.get("forma_pago")),
            caja=_texto(fila.get("caja")),
            estado=_texto(fila.get("estado")).upper(),
            fuente=fuente,
        )
        previo = por_numero.get(numero)
        if previo is None or (egreso.fecha_hora or datetime.min) >= (
            previo.fecha_hora or datetime.min
        ):
            por_numero[numero] = egreso

    for fila in lineas:
        egreso = por_numero.get(_texto(fila.get("numero")))
        if egreso is None:
            continue
        egreso.lineas.append(
            Linea(
                item=_entero(fila.get("item")),
                cuenta=_texto(fila.get("cuenta")),
                nombre_cuenta=_texto(fila.get("nombre_cuenta")),
                detalle=_texto(fila.get("detalle")),
                debito=_dinero(fila.get("debito")),
                credito=_dinero(fila.get("credito")),
                nit=_texto(fila.get("nit")),
            )
        )
    for egreso in por_numero.values():
        egreso.lineas.sort(key=lambda linea: (linea.item, linea.cuenta))
    return list(por_numero.values())


# ─── fuentes ───────────────────────────────────────────────────────────


class LectorEgresos(Protocol):
    def vivo_disponible(self) -> bool: ...

    def leer_vivo(self, desde: date, hasta: date) -> list[Egreso]: ...

    def leer_respaldo(self, desde: date, hasta: date) -> list[Egreso]: ...


class RespaldoSinEgresos(Exception):
    """El DuckDB del negocio todavía no trae las tablas de egresos."""


_SQL_VIVO_ENCABEZADOS = """
    SELECT numegr AS numero, preegr AS prefijo, fecegr AS fecha_hora,
           nitter AS nit, cliegr AS tercero, obsegr AS concepto,
           totegr AS total, codpag AS forma_pago, codcaj AS caja,
           estegr AS estado
    FROM comprobantes
    WHERE codclas = :clase AND fecegr >= :inicio AND fecegr < :fin
"""

_SQL_VIVO_LINEAS = """
    SELECT d.numnum AS numero, d.numite AS item, d.codcue AS cuenta,
           p.nomcue AS nombre_cuenta, d.detcue AS detalle,
           d.valdeb AS debito, d.valhab AS credito, d.nitter AS nit
    FROM detcuentas d
    LEFT JOIN cuentaspuc p ON p.codcue = d.codcue
    WHERE d.codclas = :clase AND d.numnum IN :numeros
"""

_SQL_RESPALDO_ENCABEZADOS = """
    SELECT num_documento AS numero, prefijo, fecha_documento_ts AS fecha_hora,
           business_date AS fecha, nit_tercero AS nit, nombre_tercero AS tercero,
           concepto, total, cod_formapago AS forma_pago, cod_caja AS caja,
           estado_documento AS estado
    FROM silver_fact_egresos
    WHERE business_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)
"""

_SQL_RESPALDO_LINEAS = """
    SELECT num_documento AS numero, num_item AS item, cod_cuenta AS cuenta,
           nombre_cuenta, detalle, debito, credito, nit_tercero AS nit
    FROM silver_fact_egresos_detalle
    WHERE business_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)
"""


class LectorEgresosReal:
    """MySQL del nodo para la ventana en vivo; DuckDB del tenant para el resto."""

    def __init__(
        self,
        tenant: str,
        *,
        engine_factory: Callable[[], Any] | None = None,
        consulta_respaldo: Callable[[str, list[Any]], list[dict[str, Any]]] | None = None,
    ) -> None:
        self._tenant = tenant
        self._engine_factory = engine_factory
        self._consulta_respaldo = consulta_respaldo

    def vivo_disponible(self) -> bool:
        from motoshop_api.metrics.mysql_live_sales import mysql_vivo_disponible

        return mysql_vivo_disponible(self._tenant, mysql_engine_factory=self._engine_factory)

    def _engine(self) -> Any:
        if self._engine_factory is not None:
            return self._engine_factory()
        from motoshop_api.db.engine import get_engine

        return get_engine()

    def leer_vivo(self, desde: date, hasta: date) -> list[Egreso]:
        from sqlalchemy import bindparam, text

        parametros = {
            "clase": CLASE_EGRESO,
            "inicio": f"{desde.isoformat()} 00:00:00",
            "fin": f"{(hasta + timedelta(days=1)).isoformat()} 00:00:00",
        }
        with self._engine().connect() as conn:
            encabezados = [
                dict(fila._mapping)
                for fila in conn.execute(text(_SQL_VIVO_ENCABEZADOS), parametros)
            ]
            numeros = sorted({_texto(e.get("numero")) for e in encabezados} - {""})
            lineas: list[dict[str, Any]] = []
            if numeros:
                sql_lineas = text(_SQL_VIVO_LINEAS).bindparams(
                    bindparam("numeros", expanding=True)
                )
                lineas = [
                    dict(fila._mapping)
                    for fila in conn.execute(
                        sql_lineas, {"clase": CLASE_EGRESO, "numeros": numeros}
                    )
                ]
        return egresos_desde_filas(encabezados, lineas, fuente="en_vivo")

    def _consultar(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        if self._consulta_respaldo is not None:
            return self._consulta_respaldo(sql, params)
        from motoshop_api.metrics.repo_duckdb import get_duckdb_repo

        return get_duckdb_repo(self._tenant)._query(sql, params)

    def leer_respaldo(self, desde: date, hasta: date) -> list[Egreso]:
        import duckdb

        params = [desde.isoformat(), hasta.isoformat()]
        try:
            encabezados = self._consultar(_SQL_RESPALDO_ENCABEZADOS, params)
            lineas = self._consultar(_SQL_RESPALDO_LINEAS, params)
        except duckdb.CatalogException as exc:
            raise RespaldoSinEgresos(str(exc)) from exc
        return egresos_desde_filas(encabezados, lineas, fuente="respaldo")


def get_lector_egresos(tenant: str) -> LectorEgresos:
    return LectorEgresosReal(tenant)


# ─── combinación de fuentes ────────────────────────────────────────────

AVISO_SIN_PC = (
    "La PC del negocio no respondió: los egresos de los últimos días salen del "
    "respaldo de la nube y pueden faltar los de los últimos minutos."
)
AVISO_RESPALDO_PARCIAL = (
    "Los egresos anteriores al {dia} todavía no están en el respaldo de la nube: "
    "se cargan en la próxima captura de la PC."
)
AVISO_RESPALDO_VACIO = (
    "El respaldo de la nube todavía no trae egresos: se cargan en la próxima "
    "captura de la PC."
)


def cargar_egresos(
    lector: LectorEgresos,
    desde: date,
    hasta: date,
    *,
    inicio_ventana: date,
) -> Carga:
    """Egresos entre ``desde`` y ``hasta`` (inclusive) combinando las fuentes.

    Desde ``inicio_ventana`` se lee la MySQL; antes, el respaldo. Si la MySQL
    no está (Render) o falla, el respaldo cubre todo el rango y se avisa.
    """
    vivo_desde = max(desde, inicio_ventana)
    pide_vivo = vivo_desde <= hasta
    respaldo_hasta = min(hasta, inicio_ventana - timedelta(days=1))
    pide_respaldo = desde <= respaldo_hasta

    egresos: list[Egreso] = []
    fuentes: set[str] = set()
    vivo_fallo = False
    respaldo_faltante = False

    if pide_vivo:
        if lector.vivo_disponible():
            try:
                egresos.extend(lector.leer_vivo(vivo_desde, hasta))
                fuentes.add("en_vivo")
            except Exception as exc:  # noqa: BLE001 — la base caída no tumba la vista
                logger.warning("egresos_vivo_no_disponible error=%s", type(exc).__name__)
                vivo_fallo = True
        else:
            vivo_fallo = True
        if vivo_fallo:
            pide_respaldo, respaldo_hasta = True, hasta

    if pide_respaldo:
        try:
            egresos.extend(lector.leer_respaldo(desde, respaldo_hasta))
            fuentes.add("respaldo")
        except RespaldoSinEgresos:
            respaldo_faltante = True

    avisos: list[str] = []
    if vivo_fallo:
        avisos.append(AVISO_SIN_PC)
    if respaldo_faltante:
        avisos.append(
            AVISO_RESPALDO_PARCIAL.format(dia=vivo_desde.isoformat())
            if "en_vivo" in fuentes
            else AVISO_RESPALDO_VACIO
        )
    aviso = " ".join(avisos) or None

    fuente = "mixto" if len(fuentes) > 1 else (next(iter(fuentes)) if fuentes else "respaldo")
    egresos.sort(
        key=lambda e: (e.fecha_hora or datetime.combine(e.fecha, datetime.min.time()),
                       _clave_numero(e.numero)),
        reverse=True,
    )
    return Carga(egresos=egresos, fuente=fuente, aviso=aviso)


# ─── salida JSON ───────────────────────────────────────────────────────


def egreso_a_json(egreso: Egreso) -> dict[str, Any]:
    cuenta = egreso.cuenta_principal()
    origen = egreso.origen_principal()
    grupo, grupo_nombre = grupo_puc(cuenta.cuenta if cuenta else "")
    return {
        "numero": egreso.numero,
        "prefijo": egreso.prefijo,
        "documento": f"{egreso.prefijo}{egreso.numero}",
        "fecha": egreso.fecha.isoformat(),
        "hora": egreso.fecha_hora.strftime("%H:%M") if egreso.fecha_hora else "",
        "nit": egreso.nit,
        "tercero": egreso.tercero,
        "concepto": egreso.concepto,
        "total": _importe(egreso.total),
        "estado": egreso.estado,
        "anulado": egreso.anulado,
        "forma_pago": egreso.forma_pago,
        "caja": egreso.caja,
        "cuenta": cuenta.cuenta if cuenta else "",
        "nombre_cuenta": (cuenta.nombre_cuenta or cuenta.detalle) if cuenta else "",
        "grupo": grupo,
        "grupo_nombre": grupo_nombre,
        "origen_cuenta": origen.cuenta if origen else "",
        "origen_nombre": (origen.nombre_cuenta or origen.detalle) if origen else "",
        "origen_tipo": tipo_origen(origen.cuenta if origen else ""),
        "fuente": egreso.fuente,
        "lineas": [
            {
                "item": linea.item,
                "cuenta": linea.cuenta,
                "nombre_cuenta": linea.nombre_cuenta,
                "detalle": linea.detalle,
                "debito": _importe(linea.debito),
                "credito": _importe(linea.credito),
                "nit": linea.nit,
            }
            for linea in egreso.lineas
        ],
    }


def _meses(desde: date, hasta: date) -> list[str]:
    meses: list[str] = []
    año, mes = desde.year, desde.month
    while (año, mes) <= (hasta.year, hasta.month):
        meses.append(f"{año:04d}-{mes:02d}")
        año, mes = (año + 1, 1) if mes == 12 else (año, mes + 1)
    return meses


def _ordenar(filas: dict[Any, dict[str, Any]], limite: int | None = None) -> list[dict]:
    salida = sorted(filas.values(), key=lambda f: (-f["_total"], -f["documentos"]))
    if limite is not None:
        salida = salida[:limite]
    return [
        {**{k: v for k, v in fila.items() if k not in {"_total", "_docs"}},
         "total": _importe(fila["_total"])}
        for fila in salida
    ]


def resumir(egresos: list[Egreso], desde: date, hasta: date) -> dict[str, Any]:
    """Totales, mes a mes y repartos por tipo (grupo PUC), cuenta, origen y tercero."""
    vigentes = [e for e in egresos if not e.anulado]
    total = sum((e.total for e in vigentes), CERO)

    por_mes = {
        mes: {"mes": mes, "documentos": 0, "anulados": 0, "_total": CERO}
        for mes in _meses(desde, hasta)
    }
    for egreso in egresos:
        fila = por_mes.get(egreso.fecha.strftime("%Y-%m"))
        if fila is None:
            continue
        if egreso.anulado:
            fila["anulados"] += 1
        else:
            fila["documentos"] += 1
            fila["_total"] += egreso.total

    por_grupo: dict[str, dict[str, Any]] = {}
    por_cuenta: dict[str, dict[str, Any]] = {}
    por_origen: dict[tuple[str, str], dict[str, Any]] = {}
    por_tercero: dict[str, dict[str, Any]] = {}

    def _sumar(destino: dict, clave: Any, base: dict, valor: Decimal, numero: str) -> None:
        fila = destino.setdefault(clave, {**base, "documentos": 0, "_total": CERO, "_docs": set()})
        fila["_total"] += valor
        if numero not in fila["_docs"]:
            fila["_docs"].add(numero)
            fila["documentos"] += 1

    for egreso in vigentes:
        debitos = [linea for linea in egreso.lineas if linea.debito > 0]
        if not debitos:
            _sumar(por_grupo, "", {"grupo": "", "nombre": SIN_DETALLE}, egreso.total, egreso.numero)
            _sumar(
                por_cuenta, "",
                {"cuenta": "", "nombre": SIN_DETALLE, "grupo": ""},
                egreso.total, egreso.numero,
            )
        for linea in debitos:
            grupo, nombre_grupo = grupo_puc(linea.cuenta)
            _sumar(por_grupo, grupo, {"grupo": grupo, "nombre": nombre_grupo},
                   linea.debito, egreso.numero)
            _sumar(
                por_cuenta, linea.cuenta,
                {"cuenta": linea.cuenta,
                 "nombre": linea.nombre_cuenta or linea.detalle,
                 "grupo": grupo},
                linea.debito, egreso.numero,
            )

        creditos = [linea for linea in egreso.lineas if linea.credito > 0]
        if not creditos:
            _sumar(por_origen, ("sin_detalle", ""),
                   {"tipo": "sin_detalle", "cuenta": "", "nombre": SIN_DETALLE},
                   egreso.total, egreso.numero)
        for linea in creditos:
            _sumar(
                por_origen, (tipo_origen(linea.cuenta), linea.cuenta),
                {"tipo": tipo_origen(linea.cuenta), "cuenta": linea.cuenta,
                 "nombre": linea.nombre_cuenta or linea.detalle},
                linea.credito, egreso.numero,
            )

        _sumar(por_tercero, egreso.nit or egreso.tercero,
               {"nit": egreso.nit, "nombre": egreso.tercero},
               egreso.total, egreso.numero)

    return {
        "totales": {
            "documentos": len(vigentes),
            "anulados": len(egresos) - len(vigentes),
            "total": _importe(total),
            "promedio": _importe(total / len(vigentes)) if vigentes else _importe(CERO),
        },
        "por_mes": [
            {"mes": f["mes"], "documentos": f["documentos"], "anulados": f["anulados"],
             "total": _importe(f["_total"])}
            for f in por_mes.values()
        ],
        "por_grupo": _ordenar(por_grupo),
        "por_cuenta": _ordenar(por_cuenta),
        "por_origen": _ordenar(por_origen),
        "por_tercero": _ordenar(por_tercero, limite=10),
    }
