"""Scraper del portal Bancolombia: cuenta por etiqueta, paginación y OTP (S5).

Este módulo habla con el portal a través de un **doble** (`PortalSession`):
en producción es Playwright (`PlaywrightPortalSession`) y en las pruebas es
`tests/bank_fakes.PortalFalso`. El scraper no sabe cuál es: por eso la suite
offline corre **sin navegador y sin red**, y por eso el mismo código es el que
se ejecuta contra el portal real.

Garantías del módulo
--------------------

* **La cuenta se abre por etiqueta**, nunca por índice: el nodo declara
  `BANK_ACCOUNT_LABEL` y si esa etiqueta no está en la sesión el scrape falla
  con `cuenta_no_encontrada` **sin leer ninguna otra cuenta**.
* **Todo fallo deja cero movimientos**: el scraper arma la lista en memoria y
  sólo la devuelve cuando terminó bien; el error se propaga antes.
* **El OTP se pide en la consola del nodo** (`input()`), nunca en el navegador,
  y no se persiste ni se registra: no viaja en ningún log ni en el resultado.
* **Un nodo, una corrida**: `acquire_session_slot()` usa un lock file y un
  intervalo mínimo de 30 s dentro del perfil del navegador.
* **Playwright se importa perezosamente**: el paquete importa (y la suite
  offline corre) sin la dependencia instalada.

Lo que NO se puede verificar aquí
---------------------------------

El DOM real del portal nunca se vio. Los selectores viven en `portal_pages.py`
y esta navegación es una *hipótesis* razonable, no un hecho comprobable: hace
falta una corrida viva para confirmarla.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import importlib.metadata
import importlib.util
import json
import logging
import os
import random
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from motoshop_api.erp.bankreconciliation.diagnostico import (
    CorridaDiagnostico,
    capturar_snapshot_dom,
    obtener_logger_scraper,
    sanitizar_url_path,
)
from motoshop_api.erp.bankreconciliation.node_config import (
    CODIGO_ANTIBOT,
    CODIGO_CREDENCIAL_AUSENTE,
    CODIGO_CUENTA_NO_ENCONTRADA,
    CODIGO_PORTAL_NO_DISPONIBLE,
    CODIGO_SESION_EXPIRADA,
    PROFILE_MODE,
    REPO_ROOT,
    NodeConfig,
)
from motoshop_api.erp.bankreconciliation.parser import (
    FormatoDeMovimientoInvalido,
    MovementDirection,
    parse_movement_row,
)
from motoshop_api.erp.bankreconciliation.pausa_acceso import (
    CODIGO_ACCESO_EN_PAUSA,
    PausaDeAcceso,
)
from motoshop_api.erp.bankreconciliation.portal_pages import (
    CONTRATO_PORTAAL,
    ENV_URL_BASE,
    URL_BASE_PORTAAL,
    LocatorSpec,
    PortalContract,
)
from motoshop_api.erp.bankreconciliation.vault import CredentialVault, Entry, VaultError
from motoshop_api.erp.bankreconciliation.warm_session import (
    WarmSessionSlot,
    obtener_warm_runner,
    warm_session_enabled,
)

try:  # pragma: no cover - POSIX only
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "BankScrapeError",
    "BankScraper",
    "CODIGO_CREDENCIAL_INVALIDA",
    "CODIGO_SESION_CERRADA",
    "MARCAS_SESION_ABIERTA",
    "MOTIVO_CONCURRENTE",
    "MOTIVO_INTERVALO",
    "MOTIVO_PERFIL_DENTRO_DEL_REPO",
    "PlaywrightPortalSession",
    "PortalSession",
    "ScrapeResult",
    "ScrapedMovement",
    "SessionSlot",
    "SessionSlotError",
    "acquire_session_slot",
    "default_session_factory",
    "identificador_externo",
]

# --- Códigos de error del portal (estables; los documenta el runbook) ---

#: El portal rechazó la credencial o el código de un solo uso.
CODIGO_CREDENCIAL_INVALIDA = "credencial_invalida"

#: La misma cuenta entró desde otro dispositivo y el banco cerró esta sesión.
#: No es un fallo del nodo: el job vuelve a la cola y lo retoma otro nodo (o
#: el mismo, más tarde). Si se tratara como fallo, el operador vería un error
#: de redondeo cuando en realidad la cuenta está siendo usada en otra PC.
CODIGO_SESION_CERRADA = "sesion_cerrada_por_otro_dispositivo"

#: Bancolombia aplica enfriamiento temporal después de varios accesos.
#: No se debe reintentar automáticamente: cada login adicional prolonga el bloqueo.
CODIGO_BANCO_PIDE_ESPERAR = "banco_pide_esperar"

#: Motivos por los que no se puede tomar el turno de sesión del nodo.
MOTIVO_CONCURRENTE = "ejecucion_concurrente"
MOTIVO_INTERVALO = "intervalo_minimo"
MOTIVO_PERFIL_DENTRO_DEL_REPO = "perfil_dentro_del_repo"

#: Lock de exclusión mutua: vive en el perfil, así que es **por máquina**
#: (dos tenants sobre el mismo perfil NO pueden raspar a la vez).
NOMBRE_LOCK = ".banco-sesion.lock"

#: Granularidad de los sondeos del portal. Ajustado a 0.08 s para reaccionar
#: rápido a cambios de pantalla sin desperdiciar tiempo entre iteraciones.
SONDEO_S = 0.08

#: Prefijo de la marca de la corrida anterior. La marca es **por tenant**:
#: el intervalo mínimo acota las corridas *de un nodo* (un tenant), no las de
#: dos tenants distintos que compartieran el mismo directorio de perfil.
PREFIJO_STAMP = ".banco-sesion"

#: Variable de entorno para correr el navegador sin ventana.
ENV_HEADLESS = "BANK_BROWSER_HEADLESS"

#: Variable de entorno para elegir el navegador: `chrome` (real, por defecto:
#: es el que pasa la protección Imperva/Incapsula del portal) o `chromium`
#: (el que trae Playwright).
ENV_CANAL = "BANK_BROWSER_CHANNEL"

#: Variable de entorno para el locale del navegador (el portal es es-CO).
#: Motor de automatización: `playwright` o `patchright`, un
#: Playwright parcheado sin las fugas de CDP (`Runtime.enable`,
#: `Console.enable`) con las que una página nota que un programa controla el
#: navegador. El 2026-12-11 Bancolombia rechazó con «Debes esperar» todos los
#: logins de Playwright, aun con ritmo humano, ventana real y perfil limpio;
#: con patchright entró a la primera. Sin valor se usa patchright si está
#: instalado (extra `bank`), así ningún nodo depende de editar su `.env`.
ENV_MOTOR = "BANK_MOTOR"
MOTOR_PLAYWRIGHT = "playwright"
MOTOR_PATCHRIGHT = "patchright"

ENV_LOCALE = "BANK_BROWSER_LOCALE"

#: Variable de entorno para la zona horaria del navegador (América/Bogotá).
ENV_TIMEZONE = "BANK_BROWSER_TIMEZONE"

#: Puerto local (127.0.0.1) de depuración con el que, si la pestaña muere pero
#: Chrome sigue vivo, el nodo se **reconecta** a la ventana ya abierta y sigue
#: sin volver a iniciar sesión. Comprobado en vivo (2026-12-12): patchright
#: acepta el puerto en el arranque y, al reconectarse, conserva el disfraz
#: (`navigator.webdriver` sigue `false`).
ENV_CDP_PORT = "BANK_CDP_PORT"
_PUERTO_CDP_POR_DEFECTO = 9333

#: Interruptor de la recuperación por reconexión (activa por defecto). Con
#: `BANK_RECONEXION=0` el nodo vuelve al comportamiento anterior (re-login).
ENV_RECONEXION = "BANK_RECONEXION"

#: Guion que se inyecta antes de cada página para quitar las huellas más
#: obvias de automatización (`navigator.webdriver`).
_SCRIPT_SIN_AUTOMATIZACION = (
    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    "window.chrome={runtime:{}};"
)

#: Texto del modal de inactividad del portal: a los 2 minutos sin actividad
#: cancela el proceso ("¿Sigues ahí?"). Se detecta por TEXTO porque su
#: contenedor se reporta invisible aunque el texto se renderice.
MARCAS_INACTIVIDAD = ("sigues ahí", "sigues ahi", "cancelaremos tu proceso")

#: Ritmo con que se llena el login. Por defecto es **inmediato**: sin pausas, sin
#: mover el mouse y tecleando de corrido. `BANK_LOGIN_RITMO=humano` vuelve al
#: ritmo lento (pausas, mouse y tecla por tecla), por si el banco empezara a
#: responder «Debes esperar» otra vez.
#:
#: El ritmo lento se puso el 2026-12-11 creyendo que ese rechazo era por llenar
#: el formulario muy rápido, pero siguió pasando aun con ritmo humano: la causa
#: era el motor Playwright y lo resolvió patchright (ver `ENV_MOTOR`).
ENV_LOGIN_RITMO = "BANK_LOGIN_RITMO"
RITMO_INMEDIATO = "inmediato"
RITMO_HUMANO = "humano"

#: Tiempos del ritmo humano: pausas en segundos, intervalos de tecla en ms.
PAUSA_LECTURA_LOGIN_S = (1.8, 3.2)
PAUSA_ENTRE_CAMPOS_S = (0.5, 1.1)
PAUSA_ANTES_DE_ENVIAR_S = (0.7, 1.4)
TECLA_USUARIO_MS = (70, 170)
TECLA_CLAVE_MS = (110, 240)
#: Tiempo que la tecla queda presionada (ms).
TECLA_PRESIONADA_MS = (35, 90)

#: Esperas del render del login (Angular) y su reintento. Configurables porque un
#: nodo con poca RAM pinta lento: 20 s para el campo y 8 s para el botón se
#: quedaban cortos y tumbaban el ingreso en frío ("campo de usuario no visible").
#: Ver `_login_campo_timeout_ms` y afines.
ENV_LOGIN_CAMPO_TIMEOUT_S = "BANK_LOGIN_CAMPO_TIMEOUT_SECONDS"
ENV_LOGIN_BOTON_TIMEOUT_S = "BANK_LOGIN_BOTON_TIMEOUT_SECONDS"
ENV_LOGIN_RECARGA_REINTENTO = "BANK_LOGIN_RECARGA_REINTENTO"
_DEFAULT_LOGIN_CAMPO_TIMEOUT_S = 45.0
_DEFAULT_LOGIN_BOTON_TIMEOUT_S = 20.0

#: Lo que la página del banco ve del navegador al terminar de escribir (sin
#: datos personales): permite comparar una corrida contra un ingreso manual.
_SCRIPT_HUELLA_LOGIN = """() => ({
    visible: document.visibilityState,
    foco: document.hasFocus(),
    webdriver: navigator.webdriver,
    chrome_loadtimes: typeof (window.chrome && window.chrome.loadTimes),
    ms_en_pagina: Math.round(performance.now()),
    pantalla: screen.width + 'x' + screen.height,
    ventana: outerWidth + 'x' + outerHeight,
    pagina: innerWidth + 'x' + innerHeight,
    ventana_x: screenX,
})"""

#: La ventana del navegador vive SIEMPRE fuera del escritorio: el scraper
#: trabaja por debajo y no tapa la caja. -32000 es donde Windows deja las
#: ventanas minimizadas: fuera de cualquier monitor.
VENTANA_FUERA_X = -32000
#: Tamaño mínimo. El ancho de la VENTANA decide el breakpoint del portal: a
#: 1280 renderiza además la variante mobile y la tabla de movimientos sale
#: duplicada => "ambiguo". A 1366x728 (maximizada en las PC de caja) la lectura
#: salió bien en los dos nodos el 2026-12-11.
ANCHO_MINIMO_VENTANA = 1366
ALTO_MINIMO_VENTANA = 728
#: `BANK_VENTANA_LOGIN=visible` hace el login con la ventana maximizada en
#: pantalla y la esconde al confirmar el ingreso. Sólo para diagnosticar un
#: rechazo del banco: por defecto la ventana no se ve nunca. (El rechazo del
#: 2026-12-11 no era la ventana sino Playwright: lo resolvió patchright.)
ENV_VENTANA_LOGIN = "BANK_VENTANA_LOGIN"


def _area_de_trabajo() -> tuple[int, int]:
    """Ancho y alto del área de trabajo de la pantalla principal (sin barra de tareas)."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            area = wintypes.RECT()
            spi_getworkarea = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(
                spi_getworkarea, 0, ctypes.byref(area), 0
            ):
                return area.right - area.left, area.bottom - area.top
        except Exception:
            pass
    return 1920, 1080


def tamano_ventana() -> tuple[int, int]:
    """El tamaño de una ventana maximizada en esta PC, con el mínimo del portal."""
    ancho, alto = _area_de_trabajo()
    return max(ancho, ANCHO_MINIMO_VENTANA), max(alto, ALTO_MINIMO_VENTANA)


def ventana_oculta() -> dict[str, int]:
    """Límites de la ventana fuera del escritorio (CDP `Browser.setWindowBounds`)."""
    ancho, alto = tamano_ventana()
    return {"left": VENTANA_FUERA_X, "top": VENTANA_FUERA_X, "width": ancho, "height": alto}


def _login_en_pantalla() -> bool:
    return os.environ.get(ENV_VENTANA_LOGIN, "").strip().lower() == "visible"


def _ritmo_login() -> str:
    """Ritmo del login: inmediato, salvo que el nodo pida `humano` por entorno."""
    pedido = os.environ.get(ENV_LOGIN_RITMO, "").strip().lower()
    return RITMO_HUMANO if pedido == RITMO_HUMANO else RITMO_INMEDIATO


def _pausa_humana(rango_s: tuple[float, float]) -> None:
    """Pausa aleatoria dentro de `rango_s` (segundos); sólo con ritmo humano."""
    if _ritmo_login() == RITMO_HUMANO:
        time.sleep(random.uniform(*rango_s))

#: Marcas de texto con las que el portal se queja (todo en minúsculas).
MARCAS_CREDENCIAL_INVALIDA = (
    "credenciales incorrectas",
    "credencial inválida",
    "contraseña incorrecta",
    "clave incorrecta",
    "datos incorrectos",
    "usuario o contraseña",
)
MARCAS_BANCO_PIDE_ESPERAR = (
    "debes esperar para volver a intentarlo",
    "debes esperar para volver a intentarlo.",
)
MARCAS_SESION_EXPIRADA = (
    "sesión expiró",
    "sesion expiro",
    "inicie sesión nuevamente",
    "vuelva a iniciar sesión",
)
#: Texto con el que el banco avisa que la cuenta se abrió en otro
#: dispositivo. Verificado con el operador el 23 oct 2026 ("Tienes otra sesión
#: abierta"). Es el caso de las dos cuentas del negocio: dos usuarios distintos
#: sí pueden estar abiertos, la *misma* cuenta no.
MARCAS_SESION_ABIERTA = (
    "tienes otra sesión abierta",
    "tienes otra sesion abierta",
    "otra sesion abierta",
    "otra sesión abierta",
    "sesión abierta en otro dispositivo",
    "sesion abierta en otro dispositivo",
    "tienes una sesión activa",
    "tienes una sesion activa",
    "sesión activa",
    "sesion activa",
    "otra sesión activa",
    "otra sesion activa",
    "ya tienes una sesión",
    "ya tienes una sesion",
)

