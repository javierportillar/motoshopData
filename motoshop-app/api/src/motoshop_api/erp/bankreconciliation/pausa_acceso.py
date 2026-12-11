"""Pausa persistente de accesos al portal y registro de inicios de sesión.

Bancolombia aplica un enfriamiento ("Debes esperar para volver a intentarlo")
cuando ve demasiados accesos, y bloquea el usuario 24 h tras tres claves
erradas. Cada login adicional durante ese estado lo prolonga. Este módulo es la
**única** puerta que deja pasar un login nuevo:

* **Pausa persistente**: vive en un archivo dentro del perfil del navegador
  (fuera del repo), así que sobrevive a reinicios de la API, recargas del POS y
  despliegues. Mientras está activa, el scraper no abre el navegador ni envía
  credenciales.
* **Escalado**: la primera pausa dura ``BANK_PAUSA_BASE_MINUTOS`` (15 por
  defecto) y cada pausa consecutiva duplica, hasta ``BANK_PAUSA_MAX_MINUTOS``
  (120 por defecto). Un login confirmado la reinicia.
* **Semi-apertura**: al vencer la pausa se permite UN intento. Si falla, la
  pausa vuelve con el nivel siguiente (los fallos consecutivos no se borran al
  vencer).
* **Registro**: cada login enviado, confirmado o fallido queda en un JSONL del
  perfil. Nunca guarda usuario, clave, OTP ni datos de movimientos.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Código estable cuando es el nodo (no el banco) el que frena el acceso.
CODIGO_ACCESO_EN_PAUSA = "acceso_en_pausa"

ENV_PAUSA_BASE_MIN = "BANK_PAUSA_BASE_MINUTOS"
ENV_PAUSA_MAX_MIN = "BANK_PAUSA_MAX_MINUTOS"
ENV_FALLOS_PARA_PAUSA = "BANK_PAUSA_FALLOS_LOGIN"

_BASE_MIN_POR_DEFECTO = 15
_MAX_MIN_POR_DEFECTO = 120
_FALLOS_POR_DEFECTO = 2

#: Códigos que pausan en el primer fallo: repetir el login los empeora.
#: (Los literales evitan un import circular con `scraper`.)
CODIGOS_PAUSA_INMEDIATA = frozenset({"banco_pide_esperar", "credencial_invalida"})
#: Credenciales erradas: tres intentos bloquean el usuario 24 h. Se pausa al máximo.
CODIGOS_PAUSA_MAXIMA = frozenset({"credencial_invalida"})

#: Tope del registro: al superarlo se conservan las últimas líneas.
_MAX_BYTES_REGISTRO = 512 * 1024
_LINEAS_CONSERVADAS = 2000

_LOCK = threading.Lock()


def _entero_env(nombre: str, por_defecto: int, minimo: int) -> int:
    bruto = os.environ.get(nombre, "").strip()
    if not bruto.isdigit():
        return por_defecto
    return max(minimo, int(bruto))


def _slug(tenant: str) -> str:
    limpio = "".join(c if (c.isalnum() or c in "-_") else "-" for c in tenant).strip("-")
    return limpio or "default"


@dataclass(frozen=True)
class EstadoPausa:
    """Foto de la pausa de un tenant (sin secretos)."""

    activa: bool
    hasta: datetime.datetime | None
    motivo: str | None
    nivel: int
    fallos_consecutivos: int

    def como_dict(self) -> dict[str, Any]:
        return {
            "activa": self.activa,
            "hasta": self.hasta.isoformat() if self.hasta else None,
            "motivo": self.motivo,
            "nivel": self.nivel,
            "fallos_login_consecutivos": self.fallos_consecutivos,
        }


class PausaDeAcceso:
    """Pausa persistente y registro de logins de un tenant en un perfil.

    Args:
        perfil: directorio del perfil del navegador (fuera del repo).
        tenant: tenant del nodo.
        reloj: reloj inyectable (hora local del nodo).
    """

    def __init__(
        self,
        perfil: Path,
        tenant: str,
        *,
        reloj: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._perfil = Path(perfil).expanduser()
        self._tenant = tenant
        self._reloj = reloj or (lambda: datetime.datetime.now())
        slug = _slug(tenant)
        self._ruta_estado = self._perfil / f".banco-pausa.{slug}.json"
        self._ruta_registro = self._perfil / f".banco-logins.{slug}.jsonl"

    # --- consulta ---

    def estado(self) -> EstadoPausa:
        datos = self._leer_estado()
        hasta = _fecha(datos.get("hasta"))
        activa = hasta is not None and self._reloj() < hasta
        return EstadoPausa(
            activa=activa,
            hasta=hasta,
            motivo=datos.get("motivo") if isinstance(datos.get("motivo"), str) else None,
            nivel=_int(datos.get("nivel")),
            fallos_consecutivos=_int(datos.get("fallos_consecutivos")),
        )

    def resumen(self, *, ultimos: int = 20) -> dict[str, Any]:
        """Estado de la pausa, conteo de eventos de hoy y los últimos eventos."""
        eventos = self._leer_registro()
        hoy = self._reloj().date().isoformat()
        conteo: dict[str, int] = {}
        for evento in eventos:
            if str(evento.get("t", "")).startswith(hoy):
                nombre = str(evento.get("evento", ""))
                conteo[nombre] = conteo.get(nombre, 0) + 1
        return {
            "pausa": self.estado().como_dict(),
            "eventos_hoy": conteo,
            "ultimos_eventos": eventos[-max(0, ultimos):][::-1],
        }

    # --- transiciones ---

    def registrar(self, evento: str, **detalle: Any) -> None:
        """Añade un evento al registro (best-effort: nunca tumba el scrape)."""
        linea = {"t": self._reloj().isoformat(timespec="seconds"), "evento": evento}
        linea.update({k: v for k, v in detalle.items() if v is not None})
        with _LOCK, contextlib.suppress(OSError):
            self._perfil.mkdir(parents=True, exist_ok=True)
            with self._ruta_registro.open("a", encoding="utf-8") as archivo:
                archivo.write(json.dumps(linea, ensure_ascii=False) + "\n")
            self._recortar_registro()

    def login_confirmado(self) -> None:
        """El banco aceptó el acceso: se reinician fallos, nivel y pausa."""
        self.registrar("login_confirmado")
        self._escribir_estado({"nivel": 0, "fallos_consecutivos": 0})

    def login_fallido(self, codigo: str) -> EstadoPausa:
        """Un login enviado que no se confirmó. Puede activar la pausa."""
        actual = self.estado()
        fallos = actual.fallos_consecutivos + 1
        self.registrar("login_fallido", codigo=codigo, fallos_consecutivos=fallos)
        umbral = _entero_env(ENV_FALLOS_PARA_PAUSA, _FALLOS_POR_DEFECTO, 1)
        if codigo in CODIGOS_PAUSA_INMEDIATA or fallos >= umbral:
            return self._activar(codigo, fallos=fallos, nivel_previo=actual.nivel)
        self._escribir_estado(
            {
                "nivel": actual.nivel,
                "fallos_consecutivos": fallos,
                "hasta": actual.hasta.isoformat() if actual.hasta else None,
                "motivo": actual.motivo,
            }
        )
        return self.estado()

    def liberar(self, *, por: str = "manual") -> None:
        """Quita la pausa a mano (admin). Conserva el registro."""
        self.registrar("pausa_liberada", por=por)
        self._escribir_estado({"nivel": 0, "fallos_consecutivos": 0})

    # --- internos ---

    def _activar(self, motivo: str, *, fallos: int, nivel_previo: int) -> EstadoPausa:
        base = _entero_env(ENV_PAUSA_BASE_MIN, _BASE_MIN_POR_DEFECTO, 1)
        maximo = max(base, _entero_env(ENV_PAUSA_MAX_MIN, _MAX_MIN_POR_DEFECTO, 1))
        nivel = nivel_previo + 1
        minutos = maximo if motivo in CODIGOS_PAUSA_MAXIMA else min(maximo, base * 2 ** (nivel - 1))
        hasta = self._reloj() + datetime.timedelta(minutes=minutos)
        self._escribir_estado(
            {
                "hasta": hasta.isoformat(timespec="seconds"),
                "motivo": motivo,
                "nivel": nivel,
                "fallos_consecutivos": fallos,
            }
        )
        self.registrar(
            "pausa_activada",
            codigo=motivo,
            minutos=minutos,
            hasta=hasta.isoformat(timespec="seconds"),
            nivel=nivel,
        )
        return self.estado()

    def _leer_estado(self) -> dict[str, Any]:
        try:
            datos = json.loads(self._ruta_estado.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return datos if isinstance(datos, dict) else {}

    def _escribir_estado(self, datos: dict[str, Any]) -> None:
        with _LOCK, contextlib.suppress(OSError):
            self._perfil.mkdir(parents=True, exist_ok=True)
            temporal = self._ruta_estado.with_suffix(".tmp")
            temporal.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
            os.replace(temporal, self._ruta_estado)

    def _leer_registro(self) -> list[dict[str, Any]]:
        try:
            lineas = self._ruta_registro.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        eventos: list[dict[str, Any]] = []
        for linea in lineas[-_LINEAS_CONSERVADAS:]:
            with contextlib.suppress(ValueError):
                dato = json.loads(linea)
                if isinstance(dato, dict):
                    eventos.append(dato)
        return eventos

    def _recortar_registro(self) -> None:
        """Mantiene el JSONL acotado (se llama con `_LOCK` tomado)."""
        try:
            if self._ruta_registro.stat().st_size <= _MAX_BYTES_REGISTRO:
                return
            lineas = self._ruta_registro.read_text(encoding="utf-8").splitlines()
            self._ruta_registro.write_text(
                "\n".join(lineas[-_LINEAS_CONSERVADAS:]) + "\n", encoding="utf-8"
            )
        except OSError:
            return


def _fecha(valor: Any) -> datetime.datetime | None:
    if not isinstance(valor, str) or not valor:
        return None
    try:
        return datetime.datetime.fromisoformat(valor)
    except ValueError:
        return None


def _int(valor: Any) -> int:
    try:
        return max(0, int(valor))
    except (TypeError, ValueError):
        return 0
