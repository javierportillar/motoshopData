"""Ventas abiertas ("colgadas") de la caja, guardadas en la PC del negocio.

Cada caja ya guarda sus ventas en espera en el navegador (para no perderlas al
recargar). Aquí queda además una copia en la PC del negocio, para que un admin
vea las de todas las cajeras y pueda traer una a su caja y cobrarla.

Por qué un SQLite en la PC (y no MySQL ni la nube):

- La caja sólo factura con la PC encendida: las ventas viven en su SgHermes.
- No hace falta crear tablas en MySQL ni dar permisos a mano: el archivo se
  crea solo y el cambio llega con el despliegue normal.
- Cada PC corre un solo proceso de API: las transacciones de SQLite bastan para
  que "traer" y "cobrar" la misma venta no se pisen.

Reglas:

- La caja manda la foto completa de sus ventas con productos o cliente
  (``sincronizar``). Las que ya no manda se cobraron o se descartaron. La foto
  es por navegador (``dispositivo``): el mismo usuario abierto en dos equipos
  no borra las ventas del otro.
- Una venta traída por el admin queda a su nombre y no vuelve a la cajera
  aunque su navegador la siga mandando; ella recibe el aviso en ``tomadas``.
- Cobrar una venta que el admin se llevó se rechaza (``reservar_cobro``): así
  la misma venta no se factura dos veces.
- Una venta con el cobro abierto en la caja (p. ej. esperando la verificación
  del banco) no se puede traer: el cliente quizá ya pagó en esa caja.
- Todo se olvida pasadas ``EDAD_MAXIMA_S``, igual que en el navegador.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

#: Igual que EDAD_MAXIMA_MS del navegador: una venta de ayer no se recupera.
EDAD_MAXIMA_S = 12 * 60 * 60
#: Más pestañas que esto no caben en la caja (MAX_VENTAS_ABIERTAS del front).
MAX_VENTAS_POR_CAJA = 6
#: Una factura tarda segundos; pasado esto un cobro que no terminó ya no bloquea.
COBRO_EN_CURSO_S = 120
#: Un cobro abierto bloquea "traer" mientras la caja lo siga reportando. Si la
#: caja se cerró o perdió la conexión, pasado esto la venta se puede traer.
COBRO_ABIERTO_S = 10 * 60
#: Tope por venta guardada: una venta normal pesa pocos KB.
MAX_BYTES_POR_VENTA = 256 * 1024

_ID_VALIDO = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RUTA_POR_DEFECTO = Path(__file__).resolve().parents[4] / "out" / "pos_ventas_abiertas.sqlite3"

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS ventas_abiertas (
  tenant          TEXT    NOT NULL,
  venta_id        TEXT    NOT NULL,
  usuario         TEXT    NOT NULL,
  dispositivo     TEXT    NOT NULL DEFAULT '',
  nombre_usuario  TEXT    NOT NULL,
  activa          INTEGER NOT NULL DEFAULT 0,
  datos           TEXT    NOT NULL,
  actualizada_en  REAL    NOT NULL,
  reportada_en    REAL    NOT NULL,
  cobro_abierto   INTEGER NOT NULL DEFAULT 0,
  cobrando_en     REAL,
  PRIMARY KEY (tenant, venta_id)
);
CREATE TABLE IF NOT EXISTS ventas_tomadas (
  tenant       TEXT NOT NULL,
  venta_id     TEXT NOT NULL,
  de_usuario   TEXT NOT NULL,
  por_usuario  TEXT NOT NULL,
  por_nombre   TEXT NOT NULL,
  numero       INTEGER,
  tomada_en    REAL NOT NULL,
  PRIMARY KEY (tenant, venta_id)
);
"""


class VentaNoValida(ValueError):
    """La caja mandó algo que no es una venta abierta."""


class VentaNoDisponible(LookupError):
    """La venta ya no está en espera: la cobraron, la descartaron o venció."""


class VentaEnCobro(Exception):
    """La cajera está facturando esta venta en este momento."""


class VentaTomada(Exception):
    """Otra persona se llevó esta venta a su caja."""

    def __init__(self, por_nombre: str) -> None:
        super().__init__(por_nombre)
        self.por_nombre = por_nombre


def _en_cobro(
    ahora: float, reportada_en: float, cobro_abierto: int, cobrando_en: float | None
) -> bool:
    """¿La caja dueña la está cobrando? (cobro abierto o factura en curso)."""
    if cobrando_en is not None and ahora - cobrando_en < COBRO_EN_CURSO_S:
        return True
    return bool(cobro_abierto) and ahora - reportada_en < COBRO_ABIERTO_S


def _validar_dispositivo(dispositivo: str | None) -> str:
    if not dispositivo:
        return ""
    if not isinstance(dispositivo, str) or not _ID_VALIDO.fullmatch(dispositivo):
        raise VentaNoValida("dispositivo inválido")
    return dispositivo


def validar_id(venta_id: str) -> str:
    if not isinstance(venta_id, str) or not _ID_VALIDO.fullmatch(venta_id):
        raise VentaNoValida("id de venta inválido")
    return venta_id