MARCAS_ANTIBOT = (
    "no eres un robot",
    "verificación de seguridad",
    "verificacion de seguridad",
    "desafío de seguridad",
    "captcha",
)


# --- Errores ---


class BankScrapeError(Exception):
    """Fallo del portal con un código estable y **sin movimientos parciales**.

    Attributes:
        codigo: código estable del fallo (`credencial_ausente`,
            `credencial_invalida`, `sesion_expirada`, `antibot`,
            `portal_no_disponible`, `cuenta_no_encontrada`).
        mensaje: explicación en español, sin secretos.
        reintento_seguro: `False` cuando repetir el scrape obligaría a enviar
            otra vez las credenciales (el banco ya vio un login en este job y
            no hay sesión autenticada que reutilizar). El worker no reintenta
            esos fallos: cada login extra acerca el enfriamiento del banco.
    """

    def __init__(self, codigo: str, mensaje: str, *, reintento_seguro: bool = True) -> None:
        super().__init__(f"{codigo}: {mensaje}")
        self.codigo = codigo
        self.mensaje = mensaje
        self.reintento_seguro = reintento_seguro


class SessionSlotError(Exception):
    """No se pudo tomar el turno de sesión del nodo.

    O bien hay otra corrida en curso (lock), o bien la anterior fue hace
    menos del intervalo mínimo, o bien el perfil del navegador está dentro
    del repositorio.

    Attributes:
        motivo: `ejecucion_concurrente`, `intervalo_minimo` o
            `perfil_dentro_del_repo`.
        mensaje: explicación en español.
    """

    def __init__(self, motivo: str, mensaje: str) -> None:
        super().__init__(f"{motivo}: {mensaje}")
        self.motivo = motivo
        self.mensaje = mensaje


# --- La sesión del portal (doble de pruebas o Playwright real) ---


class PortalSession(Protocol):
    """Lo que el scraper le pide a la sesión del portal.

    Es el contrato que implementa `tests/bank_fakes.PortalFalso` (offline) y
    `PlaywrightPortalSession` (producción). Si el portal cambia, se ajusta una
    de las dos implementaciones, no este protocolo.
    """

    def ir_a_autenticacion(self) -> None: ...

    def escribir_credenciales(self, usuario: str, clave: str) -> None: ...

    def enviar_formulario(self) -> None: ...

    def hay_codigo_otp(self) -> bool: ...

    def escribir_codigo_otp(self, codigo: str) -> None: ...

    def ir_a_home(self) -> None: ...

    def ir_a_movimientos(self) -> None: ...

    def url_actual(self) -> str: ...

    def texto_visible(self) -> str: ...

    def tarjetas_de_cuenta(self) -> list[str]: ...

    def abrir_cuenta(self, etiqueta: str) -> None: ...

    def filas_de_movimientos(self) -> list[list[str]]: ...

    def hay_pagina_siguiente(self) -> bool: ...

    def ir_a_pagina_siguiente(self) -> None: ...

    def responder_inactividad(self) -> bool: ...

    def resolver_conflicto_sesion(self) -> bool: ...

    def cerrar(self) -> None: ...


# --- Resultado del scrape ---


@dataclass(frozen=True)
class ScrapedMovement:
    """Un movimiento leído del portal, con la página de la que salió.

    Attributes:
        id_externo: identificador estable del movimiento (lo usa la ingesta
            como clave de idempotencia).
        fecha: día del movimiento.
        descripcion: texto de la operación.
        referencia: referencia ya saneada (sin el sufijo `" null"`).
        referencia_utilizable: `False` si la referencia está vacía o es sólo
            ceros (con esas referencias no se puede conciliar).
        pagador_nombre: pagador, sólo si la descripción empieza con
            `PAGO QR`.
        valor: importe exacto (`Decimal`).
        direccion: `INGRESO` o `EGRESO` (por el signo del valor).
        es_candidato_pago: `True` sólo si el movimiento es un ingreso.
        pagina: página de la tabla de la que salió (1 = primera).
        cuenta_origen: etiqueta de la cuenta leída.
    """

    id_externo: str
    fecha: datetime.date
    descripcion: str
    referencia: str
    referencia_utilizable: bool
    pagador_nombre: str
    valor: Decimal
    direccion: MovementDirection
    es_candidato_pago: bool
    pagina: int
    cuenta_origen: str


@dataclass(frozen=True)
class ScrapeResult:
    """Lo que una corrida de scrape devuelve.

    Attributes:
        tenant: tenant del nodo.
        cuenta: etiqueta de la cuenta leída.
        ventana: `(inicio, fin)` de la ventana consultada.
        paginas: cuántas páginas de la tabla se recorrieron.
        movimientos: movimientos **dentro de la ventana** (vacío si no hay).
        leido_en: instante de la corrida.
    """

    tenant: str
    cuenta: str
    ventana: tuple[datetime.datetime, datetime.datetime]
    paginas: int
    movimientos: tuple[ScrapedMovement, ...]
    leido_en: datetime.datetime

    @property
    def candidatos(self) -> tuple[ScrapedMovement, ...]:
        """Sólo los ingresos: los que pueden conciliarse contra una factura."""
        return tuple(mov for mov in self.movimientos if mov.es_candidato_pago)


def identificador_externo(
    fecha: datetime.date,
    referencia: str,
    valor: Decimal,
    descripcion: str,
) -> str:
    """Identificador estable de un movimiento del portal.

    El portal **no muestra un identificador** de la fila, así que se deriva de
    su contenido (fecha, referencia, importe y descripción). Es determinista:
    la misma fila produce siempre el mismo identificador, y por eso la ingesta
    es idempotente. La referencia sola **no** sirve: dos pagos distintos del
    mismo día pueden compartirla.

    Args:
        fecha: día del movimiento.
        referencia: referencia saneada.
        valor: importe exacto.
        descripcion: descripción de la operación.

    Returns:
        Identificador hexadecimal de 64 caracteres.
    """
    crudo = f"{fecha.isoformat()}|{referencia}|{valor}|{descripcion}"
    return hashlib.sha256(crudo.encode("utf-8")).hexdigest()


# --- El turno de sesión (lock + intervalo mínimo) ---


@dataclass(frozen=True)
class SessionSlot:
    """Turno de sesión tomado por este proceso.

    Attributes:
        config: configuración del nodo.
        perfil: directorio del perfil del navegador.
        iniciado_en: instante de la corrida (una sola lectura del reloj).
    """

    config: NodeConfig
    perfil: Path
    iniciado_en: datetime.datetime


class _Candado:
    """Candado de exclusión mutua sobre un archivo.

    En POSIX usa `flock` (se libera solo si el proceso muere); en Windows usa
    la creación exclusiva del archivo (se borra al liberar).
    """

    #: Windows puede tener el archivo tomado un instante (antivirus, indexador).
    BORRADO_INTENTOS = 5
    BORRADO_ESPERA_S = 0.05

    def __init__(self, ruta: Path) -> None:
        self._ruta = ruta
        self._fd: int | None = None

    def adquirir(self) -> None:
        """Toma el candado o lanza `SessionSlotError` (`ejecucion_concurrente`).

        En Windows el candado es un archivo que existe mientras hay una corrida.
        Si el proceso muere sin liberarlo (un reinicio de la API a mitad de un
        scrape), el archivo queda huérfano y **bloquea todas las corridas
        siguientes**: pasó el 2026-10-27 y dejó el nodo inutilizable hasta que
        alguien lo borró a mano.

        Por eso, antes de rendirse, se intenta descartar el archivo: si el dueño
        está vivo lo tiene **abierto**, y Windows no permite borrarlo
        (`PermissionError`). Si el borrado funciona, no había nadie: era basura
        de un proceso muerto.
        """
        if fcntl is not None:
            self._fd = os.open(self._ruta, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(self._fd)
                self._fd = None
                raise SessionSlotError(
                    MOTIVO_CONCURRENTE,
                    "ya hay una corrida en curso en este nodo",
                ) from exc
            return
        for intento in (1, 2):
            try:
                self._fd = os.open(self._ruta, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                return
            except FileExistsError as exc:
                if intento == 2 or not self._descartar_huerfano():
                    raise SessionSlotError(
                        MOTIVO_CONCURRENTE,
                        "ya hay una corrida en curso en este nodo",
                    ) from exc

    def _descartar_huerfano(self) -> bool:
        """Borra un candado sin dueño vivo. `False` si alguien lo tiene abierto."""
        try:
            self._ruta.unlink()
        except FileNotFoundError:
            return True
        except OSError:
            # `PermissionError` en Windows: el dueño lo tiene abierto, está vivo.
            return False
        logging.getLogger(__name__).warning(
            "candado huérfano eliminado (el proceso anterior murió sin liberarlo): %s",
            self._ruta,
        )
        return True

    def liberar(self) -> None:
        """Devuelve el candado (idempotente).

        El handle se cierra ANTES de borrar: Windows no permite eliminar un
        archivo con un descriptor vivo (`PermissionError [WinError 32]`). En
        POSIX se libera el `flock` y se cierra el descriptor, que ya alcanza.

        Si el borrado no prospera tras los reintentos se deja el archivo y se
        avisa: este método corre en un `finally`, y levantar acá enmascararía el
        error que se esté propagando desde el bloque protegido.
        """
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        if fcntl is None:
            self._borrar_archivo()

    def _borrar_archivo(self) -> None:
        """Borra el archivo del candado reintentando ante un handle ajeno."""
        for intento in range(1, self.BORRADO_INTENTOS + 1):
            try:
                self._ruta.unlink(missing_ok=True)
                return
            except PermissionError:
                if intento == self.BORRADO_INTENTOS:
                    logging.getLogger(__name__).warning(
                        "no se pudo borrar el candado %s tras %s intentos: "
                        "va a bloquear la próxima corrida",
                        self._ruta,
                        self.BORRADO_INTENTOS,
                    )
                    return
                time.sleep(self.BORRADO_ESPERA_S)


def _preparar_perfil(config: NodeConfig) -> Path:
    """Crea el perfil del navegador (fuera del repo, modo 700) y lo devuelve."""
    perfil = config.profile_dir.expanduser()
    repo = REPO_ROOT.resolve()
    resuelta = perfil.resolve()
    if resuelta == repo or repo in resuelta.parents:
        raise SessionSlotError(
            MOTIVO_PERFIL_DENTRO_DEL_REPO,
            "el perfil del navegador no puede vivir dentro del repositorio",
        )
    perfil.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        perfil.chmod(PROFILE_MODE)
    return perfil


def _slug(tenant: str) -> str:
    """Nombre de archivo seguro para el tenant."""
    limpio = "".join(c if (c.isalnum() or c in "-_") else "-" for c in tenant).strip("-")
    return limpio or "default"


def _ruta_stamp(perfil: Path, tenant: str) -> Path:
    """Marca de la corrida anterior de este tenant, dentro del perfil."""
    return perfil / f"{PREFIJO_STAMP}.{_slug(tenant)}.ultima"


def _leer_stamp(ruta: Path) -> datetime.datetime | None:
    """Instante de la corrida anterior (`None` si no hay o está corrupto)."""
    try:
        return datetime.datetime.fromisoformat(ruta.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _escribir_stamp(ruta: Path, instante: datetime.datetime) -> None:
    """Guarda el instante de la corrida (no es un secreto)."""
    ruta.write_text(instante.isoformat(), encoding="utf-8")
    if sys.platform != "win32":
        ruta.chmod(0o600)


@contextlib.contextmanager
def acquire_session_slot(
    config: NodeConfig,
    *,
    reloj: Callable[[], datetime.datetime] | None = None,
) -> Iterator[SessionSlot]:
    """Toma el turno de sesión del nodo: lock + intervalo mínimo.

    El lock y la marca de la corrida anterior viven **dentro de
    `config.profile_dir`** (fuera del repositorio, modo 700). El lock es
    **por perfil** (una sola sesión de navegador a la vez) y la marca es **por
    tenant** (el intervalo mínimo acota las corridas de un nodo). El reloj se
    lee **una sola vez** por corrida: el intervalo se mide contra la corrida
    anterior, no contra el momento de la comprobación.

    Args:
        config: configuración del nodo.
        reloj: reloj inyectable (las pruebas lo fijan).

    Yields:
        El turno tomado (`SessionSlot`).

    Raises:
        SessionSlotError: si hay otra corrida en curso, si la anterior fue
            hace menos del intervalo mínimo, o si el perfil está dentro del
            repositorio.
    """
    ahora_fn = reloj or (lambda: datetime.datetime.now())
    perfil = _preparar_perfil(config)
    candado = _Candado(perfil / NOMBRE_LOCK)
    candado.adquirir()
    try:
        ahora = ahora_fn()
        stamp = _ruta_stamp(perfil, config.tenant)
        previa = _leer_stamp(stamp)
        if previa is not None:
            transcurrido = (ahora - previa).total_seconds()
            if transcurrido < config.min_interval_seconds:
                raise SessionSlotError(
                    MOTIVO_INTERVALO,
                    (
                        f"la corrida anterior fue hace {int(transcurrido)} s y el "
                        f"intervalo mínimo es de {config.min_interval_seconds} s"
                    ),
                )
        _escribir_stamp(stamp, ahora)
        yield SessionSlot(config=config, perfil=perfil, iniciado_en=ahora)
    finally:
        candado.liberar()


# --- El scraper ---


def _pedir_codigo_en_consola(prompt: str) -> str:
    """Pide el código de un solo uso **en la consola del nodo**.

    El código se escribe en la terminal local del operador: no se guarda en
    disco, no va en el log y no viaja en el resultado. (No se usa `getpass`
    porque el portal lo pide en la pantalla del banco, no como una contraseña
    de la bóveda; aun así, la terminal del nodo es un lugar Trusted.)
    """
    return input(prompt)


class BankScraper:
    """Lee los movimientos de la cuenta del tenant en el portal.

    Args:
        session_factory: fábrica de la sesión del portal. Recibe la
            `NodeConfig` y devuelve una `PortalSession`. Por defecto usa
            Playwright con el perfil persistente del nodo.
        vault: fuente de la credencial (`get_entry`). Por defecto usa el
            `CredentialVault` del backend configurado.
        contrato: contrato del portal (selectores y rutas).
        pedir_codigo: cómo se pide el código OTP. Por defecto `input()` en la
            consola del nodo.
        reloj: reloj inyectable (las pruebas lo fijan).
        logger: logger del nodo.
    """

    def __init__(
        self,
        *,
        session_factory: Callable[[NodeConfig], PortalSession] | None = None,
        vault: Any | None = None,
        contrato: PortalContract = CONTRATO_PORTAAL,
        pedir_codigo: Callable[[str], str] | None = None,
        reloj: Callable[[], datetime.datetime] | None = None,
        logger: logging.Logger | None = None,
        warm_session: bool | None = None,
        reloj_pausa: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._session_factory = session_factory or default_session_factory
        self._vault = vault
        self._contrato = contrato
        self._pedir_codigo = pedir_codigo or _pedir_codigo_en_consola
        self._reloj = reloj or (lambda: datetime.datetime.now())
        self._log = logger or obtener_logger_scraper(__name__)
        #: La pausa se mide en tiempo real (es tiempo frente al banco), no con
        #: el reloj de la ventana de consulta que fijan algunas pruebas.
        self._reloj_pausa = reloj_pausa or (lambda: datetime.datetime.now())
        self._warm_enabled = (
            warm_session
            if warm_session is not None
            else (session_factory is None and warm_session_enabled())
        )
        #: Recuperar por reconexión (pestaña nueva en el navegador aún vivo)
        #: antes de re-autenticar. Sólo aplica con la sesión real; las pruebas
        #: con fakes simplemente no exponen `recuperar_pagina`.
        self._reconexion = _reconexion_habilitada()
        self.ultima_traza: dict[str, Any] | None = None
        #: El worker crea un scraper por job: tras una corrida que envió las
        #: credenciales y FALLÓ, esta instancia no vuelve a enviarlas (el
        #: reintento del worker sólo puede reutilizar la sesión autenticada).
        #: Un segundo login automático es justo lo que dispara el enfriamiento
        #: de Bancolombia. Una corrida exitosa lo libera.
        self._credenciales_enviadas = False

    # --- API pública ---

    def scrape(
        self,
        config: NodeConfig,
        on_progress: Callable[[str, int], None] | None = None,
    ) -> ScrapeResult:
        """Raspa la cuenta del tenant dentro de la ventana configurada.

        Args:
            config: configuración del nodo.
            on_progress: callback opcional `(paso, porcentaje)` para que el
                operador vea por dónde va. Es **observabilidad**: si el callback
                falla, el scrape no se cae (se ignora).

        Returns:
            El resultado de la corrida (movimientos dentro de la ventana).

        Raises:
            SessionSlotError: si el turno de sesión no se puede tomar.
            BankScrapeError: si el portal falla; el error lleva un código
                estable y **no** deja movimientos parciales.
        """
        self.ultima_traza = None
        with acquire_session_slot(config, reloj=self._reloj) as slot:
            if self._warm_enabled:
                runner = obtener_warm_runner(config, logger=self._log)
                return runner.ejecutar(
                    lambda warm_slot: self._raspar(
                        config, slot, on_progress, warm_slot=warm_slot
                    )
                )
            return self._raspar(config, slot, on_progress)

    # --- implementación ---

    def _leer_en_sesion(
        self,
        session: PortalSession,
        config: NodeConfig,
        avisar: Callable[[str, int], None],
        traza: CorridaDiagnostico,
    ) -> tuple[str, tuple[ScrapedMovement, ...], int]:
        """Navega del home a la cuenta y lee movimientos sin re-autenticar."""
        traza.iniciar_paso("ir_a_home")
        self._ir_a_home(session)
        avisar("buscando_cuenta", 55)
        # Orden real del portal (verificado en vivo): desde el home se abre
        # la cuenta por su etiqueta y DESPUÉS se pulsa la pestaña
        # "Movimientos". Navegar por URL a una ruta profunda reinicia la SPA
        # y rompe la sesión.
        traza.iniciar_paso("abrir_cuenta")
        cuenta = self._abrir_cuenta(session, config)
        avisar("cuenta_abierta", 65)
        traza.iniciar_paso("abrir_movimientos")
        session.ir_a_movimientos()
        avisar("cargando_movimientos", 75)
        traza.iniciar_paso("leer_movimientos")
        movimientos, paginas = self._leer_movimientos(session, config, cuenta)
        avisar("movimientos_leidos", 85)
        return cuenta, movimientos, paginas

    def _recuperar_para_reintento(self, session: PortalSession | None) -> bool:
        """Intenta recuperar la sesión por reconexión, sin re-login (best-effort).

        Sólo tiene efecto con la sesión real (expone `recuperar_pagina` y
        `navegador_vivo`); con los fakes de prueba devuelve `False` y el flujo
        sigue como antes.
        """
        if session is None:
            return False
        recuperar = getattr(session, "recuperar_pagina", None)
        if not callable(recuperar):
            return False
        vivo = getattr(session, "navegador_vivo", None)
        if callable(vivo) and not vivo():
            return False
        try:
            return bool(recuperar()) and self._sigue_autenticada(session)
        except Exception:  # noqa: BLE001 - ante la duda, no se recupera
            return False

    def _sesion_tibia_lista(self, session: PortalSession) -> bool:
        """Verifica si la sesión tibia sigue autenticada y puede volver a `/home`."""
        esta_viva = getattr(session, "esta_viva", None)
        # La pestaña pudo morir mientras el navegador sigue vivo: se intenta
        # recuperar abriendo una pestaña nueva (mismo perfil, sigue logueado).
        pagina_muerta = callable(esta_viva) and not esta_viva()
        if pagina_muerta and not (self._reconexion and self._recuperar_para_reintento(session)):
            return False
        sigue_ok = getattr(session, "sesion_autenticada_aparente", None)
        if callable(sigue_ok) and not sigue_ok(self._spec("path_auth")):
            return False
        volver = getattr(session, "volver_a_home_spa", None)
        if callable(volver):
            return bool(volver(self._spec("path_home")))
        return not session.url_actual().rstrip("/").endswith(self._spec("path_auth").rstrip("/"))

    def _raspar(
        self,
        config: NodeConfig,
        slot: SessionSlot,
        on_progress: Callable[[str, int], None] | None = None,
        *,
        warm_slot: WarmSessionSlot | None = None,
    ) -> ScrapeResult:
        traza = CorridaDiagnostico(tenant=config.tenant)
        self._log.info(
            "Iniciando scrape [%s] ventana=%s..%s warm=%s",
            config.tenant,
            config.window_start.isoformat(),
            config.window_end.isoformat(),
            warm_slot is not None,
        )

        def avisar(paso: str, pct: int) -> None:
            """Registra etapa en la traza y notifica al callback de progreso."""
            paso_traza = traza.marcar(paso)
            self._log.info(
                "Scraper [%s] paso=%s (%d%%) [%d ms]",
                config.tenant,
                paso,
                pct,
                paso_traza.duracion_ms,
            )
            if on_progress is None:
                return
            with contextlib.suppress(Exception):
                on_progress(paso, pct)

        session: PortalSession | None = None
        conservar_sesion = False
        pausa = PausaDeAcceso(slot.perfil, config.tenant, reloj=self._reloj_pausa)
        #: Lo que el banco vio en ESTA corrida (va a la traza, sin secretos).
        acceso = {"login_enviado": False, "login_confirmado": False, "sesion_conservada": False}

        def marcar_login_enviado() -> None:
            # Se marca ANTES del clic: si el clic expira, el banco pudo haber
            # recibido el formulario igual. Ante la duda, cuenta como enviado.
            acceso["login_enviado"] = True
            self._credenciales_enviadas = True
            pausa.registrar("login_enviado")

        def marcar_login_confirmado() -> None:
            acceso["login_confirmado"] = True
            pausa.login_confirmado()

        try:
            traza.iniciar_paso("credencial")
            entrada = self._credencial(config)
            traza._secretos = (entrada.username, entrada.password)
            avisar("credencial_lista", 10)

            leido_en_tibia = False
            if warm_slot is not None and warm_slot.session is not None and warm_slot.autenticada:
                sesion_previa = warm_slot.session
                try:
                    traza.iniciar_paso("sesion_tibia")
                    if self._sesion_tibia_lista(sesion_previa):
                        session = sesion_previa
                        avisar("sesion_tibia_reutilizada", 45)
                        pausa.registrar("sesion_reutilizada")
                        cuenta, movimientos, paginas = self._leer_en_sesion(
                            session, config, avisar, traza
                        )
                        leido_en_tibia = True
                        conservar_sesion = True
                    else:
                        self._log.info(
                            "Sesión tibia [%s] expiró o no volvió a /home; re-autenticando",
                            config.tenant,
                        )
                except BankScrapeError as exc:
                    if exc.codigo not in (
                        CODIGO_SESION_EXPIRADA,
                        CODIGO_SESION_CERRADA,
                        CODIGO_PORTAL_NO_DISPONIBLE,
                    ):
                        session = sesion_previa
                        raise
                    self._log.info(
                        "Sesión tibia [%s] cayó durante lectura (%s); re-autenticando limpio",
                        config.tenant,
                        exc.codigo,
                    )
                if not leido_en_tibia:
                    warm_slot.descartar(self._log)
                    session = None

            if not leido_en_tibia:
                self._exigir_login_permitido(config, pausa, traza)
                traza.iniciar_paso("abrir_navegador")
                session = self._session_factory(config)
                avisar("navegador_abierto", 20)
                self._autenticar(
                    session,
                    entrada,
                    on_progress=avisar,
                    traza=traza,
                    al_enviar_login=marcar_login_enviado,
                    al_confirmar_ingreso=marcar_login_confirmado,
                )
                avisar("sesion_iniciada", 45)
                cuenta, movimientos, paginas = self._leer_en_sesion(
                    session, config, avisar, traza
                )
                if warm_slot is not None:
                    warm_slot.session = session
                    warm_slot.autenticada = True
                    warm_slot.cuenta_abierta = cuenta
                    conservar_sesion = True
        except BankScrapeError as exc:
            self._contabilizar_fallo(exc.codigo, acceso, pausa)
            previa = warm_slot.session if warm_slot is not None else None
            # El login sí entró y falló la navegación (tarjetas, pestaña de
            # movimientos): el reintento lee con ESTA sesión, sin volver a
            # enviar usuario y clave.
            acceso["sesion_conservada"] = warm_slot is not None and (
                self._conservar_sesion_autenticada(exc, session, previa, acceso)
            )
            if acceso["login_enviado"] and not acceso["sesion_conservada"]:
                exc.reintento_seguro = False
            # La traza (con la foto del DOM) se arma ANTES de cerrar la sesión.
            self._reportar_fallo_portal(exc, session, traza, config, acceso)
            if warm_slot is not None:
                warm_slot.descartar(self._log)
                if acceso["sesion_conservada"]:
                    warm_slot.session = session
                    warm_slot.autenticada = True
                    warm_slot.cuenta_abierta = None
                    conservar_sesion = True
                else:
                    conservar_sesion = session is previa
            raise
        except Exception as exc:
            self._contabilizar_fallo(CODIGO_PORTAL_NO_DISPONIBLE, acceso, pausa)
            page = getattr(session, "_pagina", None)
            traza.registrar_fallo(codigo=CODIGO_PORTAL_NO_DISPONIBLE, exc=exc, page=page)
            reporte = traza.finalizar(estado="fallido")
            reporte["acceso"] = dict(acceso)
            self.ultima_traza = reporte
            self._log.warning(
                "Scrape [%s] EXCEPCION en paso=%s tipo=%s total=%d ms detalle=%s",
                config.tenant,
                reporte.get("paso_final"),
                reporte.get("error_tipo"),
                reporte.get("duracion_total_ms", 0),
                reporte.get("error_detalle"),
            )
            if warm_slot is not None:
                previa = warm_slot.session
                # La pestaña se cayó (p. ej. TargetClosedError), pero si el
                # navegador sigue vivo se recupera por reconexión y el reintento
                # lee sin volver a iniciar sesión. Sólo si no se puede, se descarta.
                if self._reconexion and self._recuperar_para_reintento(session):
                    warm_slot.session = session
                    warm_slot.autenticada = True
                    warm_slot.cuenta_abierta = None
                    conservar_sesion = True
                    self._log.info(
                        "Sesión recuperada por reconexión tras caída del target [%s]",
                        config.tenant,
                    )
                else:
                    warm_slot.descartar(self._log)
                    conservar_sesion = session is previa
            raise
        finally:
            if session is not None and not conservar_sesion:
                with contextlib.suppress(Exception):
                    session.cerrar()

        reporte = traza.finalizar(
            estado="ok",
            movimientos_leidos=len(movimientos),
            paginas_leidas=paginas,
        )
        reporte["acceso"] = dict(acceso)
        self.ultima_traza = reporte
        # Corrida completa: el próximo scrape de esta instancia (otra consulta,
        # no un reintento) puede autenticarse si su sesión tibia expiró.
        self._credenciales_enviadas = False
        self._log.info(
            "Scrape del nodo '%s' terminado en %d ms: cuenta '%s', %d páginas, %d movimientos.",
            config.tenant,
            reporte["duracion_total_ms"],
            cuenta,
            paginas,
            len(movimientos),
        )
        return ScrapeResult(
            tenant=config.tenant,
            cuenta=cuenta,
            ventana=(config.window_start, config.window_end),
            paginas=paginas,
            movimientos=movimientos,
            leido_en=slot.iniciado_en,
        )

    def _exigir_login_permitido(
        self, config: NodeConfig, pausa: PausaDeAcceso, traza: CorridaDiagnostico
    ) -> None:
        """Única puerta antes de un login nuevo: pausa del nodo y un login por job."""
        traza.iniciar_paso("permiso_de_login")
        if self._credenciales_enviadas:
            # El job ya envió credenciales y la sesión no quedó utilizable: un
            # segundo login automático es lo que activa el enfriamiento.
            pausa.registrar("login_omitido", motivo="ya_enviado_en_este_job")
            raise BankScrapeError(
                CODIGO_PORTAL_NO_DISPONIBLE,
                "este job ya envió las credenciales una vez; no se repite el login automáticamente",
                reintento_seguro=False,
            )
        estado = pausa.estado()
        if estado.activa and estado.hasta is not None:
            pausa.registrar("login_bloqueado_por_pausa", motivo=estado.motivo)
            self._log.warning(
                "Acceso [%s] en pausa hasta %s (motivo=%s, nivel=%d): no se abre el portal",
                config.tenant,
                estado.hasta.isoformat(timespec="minutes"),
                estado.motivo,
                estado.nivel,
            )
            raise BankScrapeError(
                CODIGO_ACCESO_EN_PAUSA,
                (
                    f"accesos a Bancolombia en pausa hasta las {estado.hasta:%H:%M} "
                    f"(motivo: {estado.motivo}); no se envió ningún login"
                ),
                reintento_seguro=False,
            )

    def _contabilizar_fallo(
        self, codigo: str, acceso: dict[str, bool], pausa: PausaDeAcceso
    ) -> None:
        """Un login enviado sin confirmar suma a la pausa (best-effort)."""
        if not acceso["login_enviado"] or acceso["login_confirmado"]:
            return
        try:
            estado = pausa.login_fallido(codigo)
        except Exception:  # noqa: BLE001 - la contabilidad no debe tapar el fallo real
            return
        if estado.activa and estado.hasta is not None:
            self._log.warning(
                "Accesos a Bancolombia en pausa hasta %s (motivo=%s, nivel=%d)",
                estado.hasta.isoformat(timespec="minutes"),
                estado.motivo,
                estado.nivel,
            )

    def _conservar_sesion_autenticada(
        self,
        exc: BankScrapeError,
        session: PortalSession | None,
        previa: PortalSession | None,
        acceso: dict[str, bool],
    ) -> bool:
        """¿Vale la pena guardar la sesión recién autenticada para el reintento?"""
        if session is None or session is previa:
            return False
        if not acceso["login_confirmado"] or exc.codigo != CODIGO_PORTAL_NO_DISPONIBLE:
            return False
        return self._sigue_autenticada(session)

    def _sigue_autenticada(self, session: PortalSession) -> bool:
        """Comprueba, sin navegar, que la sesión sigue fuera de la autenticación."""
        try:
            esta_viva = getattr(session, "esta_viva", None)
            if callable(esta_viva) and not esta_viva():
                return False
            aparente = getattr(session, "sesion_autenticada_aparente", None)
            if callable(aparente):
                return bool(aparente(self._spec("path_auth")))
            ruta = session.url_actual().split("?", 1)[0].rstrip("/")
            return not ruta.endswith(self._spec("path_auth").rstrip("/"))
        except Exception:  # noqa: BLE001 - ante la duda, no se conserva
            return False

    def _reportar_fallo_portal(
        self,
        exc: BankScrapeError,
        session: PortalSession | None,
        traza: CorridaDiagnostico,
        config: NodeConfig,
        acceso: dict[str, bool],
    ) -> None:
        """Arma la traza del fallo (sin secretos) y la deja en `ultima_traza`."""
        page = getattr(session, "_pagina", None)
        traza.registrar_fallo(codigo=exc.codigo, exc=exc, page=page)
        click_info = getattr(session, "ultimo_click_info", None)
        tiempos_auth = getattr(session, "ultimo_tiempos_auth", None)
        extras: list[str] = []
        if isinstance(click_info, dict):
            traza.dom_snapshot["click_info"] = click_info
            extras.append("click: " + " ".join(f"{k}={v}" for k, v in click_info.items()))
        if isinstance(tiempos_auth, dict):
            extras.append("teclado: " + " ".join(f"{k}={v}" for k, v in tiempos_auth.items()))
        alertas = traza.dom_snapshot.get("alertas")
        if isinstance(alertas, list) and alertas:
            extras.append("alertas: " + " / ".join(str(a) for a in alertas[:2]))
        if extras:
            sufijo = " || ".join(extras)
            traza.error_detalle = (
                f"{traza.error_detalle} || {sufijo}"
                if traza.error_detalle
                else sufijo
            )[:700]
        reporte = traza.finalizar(estado="fallido")
        reporte["acceso"] = {**acceso, "reintento_seguro": exc.reintento_seguro}
        self.ultima_traza = reporte
        self._log.warning(
            "Scrape [%s] FALLO en paso=%s codigo=%s tipo=%s total=%d ms acceso=%s "
            "detalle=%s dom=%s",
            config.tenant,
            reporte.get("paso_final"),
            exc.codigo,
            reporte.get("error_tipo"),
            reporte.get("duracion_total_ms", 0),
            reporte["acceso"],
            reporte.get("error_detalle"),
            reporte.get("dom_snapshot"),
        )

    def _spec(self, nombre: str) -> Any:
        """Devuelve un selector del contrato (con respaldo al vigente)."""
        return _spec_del_contrato(self._contrato, nombre)

    def _credencial(self, config: NodeConfig) -> Entry:
        """Resuelve la credencial **de este tenant** (nunca la de otro)."""
        vault = self._vault
        if vault is None:
            try:
                vault = CredentialVault(custody_backend=config.vault_backend)
            except VaultError as exc:
                raise BankScrapeError(
                    CODIGO_CREDENCIAL_AUSENTE,
                    "no se pudo abrir la bóveda de credenciales",
                ) from exc
        try:
            return vault.get_entry(config.credential_entry)
        except VaultError as exc:
            # No existe la entrada, o la bóveda no se pudo leer: en los dos
            # casos la credencial de este tenant no está disponible.
            raise BankScrapeError(
                CODIGO_CREDENCIAL_AUSENTE,
                f"no hay credencial para el tenant '{config.tenant}'",
            ) from exc

    def _autenticar(
        self,
        session: PortalSession,
        entrada: Entry,
        on_progress: Callable[[str, int], None] | None = None,
        traza: CorridaDiagnostico | None = None,
        al_enviar_login: Callable[[], None] | None = None,
        al_confirmar_ingreso: Callable[[], None] | None = None,
    ) -> None:
        """Entra al portal y resuelve el código de un solo uso si lo pide.

        `al_enviar_login` se invoca justo antes de pulsar "Ingresar" (desde ahí
        el banco puede contar el intento) y `al_confirmar_ingreso` cuando el
        portal ya está autenticado, aunque todavía no haya pintado las cuentas.
        """
        def avisar(paso: str, pct: int) -> None:
            if on_progress is not None:
                with contextlib.suppress(Exception):
                    on_progress(paso, pct)

        def hito(paso: str, detalle: dict[str, Any] | None = None, *, estado: str = "ok") -> None:
            if traza is not None:
                registro = traza.marcar(paso, estado=estado, detalle=detalle)
                self._log.info(
                    "Auth paso=%s [%d ms] detalle=%s",
                    paso,
                    registro.duracion_ms,
                    registro.detalle or "-",
                )

        def _url_segura() -> str:
            if hasattr(session, "url_actual"):
                with contextlib.suppress(Exception):
                    return sanitizar_url_path(session.url_actual())
            return ""

        def ingreso_confirmado() -> None:
            # Con el ingreso confirmado la ventana queda (o vuelve) fuera del
            # escritorio, aunque Chrome la haya restaurado en pantalla.
            if hasattr(session, "ocultar_ventana"):
                session.ocultar_ventana()
            if al_confirmar_ingreso is not None:
                al_confirmar_ingreso()

        if _login_en_pantalla() and hasattr(session, "mostrar_ventana"):
            session.mostrar_ventana()
        if traza is not None:
            traza.iniciar_paso("ir_a_autenticacion")
        session.ir_a_autenticacion()
        hito("ir_a_autenticacion", {"url_path": _url_segura()})
        avisar("escribiendo_credenciales", 25)
        if traza is not None:
            traza.iniciar_paso("escribiendo_credenciales")
        session.escribir_credenciales(entrada.username, entrada.password)
        if hasattr(session, "esperar_boton_login_habilitado") and not session.esperar_boton_login_habilitado():
            snapshot = capturar_snapshot_dom(getattr(session, "_pagina", None))
            self._log.warning(
                "login_button deshabilitado tras primer tipeo; reintentando tipeo dom=%s",
                snapshot,
            )
            hito("boton_login_deshabilitado_reintento", snapshot, estado="retry")
            session.escribir_credenciales(entrada.username, entrada.password)
            if not session.esperar_boton_login_habilitado():
                snapshot_reintento = capturar_snapshot_dom(getattr(session, "_pagina", None))
                self._log.warning(
                    "login_button sigue deshabilitado tras segundo tipeo dom=%s",
                    snapshot_reintento,
                )
                hito("boton_login_sigue_deshabilitado", snapshot_reintento, estado="warn")
        avisar("validando_acceso", 35)
        tiempos_teclado = getattr(session, "ultimo_tiempos_auth", None)
        if isinstance(tiempos_teclado, dict):
            hito("tiempos_teclado", tiempos_teclado)
        if traza is not None:
            traza.iniciar_paso("enviar_login")
        if al_enviar_login is not None:
            al_enviar_login()
        if hasattr(session, "enviar_login"):
            session.enviar_login()
        else:
            session.enviar_formulario()
        hito(
            "enviar_login",
            {
                "url_path": _url_segura(),
                "estrategia": getattr(session, "ultima_estrategia", None),
            },
        )
        avisar("confirmando_acceso", 40)
        if traza is not None:
            traza.iniciar_paso("esperar_ingreso_o_otp")

        if not self._esperar_ingreso_o_otp(session):
            if self._texto_indica(session, MARCAS_CREDENCIAL_INVALIDA):
                raise BankScrapeError(
                    CODIGO_CREDENCIAL_INVALIDA,
                    "el portal rechazó las credenciales de este tenant",
                )
            ruta = _url_segura()
            if ruta.rstrip("/").endswith(self._spec("path_auth").rstrip("/")):
                detalle = "el portal volvió a /autenticacion; no confirmó el ingreso"
            elif ruta.rstrip("/").endswith(self._spec("path_home").rstrip("/")):
                # El banco SÍ aceptó el acceso (quedó en /home) y lo que falló
                # es la carga de productos. Se confirma el login para que el
                # reintento reutilice esta sesión en vez de enviar otro login.
                ingreso_confirmado()
                detalle = "el portal abrió /home, pero no mostró tarjetas de cuenta visibles"
            else:
                detalle = f"el portal no confirmó el ingreso (ruta final: {ruta or 'desconocida'})"
            raise BankScrapeError(
                CODIGO_PORTAL_NO_DISPONIBLE,
                detalle,
            )

        if session.hay_codigo_otp():
            # El código lo pide el nodo, en su consola. No se persiste ni se
            # registra: sólo viaja de la consola al formulario del navegador.
            codigo = self._pedir_codigo(self._spec("otp_prompt"))
            session.escribir_codigo_otp(codigo)
            if hasattr(session, "enviar_otp"):
                session.enviar_otp()
            else:
                session.enviar_formulario()
            if not self._esperar_ingreso(session):
                raise BankScrapeError(
                    CODIGO_CREDENCIAL_INVALIDA,
                    "el portal no aceptó el código de verificación",
                )
        ingreso_confirmado()

    def _esperar_ingreso_o_otp(
        self, session: PortalSession, timeout: float = 45.0
    ) -> bool:
        """Confirma el home bancario (o detecta que el banco pide código OTP).

        El portal procesa el login de forma asíncrona: la URL cambia un par de
        segundos después del clic. Un cambio momentáneo fuera de autenticación
        no basta para confirmar el acceso: el portal puede volver a
        `/autenticacion` y dejar la sesión sin cuentas.

        La pantalla de verificación en dos pasos es un estado **intermedio
        válido**: la URL sigue siendo la de autenticación, pero el portal ya
        aceptó el usuario y la clave y está pidiendo el código.
        """
        limite = time.monotonic() + timeout
        intento = 0
        vio_home = False
        home_sin_cuentas_desde: float | None = None
        ruta_auth = self._spec("path_auth").rstrip("/")
        ruta_home = self._spec("path_home").rstrip("/")
        while time.monotonic() < limite:
            actual = session.url_actual().split("?", 1)[0].rstrip("/")
            texto = ""
            if intento % 5 == 0:
                try:
                    texto = session.texto_visible().casefold()
                except Exception:
                    texto = ""
                if any(marca in texto for marca in MARCAS_BANCO_PIDE_ESPERAR):
                    raise BankScrapeError(
                        CODIGO_BANCO_PIDE_ESPERAR,
                        "Bancolombia pidió esperar antes de otro intento; se detuvo el acceso automático.",
                    )
            if actual.endswith(ruta_auth):
                if session.hay_codigo_otp():
                    return True
                # El home apareció durante el envío y luego el banco devolvió
                # la sesión al formulario: no sigas esperando tarjetas ni
                # permitas el falso positivo de "sesión iniciada".
                if vio_home:
                    return False
                if intento % 5 == 0:
                    if any(marca in texto for marca in MARCAS_SESION_ABIERTA):
                        if hasattr(session, "resolver_conflicto_sesion") and session.resolver_conflicto_sesion():
                            time.sleep(1.0)
                            intento += 1
                            continue
                        raise BankScrapeError(
                            CODIGO_SESION_CERRADA,
                            "el banco cerró esta sesión: la cuenta se abrió en otro dispositivo",
                        )
                    if any(marca in texto for marca in MARCAS_CREDENCIAL_INVALIDA):
                        return False
            elif actual.endswith(ruta_home):
                vio_home = True
                tarjetas = getattr(session, "tarjetas_de_cuenta", None)
                if callable(tarjetas):
                    try:
                        if tarjetas():
                            return True
                    except Exception:
                        pass
                if home_sin_cuentas_desde is None:
                    home_sin_cuentas_desde = time.monotonic()
                elif time.monotonic() - home_sin_cuentas_desde >= 25.0:
                    return False
            else:
                home_sin_cuentas_desde = None
            intento += 1
            time.sleep(SONDEO_S)
        return False

    def _esperar_ingreso(self, session: PortalSession, timeout: float = 45.0) -> bool:
        """Espera a que la sesión quede abierta (tras el código de un solo uso)."""
        return self._esperar_ingreso_o_otp(session, timeout)

    def _ir_a_home(self, session: PortalSession) -> None:
        """Va a la pantalla principal y detecta la sesión expirada."""
        session.ir_a_home()
        if self._texto_indica(session, MARCAS_SESION_EXPIRADA):
            raise BankScrapeError(
                CODIGO_SESION_EXPIRADA,
                "la sesión del portal expiró: hay que volver a entrar a mano",
            )
        if session.url_actual().rstrip("/").endswith(self._spec("path_auth")):
            raise BankScrapeError(
                CODIGO_SESION_EXPIRADA,
                "el portal devolvió el nodo a la pantalla de autenticación",
            )

    def _abrir_cuenta(self, session: PortalSession, config: NodeConfig) -> str:
        """Abre la cuenta **por etiqueta** y devuelve la etiqueta leída."""
        etiquetas = self._esperar_cuentas(session, config)
        if not etiquetas:
            raise BankScrapeError(
                CODIGO_PORTAL_NO_DISPONIBLE,
                "el portal abrió /home pero no cargó tarjetas de cuenta a tiempo",
            )
        elegida = self._buscar_etiqueta(etiquetas, config.account_label)
        if elegida is None:
            raise BankScrapeError(
                CODIGO_CUENTA_NO_ENCONTRADA,
                (
                    f"la etiqueta de cuenta '{config.account_label}' no está en la "
                    f"sesión del portal (vistas={len(etiquetas)})"
                ),
            )
        session.abrir_cuenta(elegida)
        return elegida

    def _esperar_cuentas(
        self, session: PortalSession, config: NodeConfig, timeout: float = 25.0
    ) -> list[str]:
        """Espera a que el home renderice las cuentas.

        El home es una SPA: los productos (y sus etiquetas) aparecen unos
        segundos después del login. Consultarlos de inmediato daba
        "cuenta no encontrada" aunque la cuenta estuviera ahí.
        """
        limite = time.monotonic() + timeout
        etiquetas: list[str] = []
        intento = 0
        while time.monotonic() < limite:
            try:
                ruta = session.url_actual().split("?", 1)[0].rstrip("/")
            except Exception:
                ruta = ""
            if ruta.endswith(self._spec("path_auth").rstrip("/")):
                raise BankScrapeError(
                    CODIGO_PORTAL_NO_DISPONIBLE,
                    "el portal volvió a /autenticacion mientras se cargaban las cuentas; no confirmó la sesión",
                )
            etiquetas = session.tarjetas_de_cuenta()
            if self._buscar_etiqueta(etiquetas, config.account_label) is not None:
                return etiquetas
            if etiquetas:
                # Hay cuentas pero no la del tenant: no se espera más.
                return etiquetas
            if intento > 0 and intento % 10 == 0:
                self._responder_inactividad(session)
            intento += 1
            time.sleep(SONDEO_S)
        return etiquetas

    @staticmethod
    def _buscar_etiqueta(tarjetas: Sequence[str], etiqueta: str) -> str | None:
        """La etiqueta del tenant dentro de las tarjetas (por texto, no por orden)."""
        objetivo = " ".join(etiqueta.split()).casefold()
        for tarjeta in tarjetas:
            if " ".join(str(tarjeta).split()).casefold() == objetivo:
                return tarjeta
        return None

    def _leer_movimientos(
        self,
        session: PortalSession,
        config: NodeConfig,
        cuenta: str,
    ) -> tuple[tuple[ScrapedMovement, ...], int]:
        """Recorre las páginas de la tabla y devuelve los movimientos de la ventana."""
        movimientos: list[ScrapedMovement] = []
        pagina = 1
        while True:
            self._responder_inactividad(session)
            self._verificar_antibot(session)
            filas = self._esperar_filas(session)
            self._verificar_antibot(session)

            leidos = [self._interpretar(fila, pagina, cuenta) for fila in filas]
            movimientos.extend(
                mov for mov in leidos if self._dentro_de_ventana(mov, config)
            )

            if not session.hay_pagina_siguiente():
                break
            if self._ventana_cubierta(leidos, config):
                break
            session.ir_a_pagina_siguiente()
            pagina += 1

        return self._colapsar_duplicados(movimientos), pagina

    def _colapsar_duplicados(
        self, movimientos: Sequence[ScrapedMovement]
    ) -> tuple[ScrapedMovement, ...]:
        """Colapsa el duplicado truncado que el banco manda por cada PAGO QR.

        La API del banco devuelve, para el mismo pago, dos registros con la misma
        fecha, importe y referencia: uno con el nombre completo del pagador y
        otro con el nombre corto (por ejemplo `PAGO QR VALERIA CASTR` junto a
        `PAGO QR VALERIA CASTRILLON SAL`). La tabla del portal muestra los dos y
        la verificacion terminaba en `ambiguo` porque veia dos candidatos con el
        mismo valor. Se descarta el corto: la descripcion larga es un superconjunto
        y aporta el dato que se muestra al operador.

        Solo se colapsa cuando una descripcion es **prefijo estricto** de otra
        con el mismo dia, valor y referencia; dos pagos distintos del mismo
        importe (descripciones no relacionadas) se conservan.
        """
        conservados: list[ScrapedMovement] = []
        for mov in movimientos:
            tapado = False
            for otro in movimientos:
                if otro is mov or otro.descripcion == mov.descripcion:
                    continue
                if (
                    otro.fecha == mov.fecha
                    and otro.valor == mov.valor
                    and otro.referencia == mov.referencia
                    and otro.descripcion.startswith(mov.descripcion)
                ):
                    tapado = True
                    # Linea estable y auditable: la parsea
                    # `infra/check_qr_duplicates.py` para contar pares por dia
                    # sin abrir la base. Los cuatro datos que pide el operador:
                    # dia, valor, referencia y las dos descripciones.
                    self._log.info(
                        "qr_duplicado dia=%s valor=%s referencia=%s descartada=%r conservada=%r",
                        mov.fecha.isoformat(),
                        mov.valor,
                        mov.referencia,
                        mov.descripcion,
                        otro.descripcion,
                    )
                    break
            if not tapado:
                conservados.append(mov)
        return tuple(conservados)

    def _esperar_filas(
        self, session: PortalSession, timeout: float = 45.0
    ) -> list[list[str]]:
        """Espera a que la tabla "Tus movimientos" traiga filas.

        La tabla se arma con los datos de la API del banco: unos segundos
        después de abrir la pestaña todavía está vacía (sólo el spinner). Sin
        esta espera el scrape terminaba con cero movimientos.
        """
        limite = time.monotonic() + timeout
        filas = session.filas_de_movimientos()
        intento = 0
        while time.monotonic() < limite and not filas:
            if intento % 5 == 0:
                self._revisar_pantalla_segura(session)
            intento += 1
            time.sleep(SONDEO_S)
            filas = session.filas_de_movimientos()
        return filas

    def _revisar_pantalla_segura(self, session: PortalSession) -> None:
        """Verifica en una sola lectura de texto si hay modal de inactividad o antibot."""
        self._responder_inactividad(session)
        self._verificar_antibot(session)

    def _responder_inactividad(self, session: PortalSession) -> None:
        """Contesta el modal de inactividad del portal, si aparece.

        El portal cancela el proceso a los 2 minutos sin actividad. El modal se
        detecta **por texto** (su contenedor se reporta invisible aunque el texto
        se renderice) y se responde con su botón afirmativo.
        """
        try:
            if session.responder_inactividad():
                self._log.info(
                    "El portal preguntó si el operador seguía presente; se respondió para "
                    "no perder la sesión."
                )
        except Exception:
            # Si el modal no está, no hay nada que hacer: el flujo sigue.
            pass

    def _interpretar(self, fila: Sequence[str], pagina: int, cuenta: str) -> ScrapedMovement:
        """Convierte una fila del portal en movimiento (delega el formato al parser)."""
        try:
            parseado = parse_movement_row(fila)
        except FormatoDeMovimientoInvalido as exc:
            raise BankScrapeError(
                CODIGO_PORTAL_NO_DISPONIBLE,
                f"una fila de la tabla no se pudo interpretar: {exc}",
            ) from exc
        return ScrapedMovement(
            id_externo=identificador_externo(
                parseado.fecha,
                parseado.referencia,
                parseado.valor,
                parseado.descripcion,
            ),
            fecha=parseado.fecha,
            descripcion=parseado.descripcion,
            referencia=parseado.referencia,
            referencia_utilizable=parseado.referencia_utilizable,
            pagador_nombre=parseado.pagador_nombre,
            valor=parseado.valor,
            direccion=parseado.direccion,
            es_candidato_pago=parseado.es_candidato_pago,
            pagina=pagina,
            cuenta_origen=cuenta,
        )

    @staticmethod
    def _dentro_de_ventana(movimiento: ScrapedMovement, config: NodeConfig) -> bool:
        """¿El movimiento cae en la ventana? (El portal sólo muestra fechas.)"""
        return (
            config.window_start.date()
            <= movimiento.fecha
            <= config.window_end.date()
        )

    @staticmethod
    def _ventana_cubierta(
        leidos: Sequence[ScrapedMovement],
        config: NodeConfig,
    ) -> bool:
        """¿Se puede dejar de paginar? Sólo si la tabla va de antigua a nueva.

        El portal ordena las páginas de más antigua a más nueva (hipótesis): si
        una página entera es anterior a la ventana y viene ordenada, las
        páginas siguientes no pueden traer nada de la ventana. Con el orden
        inverso la condición nunca se cumple y se recorren todas las páginas.
        """
        if not leidos:
            return False
        fechas = [mov.fecha for mov in leidos]
        if max(fechas) >= config.window_start.date():
            return False
        return fechas == sorted(fechas)

    @staticmethod
    def _texto_indica(session: PortalSession, marcas: Sequence[str]) -> bool:
        """¿El texto visible de la sesión contiene alguna de las marcas?"""
        texto = session.texto_visible().casefold()
        return any(marca in texto for marca in marcas)

    def _verificar_antibot(self, session: PortalSession) -> None:
        """El desafío antibot es un fallo explícito, no algo que se esquive."""
        if self._texto_indica(session, MARCAS_ANTIBOT):
            raise BankScrapeError(
                CODIGO_ANTIBOT,
                "el portal pidió una verificación de seguridad: hay que entrar a mano",
            )


# --- Sesión real (Playwright) ---


def _headless() -> bool:
    """¿El navegador corre sin ventana? (por defecto, con ventana)."""
    return os.environ.get(ENV_HEADLESS, "").strip().lower() in {"1", "true", "yes", "si"}


def _puerto_cdp(config: NodeConfig) -> int:
    """Puerto local de reconexión del nodo (uno por tenant, configurable).

    Un offset estable por tenant evita el choque si dos tenants compartieran la
    misma PC; en los nodos reales hay un tenant por máquina.
    """
    bruto = os.environ.get(ENV_CDP_PORT, "").strip()
    if bruto:
        try:
            return int(bruto)
        except ValueError:
            pass
    offset = int(hashlib.sha256(config.tenant.encode("utf-8")).hexdigest(), 16) % 200
    return _PUERTO_CDP_POR_DEFECTO + offset


def _reconexion_habilitada() -> bool:
    """¿Se recupera por reconexión antes de re-autenticar? (sí por defecto)."""
    bruto = os.environ.get(ENV_RECONEXION, "true").strip().lower()
    return bruto not in {"0", "false", "no", "off"}


def _segundos_env(nombre: str, por_defecto: float, *, minimo: float) -> float:
    """Lee `nombre` como segundos; vuelve al valor por defecto si falta o es inválido."""
    bruto = os.environ.get(nombre, "").strip()
    if not bruto:
        return por_defecto
    try:
        valor = float(bruto)
    except ValueError:
        return por_defecto
    return valor if valor >= minimo else por_defecto


def _login_campo_timeout_ms() -> int:
    """Espera máxima (ms) a que Angular pinte un campo del login (configurable)."""
    return int(
        _segundos_env(ENV_LOGIN_CAMPO_TIMEOUT_S, _DEFAULT_LOGIN_CAMPO_TIMEOUT_S, minimo=5.0)
        * 1000
    )


def _login_boton_timeout_s() -> float:
    """Espera máxima (s) a que Angular habilite el botón de ingreso (configurable)."""
    return _segundos_env(ENV_LOGIN_BOTON_TIMEOUT_S, _DEFAULT_LOGIN_BOTON_TIMEOUT_S, minimo=1.0)


def _login_recarga_reintento_habilitado() -> bool:
    """¿Recargar el login una vez si Angular no pintó el campo de usuario? (sí)."""
    bruto = os.environ.get(ENV_LOGIN_RECARGA_REINTENTO, "true").strip().lower()
    return bruto not in {"0", "false", "no", "off"}


def _version_instalada(paquete: str) -> str | None:
    """Versión instalada de `paquete`, o `None` si no está (no lo importa)."""
    try:
        return importlib.metadata.version(paquete)
    except importlib.metadata.PackageNotFoundError:
        return None


def _patchright_disponible() -> bool:
    try:
        return importlib.util.find_spec(MOTOR_PATCHRIGHT) is not None
    except (ImportError, ValueError):
        return False


def _motor_navegador() -> str:
    """Motor del navegador.

    `BANK_MOTOR=playwright` o `BANK_MOTOR=patchright` lo fijan. Sin valor (o con
    otro) se usa patchright si está instalado y Playwright si no.
    """
    elegido = os.environ.get(ENV_MOTOR, "").strip().lower()
    if elegido in (MOTOR_PLAYWRIGHT, MOTOR_PATCHRIGHT):
        return elegido
    return MOTOR_PATCHRIGHT if _patchright_disponible() else MOTOR_PLAYWRIGHT


def estado_motor() -> dict[str, Any]:
    """Motor configurado y efectivo, para el diagnóstico (no abre el navegador)."""
    return {
        "configurado": os.environ.get(ENV_MOTOR, "").strip().lower() or "auto",
        "efectivo": _motor_navegador(),
        "patchright": _version_instalada("patchright"),
        "playwright": _version_instalada("playwright"),
    }


def default_session_factory(config: NodeConfig) -> PortalSession:
    """Abre el navegador real con el perfil persistente del nodo.

    Playwright se importa **dentro** de la función: el paquete importa (y la
    suite offline corre) sin la dependencia instalada.

    Args:
        config: configuración del nodo (de ahí sale el perfil y la etiqueta).

    Returns:
        La sesión lista para raspar.

    Raises:
        BankScrapeError: si Playwright no está instalado o el navegador no
            arranca.
    """
    motor = _motor_navegador()
    try:
        if motor == MOTOR_PATCHRIGHT:
            from patchright.sync_api import sync_playwright
        else:
            from playwright.sync_api import sync_playwright
    except ImportError as exc:
        # Sin el motor pedido NO se cae al otro: el error es explícito y no
        # se envía ningún login.
        raise BankScrapeError(
            CODIGO_PORTAL_NO_DISPONIBLE,
            (
                f"{motor} no está instalado en el nodo: instalalo en el .venv de la "
                "API (`pip install patchright==1.64.4` o `uv sync --extra bank`)"
            ),
        ) from exc

    base = os.environ.get(ENV_URL_BASE, "").strip() or URL_BASE_PORTAAL
    # El puerto de reconexión sólo se abre si la recuperación está activa: así
    # `BANK_RECONEXION=0` es un interruptor completo (sin puerto, sin recuperación)
    # y deja el arranque idéntico al anterior.
    puerto = _puerto_cdp(config) if _reconexion_habilitada() else None
    log = obtener_logger_scraper(__name__)
    # Antes de un arranque nuevo: cerrar el Chrome huérfano del perfil (sobrante
    # de una caída anterior) y soltar su bloqueo, para no pelear contra él.
    _preparar_lanzamiento_limpio(config, log)
    gestor = sync_playwright().start()
    try:
        # Sin `trace`, sin `video` y sin capturas: el login es un secreto.
        # Nunca corras el nodo con `DEBUG=pw:api`: Playwright imprime en
        # pantalla los valores que se escriben en los formularios.
        contexto = _abrir_contexto(gestor, config, motor=motor, puerto=puerto)
    except Exception as exc:
        with contextlib.suppress(Exception):
            gestor.stop()
        raise BankScrapeError(
            CODIGO_PORTAL_NO_DISPONIBLE,
            f"no se pudo abrir el navegador del nodo: {exc}",
        ) from exc

    pagina = contexto.pages[0] if contexto.pages else contexto.new_page()
    sesion = PlaywrightPortalSession(
        gestor=gestor,
        contexto=contexto,
        pagina=pagina,
        contrato=CONTRATO_PORTAAL,
        base_url=base,
        motor=motor,
        puerto_cdp=puerto,
    )
    # Por si Chrome restauró la ventana en pantalla pese a los flags.
    sesion.ocultar_ventana()
    return sesion


#: Hosts del portal (y de sus proveedores) a los que se permite **navegar**.
#:
#: El portal abre *pop-under* de afiliados (en la captura real redirigió a
#: `aliexpress.com` con `aff_fcid`), y esa redirección se lleva la pestaña
#: mientras el nodo está escribiendo las credenciales. Cortar la navegación
#: fuera del banco evita que el scrape se rompa a mitad de camino.
HOSTS_NAVEGACION_PERMITIDOS = ("bancolombia.com",)


def _spec_del_contrato(contrato: Any, nombre: str) -> Any:
    """Devuelve un selector del contrato, con respaldo al contrato vigente.

    El contrato inyectado manda; si no trae ese campo se usa el contrato
    vigente y, si tampoco, el fallo es explícito.
    """
    valor = getattr(contrato, nombre, None)
    if valor is None:
        valor = getattr(CONTRATO_PORTAAL, nombre, None)
    if valor is None:
        raise BankScrapeError(
            CODIGO_PORTAL_NO_DISPONIBLE,
            f"el contrato del portal no define el selector '{nombre}'",
        )
    return valor


def _es_host_permitido(host: str) -> bool:
    """¿La navegación es a un host del banco (o a un esquema no-http)?"""
    if not host:
        return True
    return any(
        host == permitido or host.endswith(f".{permitido}")
        for permitido in HOSTS_NAVEGACION_PERMITIDOS
    )


def _bloquear_redirecciones(contexto: Any) -> None:
    """Corta las navegaciones fuera del banco y cierra los pop-up."""

    def _al_navegar(ruta: Any) -> None:
        try:
            if ruta.request.is_navigation_request():
                # Sólo las navegaciones de **nivel superior**: los iframes de
                # terceros (Genesys, Medallia, el propio challenge de Incapsula)
                # se dejan pasar, o la página del portal se rompe.
                marco = ruta.request.frame
                if marco is not None and marco.parent_frame is not None:
                    ruta.continue_()
                    return
                host = urlparse(ruta.request.url).hostname or ""
                if not _es_host_permitido(host):
                    ruta.abort()
                    return
        except Exception:
            pass
        with contextlib.suppress(Exception):
            ruta.continue_()

    with contextlib.suppress(Exception):
        contexto.route("**/*", _al_navegar)
    _cerrar_popups(contexto)


def _cerrar_popups(contexto: Any) -> None:
    """Cierra los pop-up (se abren como páginas nuevas del contexto).

    Sólo cierra la página nueva si YA hay otra página viva (la principal): así un
    pop-under de afiliado se cierra, pero una pestaña de *recuperación* abierta
    cuando la principal murió (no queda ninguna otra viva) sobrevive en vez de
    auto-cerrarse.
    """

    def _al_abrir_pagina(pagina_nueva: Any) -> None:
        with contextlib.suppress(Exception):
            otras_vivas = [
                p for p in contexto.pages if p is not pagina_nueva and not p.is_closed()
            ]
            if otras_vivas:
                pagina_nueva.close()

    with contextlib.suppress(Exception):
        contexto.on("page", _al_abrir_pagina)


def _proteger_contexto(contexto: Any, motor: str) -> None:
    """Filtro de navegación según el motor.

    Con patchright NO se instala `route('**/*')`: con rutas activas Playwright
    desactiva la caché HTTP y salta los service workers de la página, otra
    diferencia frente a un Chrome manejado por una persona. Los pop-up se
    siguen cerrando.
    """
    if motor == MOTOR_PATCHRIGHT:
        _cerrar_popups(contexto)
    else:
        _bloquear_redirecciones(contexto)


def _sanear_perfil_chrome(profile_dir: Path) -> None:
    """Limpia el estado de cierre previo para evitar 'Restore pages?' y Translate."""
    prefs_path = profile_dir / "Default" / "Preferences"
    if not prefs_path.is_file():
        return
    try:
        raw = json.loads(prefs_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        changed = False
        profile_cfg = raw.get("profile")
        if not isinstance(profile_cfg, dict):
            profile_cfg = {}
            raw["profile"] = profile_cfg
        if profile_cfg.get("exit_type") != "Normal":
            profile_cfg["exit_type"] = "Normal"
            changed = True
        if profile_cfg.get("exited_cleanly") is not True:
            profile_cfg["exited_cleanly"] = True
            changed = True
        translate_cfg = raw.get("translate")
        if not isinstance(translate_cfg, dict):
            translate_cfg = {}
            raw["translate"] = translate_cfg
        if translate_cfg.get("enabled") is not False:
            translate_cfg["enabled"] = False
            changed = True
        # Una ventana guardada como maximizada se restauraría en pantalla y
        # taparía la caja: la posición la deciden los flags de arranque.
        browser_cfg = raw.get("browser")
        colocacion = browser_cfg.get("window_placement") if isinstance(browser_cfg, dict) else None
        if isinstance(colocacion, dict) and colocacion.get("maximized") is not False:
            colocacion["maximized"] = False
            changed = True
        if changed:
            prefs_path.write_text(json.dumps(raw), encoding="utf-8")
    except Exception:
        pass


def _pids_chrome_del_perfil(profile_dir: Path) -> list[int]:
    """PIDs de los `chrome.exe` cuya línea de comando usa ESTE perfil (Windows).

    Es quirúrgico: el `--user-data-dir` del scraper es un directorio propio,
    fuera del perfil normal del usuario, así que nunca toca el Chrome personal
    de quien atiende la caja. Chrome abre varios procesos por perfil (navegador,
    renderers, GPU); se devuelven todos.
    """
    if sys.platform != "win32":
        return []
    ruta = str(profile_dir)
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*{ruta}*' }} | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        salida = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except Exception:  # noqa: BLE001 - enumerar nunca debe tumbar el arranque
        return []
    return [int(x) for x in salida.split() if x.strip().isdigit()]


def _matar_chrome_del_perfil(profile_dir: Path, log: logging.Logger) -> int:
    """Cierra a la fuerza el Chrome huérfano de ESTE perfil. Devuelve cuántos."""
    pids = _pids_chrome_del_perfil(profile_dir)
    for pid in pids:
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    if pids:
        log.warning(
            "Cerrado Chrome huérfano del perfil (%d proceso[s]) antes del arranque: %s",
            len(pids),
            profile_dir,
        )
    return len(pids)


def _limpiar_bloqueo_perfil(profile_dir: Path) -> None:
    """Borra los locks de 'perfil en uso' que deja un Chrome muerto sin limpiar."""
    for nombre in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
        with contextlib.suppress(Exception):
            (profile_dir / nombre).unlink(missing_ok=True)


def _preparar_lanzamiento_limpio(config: NodeConfig, log: logging.Logger) -> None:
    """Antes de un arranque NUEVO: mata cualquier Chrome huérfano del perfil y
    suelta su bloqueo, para que un login en frío no pelee contra un sobrante de
    una caída anterior. Nunca levanta: la limpieza no debe tumbar el arranque."""
    profile_dir = config.profile_dir.expanduser()
    try:
        if _matar_chrome_del_perfil(profile_dir, log):
            time.sleep(0.5)
        _limpiar_bloqueo_perfil(profile_dir)
    except Exception as exc:  # noqa: BLE001
        log.debug("Limpieza previa al arranque falló (ignorada): %s", exc)


def _abrir_contexto(
    gestor: Any, config: NodeConfig, *, motor: str = MOTOR_PLAYWRIGHT, puerto: int | None = None
) -> Any:
    """Abre el navegador persistente con la huella menos automatizable posible.

    El portal está detrás de Imperva/Incapsula, que **rebota** al Chromium
    empaquetado por Playwright cuando corre en headless. Con Chrome real
    (`channel="chrome"`), en headed, sin el flag `--enable-automation` y sin
    `navigator.webdriver`, el challenge se resuelve.

    Si Chrome no está instalado, se cae al Chromium de Playwright (con un
    mensaje claro, porque probablemente el portal lo rechace).
    """
    profile_dir = config.profile_dir.expanduser()
    _sanear_perfil_chrome(profile_dir)
    ancho, alto = tamano_ventana()
    argumentos = dict(
        user_data_dir=str(profile_dir),
        headless=_headless(),
        locale=os.environ.get(ENV_LOCALE, "es-CO"),
        timezone_id=os.environ.get(ENV_TIMEZONE, "America/Bogota"),
        # Sin viewport emulado: la página mide lo que mide la ventana real, que
        # tiene el tamaño de una maximizada en esta PC pero vive fuera del
        # escritorio (ver VENTANA_FUERA_X): nunca se ve en la caja.
        no_viewport=True,
        ignore_default_args=["--enable-automation"],
        # El portal rebota headless (portal_no_disponible): corre *headed*.
        args=[
            "--disable-blink-features=AutomationControlled",
            f"--window-position={VENTANA_FUERA_X},{VENTANA_FUERA_X}",
            f"--window-size={ancho},{alto}",
            *([f"--remote-debugging-port={puerto}"] if puerto else []),
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
            "--disable-features=Translate,TranslateUI",
            "--lang=es-CO",
        ],
    )
    if motor == MOTOR_PATCHRIGHT:
        # Patchright ya quita `--enable-automation` y fija sus propios flags
        # contra la detección: no se le suman los parches de Playwright.
        argumentos.pop("ignore_default_args", None)
        argumentos["args"] = [
            arg
            for arg in argumentos["args"]  # type: ignore[union-attr]
            if not str(arg).startswith("--disable-blink-features")
        ]
    canal = os.environ.get(ENV_CANAL, "").strip() or "chrome"
    try:
        contexto = gestor.chromium.launch_persistent_context(channel=canal, **argumentos)
    except Exception as exc:
        if canal == "chrome":
            # Chrome real no está instalado en esta máquina: se intenta el
            # Chromium de Playwright (el portal puede rechazarlo).
            contexto = gestor.chromium.launch_persistent_context(**argumentos)
            if motor != MOTOR_PATCHRIGHT:
                with contextlib.suppress(Exception):
                    contexto.add_init_script(_SCRIPT_SIN_AUTOMATIZACION)
            _proteger_contexto(contexto, motor)
            return contexto
        raise exc
    # Chrome real con `--disable-blink-features=AutomationControlled` ya expone
    # `navigator.webdriver === false` y su `window.chrome` completo. El script
    # de disfraz (sólo para el Chromium de Playwright) lo empeoraba: cambia
    # `window.chrome` por un objeto sin `loadTimes`/`csi` y deja `webdriver`
    # como propiedad propia de `navigator`, dos huellas clásicas de robot.
    _proteger_contexto(contexto, motor)
    return contexto


class PlaywrightPortalSession:
    """La sesión real del portal sobre Playwright (API síncrona).

    Traduce el `PortalSession` a la pantalla: los selectores salen del
    contrato (`portal_pages.py`) y las operaciones de red que fallen se
    traducen a `BankScrapeError("portal_no_disponible")`.
    """

    def __init__(
        self,
        *,
        gestor: Any,
        contexto: Any,
        pagina: Any,
        contrato: PortalContract,
        base_url: str,
        motor: str = MOTOR_PLAYWRIGHT,
        puerto_cdp: int | None = None,
    ) -> None:
        self._gestor = gestor
        self.motor = motor
        self._contexto = contexto
        self._pagina = pagina
        self._puerto_cdp = puerto_cdp
        self._contrato = contrato
        self._base_url = base_url.rstrip("/")
        self.ultima_estrategia: str | None = None
        self.ultimo_tiempos_auth: dict[str, Any] | None = None
        self.ultimo_click_info: dict[str, Any] | None = None

    def _spec(self, nombre: str) -> Any:
        """Devuelve un selector del contrato.

        El contrato inyectado manda, pero si no trae ese campo (por ejemplo,
        porque el proceso tiene una versión anterior del módulo cargada) se usa
        el contrato vigente. Si tampoco está, el fallo es explícito.
        """
        return _spec_del_contrato(self._contrato, nombre)

    # --- ventana ---

    def _ventana(self) -> tuple[Any, int, dict[str, Any]] | None:
        """Sesión CDP, id y límites de la ventana de esta página (best-effort)."""
        crear = getattr(self._contexto, "new_cdp_session", None)
        if not callable(crear):
            return None
        try:
            cdp = crear(self._pagina)
            ventana = cdp.send("Browser.getWindowForTarget")
            return cdp, int(ventana["windowId"]), dict(ventana.get("bounds") or {})
        except Exception:
            return None

    @staticmethod
    def _ajustar_ventana(cdp: Any, ventana_id: int, *limites: dict[str, Any]) -> None:
        for limite in limites:
            cdp.send("Browser.setWindowBounds", {"windowId": ventana_id, "bounds": limite})

    def mostrar_ventana(self) -> None:
        """Ventana real y maximizada en pantalla para el login.

        Sólo con `BANK_VENTANA_LOGIN=visible` (diagnóstico): por defecto la
        ventana nunca sale del área fuera del escritorio.
        """
        ventana = self._ventana()
        if ventana is None:
            return
        cdp, ventana_id, limites = ventana
        try:
            estado = limites.get("windowState")
            if estado == "maximized":
                return
            pasos: list[dict[str, Any]] = []
            if estado in {"minimized", "fullscreen"}:
                pasos.append({"windowState": "normal"})
            pasos += [{"left": 0, "top": 0}, {"windowState": "maximized"}]
            self._ajustar_ventana(cdp, ventana_id, *pasos)
        except Exception:
            return
        finally:
            with contextlib.suppress(Exception):
                cdp.detach()

    def ocultar_ventana(self) -> None:
        """Lleva la ventana fuera del escritorio, con el tamaño de una maximizada."""
        ventana = self._ventana()
        if ventana is None:
            return
        cdp, ventana_id, _limites = ventana
        try:
            self._ajustar_ventana(cdp, ventana_id, {"windowState": "normal"}, ventana_oculta())
        except Exception:
            return
        finally:
            with contextlib.suppress(Exception):
                cdp.detach()

    # --- navegación ---

    def ir_a_autenticacion(self) -> None:
        """Abre la pantalla de autenticación."""
        self._ir(self._spec("path_auth"))

    def ir_a_home(self) -> None:
        """Asegura que la pantalla principal esté abierta.

        **No** recarga si ya estamos ahí: tras el login la SPA ya quedó en
        `/home`, y una recarga completa reinicia la aplicación (y con ella la
        sesión en memoria).
        """
        if self.url_actual().rstrip("/").endswith(self._spec("path_home").rstrip("/")):
            return
        self._ir(self._spec("path_home"))

    def ir_a_movimientos(self) -> None:
        """Abre la pestaña "Movimientos" de la cuenta ya abierta.

        **Nunca** navega por URL: recargar una ruta profunda reinicia la SPA y
        destruye la sesión (el portal vuelve al login). La navegación real es
        client-side: se abre la cuenta desde el home y se pulsa la pestaña.
        """
        self._abrir_pestana_movimientos()

    def url_actual(self) -> str:
        """URL de la página actual."""
        return self._pagina.url

    def texto_visible(self) -> str:
        """Texto visible de la página (para detectar avisos del portal)."""
        return self._llamar(self._pagina.locator("body").inner_text)

    # --- autenticación ---

    def _limpiar_campo(self, campo: Any) -> None:
        """Limpia un campo por teclado real si el perfil persistente dejó autofill."""
        try:
            if str(campo.input_value() or ""):
                self._llamar(campo.press, "Control+a")
                self._llamar(campo.press, "Backspace")
        except Exception:
            pass

    def escribir_credenciales(self, usuario: str, clave: str) -> None:
        """Escribe usuario y contraseña con **eventos de teclado reales**.

        El login real es un formulario Angular y el campo de clave está
        enmascarado (`svppasswordmask`, `type="text"`). Con `fill()` los valores
        no llegan al control: el form queda `ng-pristine` y el botón
        `data-test='login-button'` **nunca** se habilita, así que el login no
        ocurre. Con teclado real Angular registra los valores y habilita el
        botón.

        El campo de clave **nunca** se vuelve a leer: su valor visible es la
        máscara (`●●●●`), no el secreto.

        Por defecto escribe de corrido; el ritmo lento es opcional (ver
        `ENV_LOGIN_RITMO`).
        """
        t0 = time.monotonic()
        campo_usuario = self._esperar_campo_usuario_con_recarga()
        t_u_visible = time.monotonic()
        _pausa_humana(PAUSA_LECTURA_LOGIN_S)
        self._acercar_mouse(campo_usuario)
        self._click_acotado(campo_usuario, 15_000)
        t_u_click = time.monotonic()
        self._limpiar_campo(campo_usuario)
        self._teclear(campo_usuario, usuario, TECLA_USUARIO_MS)
        t_u_type = time.monotonic()
        campo_clave = self._localizar(self._spec("login_clave"))
        self._esperar_campo_login(campo_clave, "clave")
        _pausa_humana(PAUSA_ENTRE_CAMPOS_S)
        self._acercar_mouse(campo_clave)
        self._click_acotado(campo_clave, 15_000)
        t_p_click = time.monotonic()
        self._limpiar_campo(campo_clave)
        self._teclear(campo_clave, clave, TECLA_CLAVE_MS)
        with contextlib.suppress(Exception):
            campo_clave.press("Tab")
        t_fin = time.monotonic()
        self.ultimo_tiempos_auth = {
            "ritmo": _ritmo_login(),
            # Lo que tardó Angular en pintar el formulario (incluido en click_u_ms).
            "espera_u_ms": int((t_u_visible - t0) * 1000),
            "click_u_ms": int((t_u_click - t0) * 1000),
            "type_u_ms": int((t_u_type - t_u_click) * 1000),
            "click_p_ms": int((t_p_click - t_u_type) * 1000),
            "type_p_ms": int((t_fin - t_p_click) * 1000),
            **self._huella_login(),
            "motor": self.motor,
        }

    def _teclear(self, campo: Any, texto: str, rango_ms: tuple[int, int]) -> None:
        """Escribe `texto` con teclas reales: de corrido o, a ritmo humano, pausado.

        `rango_ms` sólo aplica al ritmo humano. De corrido tampoco se pierden
        teclas: `keyboard.type` espera a que la página procese cada una antes de
        mandar la siguiente. Usa el teclado de la página: el clic previo ya dejó el foco en `campo`.
        (`Locator.press_sequentially` por tecla re-enfocaría el campo en cada
        llamada y, sin foco de ventana, Playwright lleva el cursor al inicio.)
        """
        teclado = getattr(self._pagina, "keyboard", None)
        if teclado is None or not hasattr(teclado, "type"):
            # Dobles de prueba sin teclado de página: una sola llamada.
            self._llamar(campo.press_sequentially, texto, delay=sum(rango_ms) // 2)
            return
        if _ritmo_login() == RITMO_INMEDIATO:
            self._llamar(teclado.type, texto)
            return
        for caracter in texto:
            self._llamar(
                teclado.type, caracter, delay=random.randint(*TECLA_PRESIONADA_MS)
            )
            time.sleep(random.randint(*rango_ms) / 1000)

    def _acercar_mouse(self, objetivo: Any) -> None:
        """Lleva el mouse al elemento en varios pasos, como una mano (best-effort).

        Sólo con ritmo humano: el clic ya lleva el mouse al elemento.
        """
        if _ritmo_login() != RITMO_HUMANO:
            return
        mouse = getattr(self._pagina, "mouse", None)
        if mouse is None or not hasattr(mouse, "move"):
            return
        try:
            caja = getattr(objetivo, "first", objetivo).bounding_box(timeout=2_000)
            if not caja:
                return
            x = caja["x"] + caja["width"] * random.uniform(0.3, 0.7)
            y = caja["y"] + caja["height"] * random.uniform(0.35, 0.65)
            mouse.move(x, y, steps=random.randint(12, 28))
        except Exception:
            return

    def _huella_login(self) -> dict[str, Any]:
        """Visibilidad, foco y marcas de automatización que ve la página (sin PII)."""
        evaluar = getattr(self._pagina, "evaluate", None)
        if not callable(evaluar):
            return {}
        try:
            datos = evaluar(_SCRIPT_HUELLA_LOGIN)
        except Exception:
            return {}
        if not isinstance(datos, dict):
            return {}
        claves = (
            "visible",
            "foco",
            "webdriver",
            "chrome_loadtimes",
            "ms_en_pagina",
            "pantalla",
            "ventana",
            "pagina",
            "ventana_x",
        )
        return {clave: datos.get(clave) for clave in claves}

    def _esperar_campo_usuario_con_recarga(self) -> Any:
        """Espera el campo de usuario; si Angular no lo pinta, recarga el login UNA vez.

        En PC con RAM ajustada Angular a veces pinta el cascarón del login
        (título, botón deshabilitado) pero no el campo de usuario. Recargar
        `/autenticacion` es seguro —es pre-sesión, no es un intento de login y no
        dispara el enfriamiento del banco— y reinicia el render. Si tras la
        recarga sigue sin aparecer, se propaga el error claro de siempre.
        """
        campo = self._localizar(self._spec("login_usuario"))
        try:
            self._esperar_campo_login(campo, "usuario")
            return campo
        except BankScrapeError:
            if not _login_recarga_reintento_habilitado():
                raise
        self.ir_a_autenticacion()
        campo = self._localizar(self._spec("login_usuario"))
        self._esperar_campo_login(campo, "usuario")
        return campo

    def _esperar_campo_login(
        self, campo: Any, nombre: str, timeout_ms: int | None = None
    ) -> None:
        """Espera el render visible de Angular antes de interactuar con el campo."""
        if timeout_ms is None:
            timeout_ms = _login_campo_timeout_ms()
        objetivo = getattr(campo, "first", campo)
        esperar = getattr(objetivo, "wait_for", None)
        if callable(esperar):
            try:
                self._llamar(esperar, state="visible", timeout=timeout_ms)
            except BankScrapeError as exc:
                raise BankScrapeError(
                    CODIGO_PORTAL_NO_DISPONIBLE,
                    (
                        "el portal abrió la autenticación, pero Angular no dejó "
                        f"visible el campo de {nombre} tras {timeout_ms // 1000} s"
                    ),
                ) from exc
            return

        # Compatibilidad con dobles de prueba o sesiones alternativas sin
        # Locator.wait_for; producción usa la espera nativa de Playwright.
        limite = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < limite:
            try:
                if objetivo.count() > 0 and objetivo.is_visible():
                    return
            except Exception:
                pass
            time.sleep(SONDEO_S)
        raise BankScrapeError(
            CODIGO_PORTAL_NO_DISPONIBLE,
            (
                "el portal abrió la autenticación, pero Angular no dejó "
                f"visible el campo de {nombre} tras {timeout_ms // 1000} s"
            ),
        )

    def esperar_boton_login_habilitado(self, timeout_s: float | None = None) -> bool:
        """Da tiempo a Angular para validar y habilitar el formulario."""
        if timeout_s is None:
            timeout_s = _login_boton_timeout_s()
        boton = self._localizar(self._spec("login_enviar"))
        limite = time.monotonic() + timeout_s
        while time.monotonic() < limite:
            try:
                if (
                    boton.count() > 0
                    and boton.first.is_visible()
                    and self._esta_habilitado(boton.first, 400)
                ):
                    return True
            except Exception:
                pass
            time.sleep(SONDEO_S)
        return False

    def _enviar_boton(self, spec_nombre: str, *, es_otp: bool, timeout_ms: int = 15_000) -> None:
        """Localiza y pulsa un botón específico del formulario capturando diagnóstico seguro."""
        boton = self._localizar(self._spec(spec_nombre))
        info: dict[str, Any] = {
            "otp": es_otp,
            "spec": spec_nombre,
            "estrategia": getattr(self, "ultima_estrategia", None),
        }
        try:
            cnt = int(boton.count())
            info["count"] = cnt
            if cnt > 0:
                info["vis"] = bool(boton.first.is_visible())
                info["en"] = self._esta_habilitado(boton.first, 400)
                hit = self._hit_test(boton.first)
                if hit:
                    info["hit"] = hit
        except Exception:
            pass
        self.ultimo_click_info = info
        self._click_acotado(boton.first, timeout_ms)

    @staticmethod
    def _hit_test(objetivo: Any) -> str | None:
        """Inspecciona qué elemento recibe el clic en el centro de `objetivo` (sin PII)."""
        if not hasattr(objetivo, "evaluate"):
            return None
        try:
            hit = objetivo.evaluate(
                """el => {
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return 'empty_rect';
                    const cx = r.left + r.width / 2;
                    const cy = r.top + r.height / 2;
                    const top = document.elementFromPoint(cx, cy);
                    return (top ? top.tagName + '.' + (top.className || '').toString().slice(0, 40) : 'none')
                        + '|same=' + (top === el || el.contains(top))
                        + '|dis=' + el.hasAttribute('disabled');
                }"""
            )
            return str(hit)[:120]
        except Exception:
            return None

    @staticmethod
    def _esta_habilitado(objetivo: Any, timeout_ms: int = 400) -> bool:
        """Consulta `is_enabled` con timeout acotado (evita esperas de 30 s al re-renderizar)."""
        if not hasattr(objetivo, "is_enabled"):
            return True
        try:
            return bool(objetivo.is_enabled(timeout=timeout_ms))
        except TypeError:
            return bool(objetivo.is_enabled())

    def _click_acotado(self, objetivo: Any, timeout_ms: int) -> None:
        """Hace clic con timeout acotado, tolerando doubles de prueba sin `timeout=`."""
        try:
            self._llamar(objetivo.click, timeout=timeout_ms)
        except BankScrapeError as exc:
            if isinstance(exc.__cause__, TypeError):
                self._llamar(objetivo.click)
            else:
                raise

    def enviar_login(self) -> None:
        """Envía el formulario de usuario/clave sin confundirlo con el paso OTP.

        Con ritmo humano, antes de pulsar hace una pausa y lleva el mouse al botón.
        """
        _pausa_humana(PAUSA_ANTES_DE_ENVIAR_S)
        self._acercar_mouse(self._localizar(self._spec("login_enviar")))
        self._enviar_boton("login_enviar", es_otp=False)

    def enviar_otp(self) -> None:
        """Envía el formulario del código de verificación de un solo uso."""
        self._enviar_boton("otp_enviar", es_otp=True)

    def enviar_formulario(self) -> None:
        """Compatibilidad: envía OTP si es visible, si no envía el login."""
        if self.hay_codigo_otp():
            self.enviar_otp()
        else:
            self.enviar_login()

    def hay_codigo_otp(self) -> bool:
        """¿El portal pide un código de un solo uso en un input real?"""
        campo = self._localizar(self._spec("otp_codigo"))
        try:
            if campo.count() <= 0:
                return False
            objetivo = getattr(campo, "first", campo)
            if not objetivo.is_visible():
                return False
            if hasattr(objetivo, "evaluate"):
                es_input = bool(
                    objetivo.evaluate(
                        "el => el.tagName === 'INPUT' || el.tagName === 'TEXTAREA'"
                    )
                )
                return es_input
            return True
        except Exception:
            return False

    def escribir_codigo_otp(self, codigo: str) -> None:
        """Escribe el código en el campo del portal (no se persiste ni se registra)."""
        campo = self._localizar(self._spec("otp_codigo"))
        self._llamar(campo.click)
        self._llamar(campo.press_sequentially, codigo, delay=80)

    # --- cuentas y movimientos ---

    def tarjetas_de_cuenta(self) -> list[str]:
        """Etiquetas de botones de cuenta visibles, en el orden de la pantalla.

        La etiqueta `<p>` interna puede llevar `aria-hidden="true"` aunque el
        botón padre sea la tarjeta visible y abrible. Por eso la visibilidad y
        el filtro ARIA se aplican al botón, y el nombre se lee del `<p>` hijo.
        """
        etiquetas: list[str] = []
        tarjetas = self._llamar(self._localizar(self._spec("account_cards")).all)
        for tarjeta in tarjetas:
            try:
                if self._esta_oculto_para_aria(tarjeta):
                    continue
                if hasattr(tarjeta, "is_visible") and not tarjeta.is_visible():
                    continue
            except Exception:
                # Si no se puede determinar la visibilidad, no se acepta como
                # botón abrible.
                continue
            texto = self._etiqueta_de(tarjeta)
            if texto:
                etiquetas.append(texto)
        return etiquetas

    def abrir_cuenta(self, etiqueta: str) -> None:
        """Abre el botón visible de la cuenta indicada, nunca por posición."""
        tarjetas = self._llamar(self._localizar(self._spec("account_cards")).all)
        objetivo = " ".join(etiqueta.split()).casefold()
        coincidencias = 0
        ultimo_error: str | None = None
        ultimo_hit: str | None = None
        visibles_omitidos = 0

        for tarjeta in tarjetas:
            try:
                if self._esta_oculto_para_aria(tarjeta):
                    visibles_omitidos += 1
                    continue
                if hasattr(tarjeta, "is_visible") and not tarjeta.is_visible():
                    visibles_omitidos += 1
                    continue
            except Exception:
                # Una tarjeta cuya visibilidad no se puede confirmar no es segura
                # para seleccionar.
                visibles_omitidos += 1
                continue
            texto = " ".join(self._etiqueta_de(tarjeta).split())
            if texto.casefold() != objetivo:
                continue
            coincidencias += 1
            ultimo_hit = self._hit_test(tarjeta) or ultimo_hit
            try:
                self._click_acotado(tarjeta, 3_000)
                self.ultimo_click_info = {
                    "spec": "account_cards",
                    "total_all": len(tarjetas),
                    "coincidencias": coincidencias,
                    "ocultos": visibles_omitidos,
                    **({"hit": ultimo_hit} if ultimo_hit else {}),
                }
                return
            except BankScrapeError as exc:
                ultimo_error = str(exc)
                continue

        self.ultimo_click_info = {
            "spec": "account_cards",
            "total_all": len(tarjetas),
            "coincidencias": coincidencias,
            "ocultos": visibles_omitidos,
            **({"hit": ultimo_hit} if ultimo_hit else {}),
            **({"click_err": ultimo_error[:160]} if ultimo_error else {}),
        }
        if coincidencias > 0:
            raise BankScrapeError(
                CODIGO_PORTAL_NO_DISPONIBLE,
                f"la cuenta '{etiqueta}' ({coincidencias} nodos) no respondió "
                f"al clic: {ultimo_error}",
            )
        raise BankScrapeError(
            CODIGO_CUENTA_NO_ENCONTRADA,
            f"la etiqueta de cuenta '{etiqueta}' no está en la pantalla de cuentas "
            f"(nodos={len(tarjetas)}, ocultos={visibles_omitidos})",
        )

    @staticmethod
    def _esta_oculto_para_aria(elemento: Any) -> bool:
        """Excluye botones de cuenta dentro de copias `aria-hidden=true`.

        `Locator.is_visible()` sólo evalúa visibilidad CSS; el portal también
        renderiza copias responsive fuera del árbol accesible. Esta función se
        aplica al botón de la cuenta, nunca al `<p>` hijo: el banco marca ese
        texto `aria-hidden` intencionalmente aunque el botón sea visible.
        """
        evaluar = getattr(elemento, "evaluate", None)
        if not callable(evaluar):
            return False
        try:
            return bool(
                evaluar("el => el.closest('[aria-hidden=\"true\"]') !== null")
            )
        except Exception:
            return False

    def filas_de_movimientos(self) -> list[list[str]]:
        """Celdas de cada fila de la tabla "Tus movimientos".

        Se leen por CSS (`tr` / `td`) y no por roles ARIA: la tabla del portal
        es un componente propio y sus roles no siempre se computan. La celda
        *sticky* que duplica la fecha la resuelve el parser.
        """
        tabla = self._localizar(self._spec("movements_table"))
        try:
            filas = self._llamar(
                tabla.evaluate,
                """table => {
                    const results = [];
                    for (const tr of table.querySelectorAll('tr')) {
                        const celdas = [];
                        for (const td of tr.querySelectorAll('td')) {
                            celdas.push((td.innerText || '').trim());
                        }
                        if (celdas.length > 0) {
                            results.push(celdas);
                        }
                    }
                    return results;
                }""",
            )
            if isinstance(filas, list):
                return filas
        except Exception:
            pass

        filas_fallback: list[list[str]] = []
        for fila in self._llamar(tabla.locator("tr").all):
            celdas = [
                str(self._llamar(celda.inner_text) or "").strip()
                for celda in self._llamar(fila.locator("td").all)
            ]
            if celdas:
                filas_fallback.append(celdas)
        return filas_fallback

    def hay_pagina_siguiente(self) -> bool:
        """¿Hay una página siguiente disponible?

        La paginación real del portal son enlaces `<a>` con `aria-disabled`
        (no el atributo `disabled`), así que el estado se lee de ahí.
        """
        boton = self._localizar(self._spec("pagination_next"))
        try:
            if boton.count() == 0:
                return False
            if str(self._llamar(boton.get_attribute, "aria-disabled")).lower() == "true":
                return False
            return self._esta_habilitado(boton, 400)
        except Exception:
            return False

    def ir_a_pagina_siguiente(self) -> None:
        """Avanza a la página siguiente de la tabla."""
        self._llamar(self._localizar(self._spec("pagination_next")).click)

    def responder_inactividad(self) -> bool:
        """Contesta el modal "¿Sigues ahí?" del portal, si está en pantalla.

        El modal se busca **por texto** porque su contenedor se reporta
        invisible aunque el texto se renderice. Devuelve `True` si lo contestó.
        """
        try:
            texto = str(self.texto_visible() or "").lower()
        except Exception:
            return False
        if not any(marca in texto for marca in MARCAS_INACTIVIDAD):
            return False
        try:
            boton = self._pagina.get_by_text(
                self._spec("modal_inactividad_boton"), exact=False
            )
            if boton.count() > 0:
                self._llamar(boton.first.click)
                return True
        except Exception:
            pass
        return False

    def resolver_conflicto_sesion(self) -> bool:
        """Si el banco muestra el diálogo 'Tienes otra sesión activa', acepta continuar."""
        try:
            for selector in (
                "button:has-text('Continuar')",
                "button:has-text('Aceptar')",
                "button:has-text('Cerrar sesión anterior')",
                "button:has-text('Cerrar sesion anterior')",
                "button[data-test='confirm-session']",
            ):
                boton = self._pagina.locator(selector)
                if boton.count() > 0 and boton.first.is_visible():
                    self._llamar(boton.first.click)
                    return True
        except Exception:
            pass
        return False

    def esta_viva(self) -> bool:
        """¿La pestaña del navegador sigue abierta y operativa?"""
        try:
            is_closed = getattr(self._pagina, "is_closed", None)
            return not bool(is_closed()) if callable(is_closed) else True
        except Exception:
            return False

    def navegador_vivo(self) -> bool:
        """¿El proceso del navegador sigue vivo, aunque la pestaña haya muerto?"""
        try:
            navegador = getattr(self._contexto, "browser", None)
            conectado = getattr(navegador, "is_connected", None)
            if callable(conectado):
                return bool(conectado())
        except Exception:
            pass
        return self._puerto_responde()

    def _puerto_responde(self) -> bool:
        """¿Responde el puerto de depuración? (señal de que Chrome sigue vivo)."""
        if not self._puerto_cdp:
            return False
        import urllib.request

        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self._puerto_cdp}/json/version", timeout=2
            ):
                return True
        except Exception:
            return False

    def recuperar_pagina(self) -> bool:
        """Recupera la sesión sin re-login cuando la pestaña murió pero Chrome
        sigue vivo: abre una pestaña nueva en el mismo perfil (las cookies de la
        sesión persisten, así que sigue logueado) y vuelve a `/home`.

        Devuelve `True` sólo si quedó una página operativa y autenticada; nunca
        envía credenciales. Si no se puede, `False` y el llamador re-autentica.
        """
        if self.esta_viva():
            return True
        pagina_nueva = self._abrir_pagina_de_recuperacion()
        if pagina_nueva is None:
            return False
        self._pagina = pagina_nueva
        with contextlib.suppress(Exception):
            self.ocultar_ventana()
        try:
            self._ir(self._spec("path_home"))
        except Exception:
            return False
        return self.sesion_autenticada_aparente(self._spec("path_auth"))

    def _abrir_pagina_de_recuperacion(self) -> Any | None:
        """Una página viva en el navegador aún abierto: reutiliza una pestaña ya
        abierta del contexto, o abre una nueva; si el contexto murió, reconecta
        por CDP al puerto."""
        # 1) El contexto sigue vivo: reutiliza una pestaña viva si la hay (así el
        #    cierra-pop-ups no cierra una pestaña nueva mientras otra sigue viva),
        #    y si no queda ninguna, abre una nueva (mismo perfil: las cookies de la
        #    sesión persisten -> sigue logueado).
        with contextlib.suppress(Exception):
            vivas = [
                p for p in self._contexto.pages if p is not self._pagina and not p.is_closed()
            ]
            if vivas:
                return vivas[0]
        with contextlib.suppress(Exception):
            return self._contexto.new_page()
        # 2) El contexto murió: reconectar por CDP al navegador aún vivo.
        if not self._puerto_cdp:
            return None
        try:
            navegador = self._gestor.chromium.connect_over_cdp(
                f"http://127.0.0.1:{self._puerto_cdp}"
            )
        except Exception:
            return None
        for contexto in navegador.contexts:
            self._contexto = contexto
            with contextlib.suppress(Exception):
                _proteger_contexto(contexto, self.motor)
            vivas = [p for p in contexto.pages if not p.is_closed()]
            if vivas:
                return vivas[0]
            with contextlib.suppress(Exception):
                return contexto.new_page()
        return None

    def sesion_autenticada_aparente(self, path_auth: str = "/autenticacion") -> bool:
        """Comprueba sin navegar si la sesión tibia sigue autenticada."""
        if not self.esta_viva():
            return False
        try:
            actual = self.url_actual().rstrip("/")
            if actual.endswith(path_auth.rstrip("/")):
                return False
        except Exception:
            return False
        self.responder_inactividad()
        try:
            texto = str(self.texto_visible() or "").casefold()
        except Exception:
            return False
        if any(marca in texto for marca in MARCAS_SESION_EXPIRADA):
            return False
        if any(marca in texto for marca in MARCAS_SESION_ABIERTA):
            return False
        return True

    def volver_a_home_spa(self, path_home: str = "/home", timeout_s: float = 4.0) -> bool:
        """Regresa a `/home` por navegación client-side sin recargar la SPA."""
        objetivo = path_home.rstrip("/")
        if self.url_actual().rstrip("/").endswith(objetivo):
            return True

        for selector in (
            "a[href$='/home']",
            "a:has-text('Inicio')",
            "button:has-text('Inicio')",
            "[aria-label*='Inicio' i]",
            "[aria-label*='Volver' i]",
        ):
            try:
                loc = self._pagina.locator(selector)
                if loc.count() > 0 and loc.first.is_visible():
                    self._click_acotado(loc.first, 1_200)
                    limite = time.monotonic() + 2.0
                    while time.monotonic() < limite:
                        if self.url_actual().rstrip("/").endswith(objetivo):
                            return True
                        time.sleep(SONDEO_S)
            except Exception:
                continue

        try:
            go_back = getattr(self._pagina, "go_back", None)
            if callable(go_back):
                go_back(wait_until="domcontentloaded")
                limite = time.monotonic() + min(timeout_s, 2.5)
                while time.monotonic() < limite:
                    if self.url_actual().rstrip("/").endswith(objetivo):
                        return True
                    time.sleep(SONDEO_S)
        except Exception:
            pass
        return self.url_actual().rstrip("/").endswith(objetivo)

    def mantener_viva_en_idle(self) -> bool:
        """Keep-alive periódico en el hilo de Playwright contra el cierre a los 2 min."""
        if not self.sesion_autenticada_aparente(self._spec("path_auth")):
            return False
        try:
            evaluate = getattr(self._pagina, "evaluate", None)
            if callable(evaluate):
                evaluate(
                    "() => window.dispatchEvent(new MouseEvent('mousemove', { bubbles: true }))"
                )
        except Exception:
            return False
        return True

    def cerrar(self) -> None:
        """Cierra el navegador y su perfil."""
        with contextlib.suppress(Exception):
            self._intentar_cerrar_sesion_banco()
        with contextlib.suppress(Exception):
            self._contexto.close()
        with contextlib.suppress(Exception):
            self._gestor.stop()

    def _intentar_cerrar_sesion_banco(self) -> None:
        """Intenta hacer clic en Salir/Cerrar sesión en el portal para evitar sesión zombi."""
        try:
            selector = (
                "a:has-text('Salir'), button:has-text('Salir'), "
                "a:has-text('Cerrar sesión'), button:has-text('Cerrar sesión'), "
                "a:has-text('Cerrar sesion'), button:has-text('Cerrar sesion')"
            )
            btn = self._pagina.locator(selector)
            if btn.count() > 0 and btn.first.is_visible():
                btn.first.click(timeout=1000)
                time.sleep(0.2)
        except Exception:
            pass

    # --- internos ---

    def _ir(self, ruta: str) -> None:
        """Navega a una ruta del portal (URL absoluta)."""
        url = f"{self._base_url}{ruta if ruta.startswith('/') else f'/{ruta}'}"
        self._llamar(self._pagina.goto, url, wait_until="domcontentloaded")

    def _abrir_pestana_movimientos(self, timeout: float = 12.0) -> None:
        """Abre la pestaña "Movimientos" en cuanto aparece (máx. 12 s).

        Si la tabla de movimientos ya está visible en pantalla retorna de
        inmediato sin perder tiempo intentando pulsar pestañas.
        """
        limite = time.monotonic() + timeout
        while time.monotonic() < limite:
            tabla = self._localizar(self._spec("movements_table"))
            try:
                if tabla.count() > 0:
                    obj_tabla = getattr(tabla, "first", tabla)
                    if obj_tabla.is_visible():
                        return
            except Exception:
                pass
            pestana = self._localizar(self._spec("movements_tab"))
            try:
                if pestana.count() > 0:
                    objetivo = getattr(pestana, "first", pestana)
                    if objetivo.is_visible() and self._esta_habilitado(objetivo, 400):
                        self._click_acotado(objetivo, 1_200)
                        return
            except Exception:
                # La pestaña puede no existir en el DOM real: la tabla manda.
                pass
            time.sleep(SONDEO_S)

    def _etiqueta_de(self, tarjeta: Any) -> str:
        """Etiqueta (nombre visible) de una tarjeta de cuenta."""
        try:
            etiqueta = self._localizar(self._spec("account_card_label"), tarjeta)
            if etiqueta.count() > 0:
                objetivo = getattr(etiqueta, "first", etiqueta)
                return " ".join(str(objetivo.inner_text() or "").split())
        except Exception:
            pass
        try:
            texto = str(tarjeta.inner_text() or "")
        except Exception:
            return ""
        return " ".join(texto.splitlines()[0].split()) if texto.splitlines() else ""

    def _localizar(self, spec: LocatorSpec, raiz: Any | None = None) -> Any:
        """Primer localizador que encuentra algo (rol → texto → etiqueta → CSS)."""
        base = raiz if raiz is not None else self._pagina
        candidatos: list[tuple[str, Any]] = []
        if spec.rol and spec.nombre:
            candidatos.append(("rol_nombre", base.get_by_role(spec.rol, name=spec.nombre)))
        if spec.rol and not spec.nombre:
            candidatos.append(("rol", base.get_by_role(spec.rol)))
        if spec.texto:
            candidatos.append(("texto", base.get_by_text(spec.texto, exact=True)))
        if spec.etiqueta:
            candidatos.append(("etiqueta", base.get_by_label(spec.etiqueta)))
        if spec.testid:
            candidatos.append(("testid", base.get_by_test_id(spec.testid)))
        if spec.css:
            candidatos.append(("css", base.locator(spec.css)))
        for estrategia, locator in candidatos:
            total = locator.count()
            if total > 0:
                self.ultima_estrategia = f"{estrategia}(count={total})"
                return locator
        # Ninguno coincidió: se devuelve el **último** candidato (el CSS, que
        # es el más específico) y no el primero. Devolver el primero dejaba
        # cada operación esperando el timeout de Playwright sobre un elemento
        # que no existe, en vez de fallar rápido con un error claro.
        self.ultima_estrategia = f"{candidatos[-1][0] if candidatos else 'body'}(count=0)"
        return candidatos[-1][1] if candidatos else base.locator("body")

    @staticmethod
    def _llamar(accion: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Ejecuta una operación de Playwright y traduce sus fallos."""
        try:
            return accion(*args, **kwargs)
        except BankScrapeError:
            raise
        except Exception as exc:
            raise BankScrapeError(
                CODIGO_PORTAL_NO_DISPONIBLE,
                f"el portal no respondió: {exc}",
            ) from exc