class AlmacenVentasAbiertas:
    """Ventas abiertas de todas las cajas de un negocio, en un archivo SQLite."""

    def __init__(self, ruta: Path) -> None:
        self.ruta = ruta
        self._lock = threading.Lock()
        self._listo = False

    @contextmanager
    def _transaccion(self) -> Iterator[sqlite3.Connection]:
        """Transacción exclusiva: lectura y escritura de una operación juntas."""
        with self._lock:
            self.ruta.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(self.ruta, timeout=5, isolation_level=None)
            try:
                if not self._listo:
                    con.executescript(_ESQUEMA)
                    self._listo = True
                con.execute("BEGIN IMMEDIATE")
                try:
                    yield con
                except BaseException:
                    con.execute("ROLLBACK")
                    raise
                con.execute("COMMIT")
            finally:
                con.close()

    @staticmethod
    def _purgar(con: sqlite3.Connection, ahora: float) -> None:
        limite = ahora - EDAD_MAXIMA_S
        con.execute("DELETE FROM ventas_abiertas WHERE actualizada_en < ?", (limite,))
        con.execute("DELETE FROM ventas_tomadas WHERE tomada_en < ?", (limite,))

    def sincronizar(
        self,
        tenant: str,
        usuario: str,
        nombre: str,
        ventas: list[dict[str, Any]],
        activa_id: str | None = None,
        ahora: float | None = None,
        en_cobro: list[str] | None = None,
        dispositivo: str = "",
    ) -> list[dict[str, Any]]:
        """Deja guardadas exactamente las ventas que manda esta caja.

        ``en_cobro`` son las ventas con el cobro abierto en esta caja.
        Devuelve las ventas de este usuario que otra persona se llevó, para
        que su caja las quite de sus pestañas.
        """
        ahora = time.time() if ahora is None else ahora
        dispositivo = _validar_dispositivo(dispositivo)
        if len(ventas) > MAX_VENTAS_POR_CAJA:
            raise VentaNoValida(f"más de {MAX_VENTAS_POR_CAJA} ventas abiertas")
        cobros = set(en_cobro or ())
        filas: list[tuple[str, int, int, str]] = []
        for venta in ventas:
            if not isinstance(venta, dict):
                raise VentaNoValida("venta inválida")
            venta_id = validar_id(venta.get("id"))
            datos = json.dumps(venta, ensure_ascii=False, separators=(",", ":"))
            if len(datos.encode("utf-8")) > MAX_BYTES_POR_VENTA:
                raise VentaNoValida("venta demasiado grande")
            filas.append((venta_id, int(venta_id == activa_id), int(venta_id in cobros), datos))

        with self._transaccion() as con:
            self._purgar(con, ahora)
            # Ventas de otros cajeros que alguien más se llevó: no se reviven.
            tomadas_por_otro = {
                fila[0]
                for fila in con.execute(
                    "SELECT venta_id FROM ventas_tomadas WHERE tenant = ? AND por_usuario <> ?",
                    (tenant, usuario),
                )
            }
            enviadas: list[str] = []
            for venta_id, activa, cobro, datos in filas:
                if venta_id in tomadas_por_otro:
                    continue
                enviadas.append(venta_id)
                con.execute(
                    "INSERT INTO ventas_abiertas (tenant, venta_id, usuario, dispositivo, "
                    "nombre_usuario, activa, datos, actualizada_en, reportada_en, cobro_abierto) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (tenant, venta_id) DO UPDATE SET usuario = excluded.usuario, "
                    "dispositivo = excluded.dispositivo, "
                    "nombre_usuario = excluded.nombre_usuario, activa = excluded.activa, "
                    "datos = excluded.datos, reportada_en = excluded.reportada_en, "
                    "cobro_abierto = excluded.cobro_abierto, "
                    # La caja manda su foto cada poco aunque no cambie: la hora
                    # sólo se mueve cuando la venta cambió de verdad.
                    "actualizada_en = CASE WHEN ventas_abiertas.datos = excluded.datos "
                    "THEN ventas_abiertas.actualizada_en ELSE excluded.actualizada_en END",
                    (tenant, venta_id, usuario, dispositivo, nombre, activa, datos, ahora, ahora,
                     cobro),
                )
            marcadores = ",".join("?" for _ in enviadas)
            con.execute(
                "DELETE FROM ventas_abiertas WHERE tenant = ? AND usuario = ? AND dispositivo = ?"
                + (f" AND venta_id NOT IN ({marcadores})" if enviadas else ""),
                (tenant, usuario, dispositivo, *enviadas),
            )
            tomadas = con.execute(
                "SELECT venta_id, por_nombre, numero, tomada_en FROM ventas_tomadas "
                "WHERE tenant = ? AND de_usuario = ? AND por_usuario <> ? ORDER BY tomada_en",
                (tenant, usuario, usuario),
            ).fetchall()
        return [
            {"venta_id": v, "por_nombre": por, "numero": numero, "tomada_en": en}
            for v, por, numero, en in tomadas
        ]

    def listar(self, tenant: str, ahora: float | None = None) -> list[dict[str, Any]]:
        """Todas las ventas abiertas del negocio, las más recientes primero."""
        ahora = time.time() if ahora is None else ahora
        with self._transaccion() as con:
            self._purgar(con, ahora)
            filas = con.execute(
                "SELECT venta_id, usuario, nombre_usuario, activa, datos, actualizada_en, "
                "reportada_en, cobro_abierto, cobrando_en "
                "FROM ventas_abiertas WHERE tenant = ? ORDER BY actualizada_en DESC",
                (tenant,),
            ).fetchall()
        return [
            {
                "venta_id": venta_id,
                "usuario": usuario,
                "nombre_usuario": nombre,
                "activa": bool(activa),
                "actualizada_en": en,
                "en_cobro": _en_cobro(ahora, reportada, cobro, cobrando),
                "venta": json.loads(datos),
            }
            for venta_id, usuario, nombre, activa, datos, en, reportada, cobro, cobrando in filas
        ]

    def tomar(
        self,
        tenant: str,
        venta_id: str,
        usuario: str,
        nombre: str,
        ahora: float | None = None,
        dispositivo: str = "",
    ) -> dict[str, Any]:
        """Pasa la venta a `usuario` (en su navegador `dispositivo`).

        Devuelve la venta y quién la tenía."""
        validar_id(venta_id)
        dispositivo = _validar_dispositivo(dispositivo)
        ahora = time.time() if ahora is None else ahora
        with self._transaccion() as con:
            self._purgar(con, ahora)
            fila = con.execute(
                "SELECT usuario, nombre_usuario, datos, reportada_en, cobro_abierto, "
                "cobrando_en FROM ventas_abiertas WHERE tenant = ? AND venta_id = ?",
                (tenant, venta_id),
            ).fetchone()
            if fila is None:
                raise VentaNoDisponible(venta_id)
            dueno, nombre_dueno, datos, reportada, cobro, cobrando_en = fila
            if dueno != usuario and _en_cobro(ahora, reportada, cobro, cobrando_en):
                raise VentaEnCobro(nombre_dueno)
            venta = json.loads(datos)
            if dueno != usuario:
                numero = venta.get("numero") if isinstance(venta.get("numero"), int) else None
                con.execute(
                    "INSERT OR REPLACE INTO ventas_tomadas "
                    "(tenant, venta_id, de_usuario, por_usuario, por_nombre, numero, tomada_en) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (tenant, venta_id, dueno, usuario, nombre, numero, ahora),
                )
                con.execute(
                    "UPDATE ventas_abiertas SET usuario = ?, dispositivo = ?, nombre_usuario = ?, "
                    "activa = 0, cobro_abierto = 0, actualizada_en = ?, reportada_en = ? "
                    "WHERE tenant = ? AND venta_id = ?",
                    (usuario, dispositivo, nombre, ahora, ahora, tenant, venta_id),
                )
        return {"venta": venta, "de_usuario": dueno, "de_nombre": nombre_dueno}

    def reservar_cobro(
        self, tenant: str, venta_id: str, usuario: str, ahora: float | None = None
    ) -> None:
        """Antes de facturar: falla si otra persona se llevó la venta; si no,
        la marca "en cobro" para que nadie se la lleve mientras se factura."""
        validar_id(venta_id)
        ahora = time.time() if ahora is None else ahora
        with self._transaccion() as con:
            fila = con.execute(
                "SELECT por_usuario, por_nombre FROM ventas_tomadas "
                "WHERE tenant = ? AND venta_id = ?",
                (tenant, venta_id),
            ).fetchone()
            if fila is not None and fila[0] != usuario:
                raise VentaTomada(fila[1])
            con.execute(
                "UPDATE ventas_abiertas SET cobrando_en = ? WHERE tenant = ? AND venta_id = ?",
                (ahora, tenant, venta_id),
            )

    def liberar_cobro(self, tenant: str, venta_id: str) -> None:
        """La factura no salió: la venta vuelve a poder traerse."""
        with self._transaccion() as con:
            con.execute(
                "UPDATE ventas_abiertas SET cobrando_en = NULL WHERE tenant = ? AND venta_id = ?",
                (tenant, venta_id),
            )

    def marcar_cobrada(self, tenant: str, venta_id: str) -> None:
        """La venta se facturó: deja de estar abierta para todos."""
        with self._transaccion() as con:
            con.execute(
                "DELETE FROM ventas_abiertas WHERE tenant = ? AND venta_id = ?",
                (tenant, venta_id),
            )


_almacen: AlmacenVentasAbiertas | None = None
_almacen_lock = threading.Lock()


def get_almacen_ventas_abiertas() -> AlmacenVentasAbiertas | None:
    """El almacén de esta PC; ``None`` en la nube y en las pruebas."""
    from motoshop_api.config import settings

    if os.environ.get("RENDER") or settings.env == "test":
        return None
    global _almacen
    with _almacen_lock:
        if _almacen is None:
            ruta = os.environ.get("POS_VENTAS_ABIERTAS_DB")
            _almacen = AlmacenVentasAbiertas(Path(ruta) if ruta else _RUTA_POR_DEFECTO)
        return _almacen
