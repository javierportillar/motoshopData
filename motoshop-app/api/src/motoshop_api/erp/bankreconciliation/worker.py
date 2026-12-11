"""Worker del nodo (S6 · 6.2): corre **un** job de verificación a la vez.

El worker vive **en el proceso del nodo local** (el mismo que la API del
tenant): no hay cola ni broker. Toma el turno de sesión del scraper —el lock
por perfil y el intervalo mínimo de 30 s—, lee los movimientos de la cuenta
del tenant y **reporta** lo que encontró.

Máquina de estados:

    en_cola → ejecutando → (esperando_otp) → resuelto | sin_coincidencia |
                                              ambiguo | fallido

Reglas que no se negocian: **nunca postea un pago** (sólo lee; el operador
confirma en el POS), **ningún fallo deja movimientos parciales** (la ingesta
es posterior al scrape) y **ningún secreto sale de aquí** (al job sólo viaja
el código estable del fallo, nunca el mensaje crudo del portal).
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import os
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from typing import Any

from motoshop_api.erp.bankreconciliation.diagnostico import (
    CorridaDiagnostico,
    obtener_logger_scraper,
    registrar_corrida,
    sanitizar_texto_error,
)
from motoshop_api.erp.bankreconciliation.jobs import (
    EstadoJob,
    VerificationJob,
    VerificationJobStore,
)
from motoshop_api.erp.bankreconciliation.matching import normalizar_nombre
from motoshop_api.erp.bankreconciliation.node_config import (
    CODIGO_PORTAL_NO_DISPONIBLE,
    FIN_DEL_DIA,
    INICIO_DEL_DIA,
    NodeConfig,
)
from motoshop_api.erp.bankreconciliation.schemas import BankMovementIn
from motoshop_api.erp.bankreconciliation.scraper import (
    BankScrapeError,
    BankScraper,
    ScrapedMovement,
    ScrapeResult,
    SessionSlotError,
)
from motoshop_api.erp.bankreconciliation.store import BankStore, get_bank_store
from motoshop_api.erp.bankreconciliation.value_match import (
    Candidato,
    ValueMatch,
    desde_movimiento_raspado,
    match_by_value,
)

#: Variable de entorno con el identificador del nodo (el que corrió el job).
ENV_NODO = "BANK_NODE_ID"

#: Límites de las columnas de `app_bank_movements` (los mismos que el
#: sincronizador `scripts/bank_sync.py`): el texto que exceda el límite de la
#: base se recorta aquí.
LIMITE_DESCRIPCION = 255
LIMITE_REFERENCIA = 64
LIMITE_PAGADOR = 128
LIMITE_CUENTA = 64

#: Un solo reintento cuando el portal no responde: el segundo intento casi
#: siempre entra (medido en produccion) y el operador no tiene que volver a
#: apretar el boton. El reintento espera el turno de sesion del nodo.
REINTENTOS_PORTAL = 1
ESPERA_REINTENTO_SEG = 35.0
#: Pausa mínima tras un fallo del portal cuando el intento fallido ya consumió
#: el intervalo mínimo entre corridas (evita dormir 35 s extras innecesarios).
ESPERA_MINIMA_REINTENTO_SEG = 3.0
CODIGO_ERROR_INTERNO = "error_interno_scraper"

#: Intentos de turno de sesión cuando hay ejecución concurrente o intervalo mínimo:
#: da tiempo a que la corrida previa termine o se cumpla el intervalo de seguridad
#: sin abortar la verificación del operador en el POS / móvil.
REINTENTOS_TURNO_SESION = 4
ESPERA_TURNO_SESION_SEG = 8.0


def _calcular_espera_reintento(traza: Any) -> float:
    """Descuenta el tiempo ya consumido por el intento fallido para no dormir 35 s de más."""
    duracion_ms = traza.get("duracion_total_ms") if isinstance(traza, dict) else 0
    transcurrido_s = max(0.0, float(duracion_ms or 0) / 1000.0)
    if transcurrido_s <= 0.0:
        return ESPERA_REINTENTO_SEG
    return max(ESPERA_MINIMA_REINTENTO_SEG, ESPERA_REINTENTO_SEG - transcurrido_s)


def _pedir_codigo_en_consola(prompt: str) -> str:
    """Pide el código de un solo uso **en la consola del nodo**.

    El código no se guarda en disco, no va en el log y no viaja en el
    resultado del job: sólo de la terminal al formulario del navegador.
    """
    return input(prompt)


def _estado_del_job(coincidencia: ValueMatch) -> EstadoJob:
    """El veredicto del matching, expresado en estados del job.

    - 0 candidatos ⇒ `sin_coincidencia`;
    - 1 candidato ⇒ `resuelto`;
    - 2 o más ⇒ `ambiguo`: el worker **no elige** (la elección es del
      operador en el POS).

    La regla (qué es un candidato) no vive aquí: vive en
    `value_match.match_by_value`, que es la **misma** que usa el endpoint de
    candidatos.
    """
    if not coincidencia.candidatos:
        return EstadoJob.SIN_COINCIDENCIA
    if coincidencia.ambiguo:
        return EstadoJob.AMBIGUO
    return EstadoJob.RESUELTO


#: NIT comodin de "consumidor final": no identifica a ningun cliente.
NIT_COMODIN = "222222222"


def _candidato_con_senales(
    candidato: Candidato,
    modo: str,
    solicitud: dict[str, Any],
    datos_factura: dict[str, str],
) -> dict[str, Any]:
    """Candidato en JSON con los datos del cliente y la senal del nombre."""
    datos: dict[str, Any] = _candidato_json(candidato)
    if modo == "pago":
        if solicitud.get("nitter"):
            datos["nitter"] = str(solicitud["nitter"])
        if solicitud.get("nombre_esperado"):
            datos["cliente_nombre"] = str(solicitud["nombre_esperado"])
    else:
        if datos_factura.get("nitter"):
            datos["nitter"] = datos_factura["nitter"]
        if datos_factura.get("cliente_nombre"):
            datos["cliente_nombre"] = datos_factura["cliente_nombre"]
    # El NIT comodin del consumidor final no identifica a nadie: mostrarlo en
    # el chulo del POS es peor que no mostrarlo (el operador lo lee como si
    # fuera el NIT del cliente).
    nit = str(datos.get("nitter") or "").strip()
    if nit == NIT_COMODIN or normalizar_nombre(str(datos.get("cliente_nombre") or "")) == (
        "CONSUMIDOR FINAL"
    ):
        datos.pop("nitter", None)
        # Etiqueta estable para el chulo: el operador lee "Cliente: CONSUMIDOR
        # FINAL" en vez de un nombre recortado del catalogo legacy.
        datos["cliente_nombre"] = "CONSUMIDOR FINAL"
    esperado = solicitud.get("nombre_esperado")
    if esperado:
        # Senal, no decision: con dos importes iguales el job sigue ambiguo.
        datos["coincide_nombre"] = normalizar_nombre(esperado) in normalizar_nombre(
            candidato.pagador_nombre
        )
    return datos


def _candidato_json(candidato: Candidato) -> dict[str, str]:
    """Candidato → JSON del resultado del job (el front lo usa para el prellenado)."""
    return {
        "id": candidato.id,
        "valor": str(candidato.valor),
        "pagador_nombre": candidato.pagador_nombre,
        "referencia": candidato.referencia,
        "fecha": candidato.fecha.isoformat(),
    }


def _variantes_numfven(factura_id: str) -> list[str]:
    """Formas en que la factura puede estar escrita en `facventas.numfven`.

    El POS manda `FVP-3600` y el catalogo legacy guarda `3600`: se prueba tal
    cual y sin el prefijo alfabetico. Nunca se inventa un numero.
    """
    limpio = factura_id.strip()
    solo_digitos = "".join(ch for ch in limpio if ch.isdigit())
    variantes = [limpio]
    if solo_digitos and solo_digitos != limpio:
        variantes.append(solo_digitos)
    return variantes


def _factura_erp(factura_id: str) -> dict[str, str] | None:
    """NIT y nombre del cliente de la factura, desde el ERP.

    El NIT **no** viene del banco: en los pagos por QR la referencia es el
    mismo convenio para todos los movimientos, asi que derivarlo de ahi daria
    un NIT falso.

    Lee `facventas` y su `terceros`: es una lectura, no escribe nada. El SQL va
    sin prefijo de base a proposito: las tablas viven en la base del tenant
    (`MYSQL_DATABASE`) y `db/tables.py` fija el esquema de MotoShop.
    """
    from sqlalchemy import text

    from motoshop_api.db.engine import get_engine

    consulta = text(
        "SELECT f.nitter AS nitter, t.nomter AS nomter, "
        "t.razsoc AS razsoc, t.nomcom AS nomcom "
        "FROM facventas f LEFT JOIN terceros t ON f.nitter = t.nitter "
        "WHERE f.numfven = :numfven LIMIT 1"
    )
    with get_engine().connect() as conexion:
        for numfven in _variantes_numfven(factura_id):
            fila = conexion.execute(consulta, {"numfven": numfven}).mappings().first()
            if fila:
                break
        else:
            return None
    nitter = "".join((fila["nitter"] or "").split())
    # El catalogo legacy tiene espacios dobles ("CONSUMIDOR  FINAL"): se colapsan.
    nombre = ""
    for columna in ("razsoc", "nomcom", "nomter"):
        nombre = " ".join((fila[columna] or "").split())
        if nombre:
            break
    return {"nitter": nitter, "cliente_nombre": nombre}


def _a_ingesta(movimiento: ScrapedMovement) -> BankMovementIn:
    """Movimiento del portal → fila de entrada de la ingesta.

    `referencia_norm` es la referencia ya saneada (sin el sufijo `" null"`):
    la normalización sin ceros a la izquierda es del matching (S7/S9).
    """
    return BankMovementIn(
        id_externo=movimiento.id_externo,
        fecha_movimiento=movimiento.fecha,
        valor=movimiento.valor,
        descripcion=movimiento.descripcion[:LIMITE_DESCRIPCION],
        referencia=movimiento.referencia[:LIMITE_REFERENCIA],
        referencia_norm=movimiento.referencia[:LIMITE_REFERENCIA],
        pagador_nombre=movimiento.pagador_nombre[:LIMITE_PAGADOR],
        cuenta_origen=movimiento.cuenta_origen[:LIMITE_CUENTA],
    )


#: Última lectura del portal por tenant, **a nivel de proceso**.
#:
#: El despachador crea un worker nuevo por job (`router.get_despachador`), así
#: que un cache de instancia nacía vacío en cada verificación y nunca acertaba.
_CACHE_SCRAPE: dict[str, tuple[datetime.datetime, ScrapeResult]] = {}
_CACHE_LOCK = threading.Lock()


def olvidar_cache_scrape() -> None:
    """Vacía el cache de lecturas del proceso (tests y diagnóstico)."""
    with _CACHE_LOCK:
        _CACHE_SCRAPE.clear()


def _ttl_cache_scrape() -> int:
    """Segundos que se reutiliza la última lectura del portal (0 = nunca).

    ``BANK_SCRAPE_CACHE_TTL`` (por defecto 90). Verificar varias ventas seguidas
    no necesita volver a bajar los movimientos del día.
    """
    bruto = os.environ.get("BANK_SCRAPE_CACHE_TTL", "").strip()
    if not bruto.isdigit():
        return 90
    return int(bruto)


class BankVerificationWorker:
    """Corre un job de verificación en el nodo local.

    Args:
        jobs: store de jobs (escribe el estado en cada transición).
        config: configuración del nodo (tenant, ventana, perfil).
        store: store de movimientos (destino de la ingesta). Por defecto, el
            de producción.
        scraper_factory: fábrica del scraper. Recibe la función que pide el
            código de un solo uso (para poder marcar `esperando_otp` antes de
            la pregunta) y devuelve el scraper. Por defecto, el `BankScraper`
            de producción.
        session_factory: sesión del portal (sólo si no hay `scraper_factory`).
        vault: bóveda de credenciales del tenant.
        nodo: identificador del nodo. Por defecto, `BANK_NODE_ID` o el tenant.
        pedir_codigo: cómo se pide el código OTP (por defecto, `input()` en
            la consola del nodo).
        reloj: reloj inyectable (las pruebas lo fijan).
        logger: logger del nodo.
    """

    def __init__(
        self,
        *,
        jobs: VerificationJobStore,
        config: NodeConfig,
        store: BankStore | None = None,
        scraper_factory: Callable[[Callable[[str], str]], Any] | None = None,
        session_factory: Callable[[NodeConfig], Any] | None = None,
        vault: Any | None = None,
        nodo: str | None = None,
        pedir_codigo: Callable[[str], str] | None = None,
        reloj: Callable[[], datetime.datetime] | None = None,
        esperar: Callable[[float], None] | None = None,
        facturas: Callable[[str], Mapping[str, str] | None] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._jobs = jobs
        self._config = config
        self._store = store if store is not None else get_bank_store()
        self._session_factory = session_factory
        self._vault = vault
        self._reloj = reloj or (lambda: datetime.datetime.now())
        self._esperar = esperar or time.sleep
        self._facturas = facturas or _factura_erp
        self._log = logger or obtener_logger_scraper(__name__)
        self._nodo = nodo or os.environ.get(ENV_NODO) or config.tenant
        self._pedir_codigo = pedir_codigo or _pedir_codigo_en_consola
        self._job_actual: VerificationJob | None = None
        fabrica = scraper_factory or self._scraper_por_defecto
        self._scraper = fabrica(self._preguntar_otp)

    # --- API pública ---

    def run_once(self, job: VerificationJob) -> None:
        """Ejecuta un job de punta a punta: raspa, ingiere y clasifica.

        Nunca propaga el fallo del portal: el job queda `fallido` con el
        código estable del error, que es lo que el front muestra.

        Args:
            job: job a ejecutar (debe estar en `en_cola`).
        """
        self._job_actual = job
        # Claim atómico `en_cola → ejecutando`: el despacho levanta un hilo
        # por petición y el doble clic llega con dos hilos para el mismo job.
        # El que pierde el claim muere acá sin tocar estados: si marcara
        # `fallido`, enmascararía el resultado del hilo que sí está raspando.
        if not self._jobs.reclamar_ejecucion(job.tenant, job.job_id, nodo=self._nodo):
            return
        try:
            resultado = None
            cached_item = self._resultado_en_cache(job)
            if cached_item is not None:
                leido_en, cached = cached_item
                # Comprobar primero en caché: si el movimiento ya fue capturado en
                # los últimos segundos, resolvemos instantáneamente sin esperar al portal.
                coincidencia_cache = match_by_value(
                    job.valor,
                    [
                        desde_movimiento_raspado(movimiento, cached.tenant)
                        for movimiento in cached.movimientos
                    ],
                    cached.ventana,
                )
                if coincidencia_cache.candidatos:
                    resultado = cached
                else:
                    # El valor no está en la lectura previa. ¿Podemos raspar el portal ahora?
                    # Si el scrape anterior fue hace menos del intervalo mínimo de seguridad (30 s),
                    # abrir el navegador de inmediato provocaría SessionSlotError o colisión de
                    # sesión activa en Bancolombia. En ese caso, la lectura recién capturada
                    # hace segundos es la foto fiel del banco y evitamos trabar la pantalla.
                    segundos_desde_scrape = (self._reloj() - leido_en).total_seconds()
                    config = self._config_de(job)
                    if 0 <= segundos_desde_scrape < config.min_interval_seconds:
                        resultado = cached

            diagnostico_corrida: dict[str, Any] | None = None
            intentos_previos: list[dict[str, Any]] = []
            if resultado is not None:
                diagnostico_corrida = {
                    "job_id": job.job_id,
                    "tenant": job.tenant,
                    "iniciado_en": self._reloj().isoformat(),
                    "estado": "ok_cache",
                    "paso_final": "movimientos_recientes",
                    "duracion_total_ms": 0,
                    "pasos": [{"paso": "cache_scrape", "duracion_ms": 0, "estado": "ok"}],
                    "movimientos_leidos": len(resultado.movimientos),
                    "paginas_leidas": resultado.paginas,
                }
            else:
                resultado = self._raspar(job, intentos_previos=intentos_previos)
                self._recordar_scrape(job.tenant, resultado)
                traza = getattr(self._scraper, "ultima_traza", None)
                if isinstance(traza, dict):
                    diagnostico_corrida = {**traza, "job_id": job.job_id}
                else:
                    diagnostico_corrida = CorridaDiagnostico(
                        tenant=job.tenant, job_id=job.job_id
                    ).finalizar(
                        estado="ok",
                        movimientos_leidos=len(resultado.movimientos),
                        paginas_leidas=resultado.paginas,
                    )
                if intentos_previos:
                    diagnostico_corrida["intentos_previos"] = list(intentos_previos)
            registrar_corrida(job.tenant, diagnostico_corrida)
        except BankScrapeError as exc:
            # Sólo el código estable + traza estructural sin secretos.
            traza = getattr(self._scraper, "ultima_traza", None)
            if isinstance(traza, dict):
                diagnostico_fallo = {**traza, "job_id": job.job_id}
            else:
                causa = exc.__cause__ or exc
                diagnostico_fallo = {
                    "job_id": job.job_id,
                    "tenant": job.tenant,
                    "iniciado_en": self._reloj().isoformat(),
                    "estado": "fallido",
                    "paso_final": "desconocido",
                    "duracion_total_ms": 0,
                    "pasos": [],
                    "error_codigo": exc.codigo,
                    "error_tipo": type(causa).__name__,
                    "error_detalle": sanitizar_texto_error(str(exc)),
                }
            if intentos_previos:
                diagnostico_fallo["intentos_previos"] = list(intentos_previos)
            registrar_corrida(job.tenant, diagnostico_fallo)
            self._log.warning(
                "Job de verificación fallido %s: codigo=%s paso=%s tipo=%s total=%s ms detalle=%s",
                job.job_id,
                exc.codigo,
                diagnostico_fallo.get("paso_final"),
                diagnostico_fallo.get("error_tipo"),
                diagnostico_fallo.get("duracion_total_ms"),
                diagnostico_fallo.get("error_detalle"),
            )
            if os.environ.get("BANK_LOG_CAUSA", "").strip() == "1":
                self._log.warning(
                    "Traza completa del fallo %s:\n%s", job.job_id, traceback.format_exc()
                )
            self._actualizar(
                job,
                EstadoJob.FALLIDO,
                resultado={"diagnostico": diagnostico_fallo},
                error_codigo=exc.codigo,
            )
            return
        except SessionSlotError as exc:
            # Otra corrida en curso o intervalo mínimo: el nodo no entra.
            diagnostico_slot = {
                "job_id": job.job_id,
                "tenant": job.tenant,
                "iniciado_en": self._reloj().isoformat(),
                "estado": "fallido",
                "paso_final": "turno_sesion",
                "duracion_total_ms": 0,
                "pasos": [],
                "error_codigo": exc.motivo,
                "error_tipo": "SessionSlotError",
                "error_detalle": sanitizar_texto_error(str(exc)),
            }
            registrar_corrida(job.tenant, diagnostico_slot)
            self._log.warning("Job de verificación sin turno de sesión %s: %s", job.job_id, exc.motivo)
            self._actualizar(
                job,
                EstadoJob.FALLIDO,
                resultado={"diagnostico": diagnostico_slot},
                error_codigo=exc.motivo,
            )
            return
        except Exception as exc:  # noqa: BLE001 - un fallo inesperado no debe dejar el job ejecutando
            self._fallar_por_error_inesperado(job, exc, paso_final="scraper")
            return
        finally:
            self._job_actual = None

        # La ingesta ocurre DESPUÉS del scrape completo: un fallo del portal
        # deja cero movimientos (nada de filas parciales).
        try:
            self._ingerir(resultado)
            self._jobs.update_job(
                job.tenant,
                job.job_id,
                EstadoJob.EJECUTANDO,
                resultado={"progreso": {"paso": "buscando_el_pago", "pct": 95}},
            )
            coincidencia = match_by_value(
                job.valor,
                [
                    desde_movimiento_raspado(movimiento, resultado.tenant)
                    for movimiento in resultado.movimientos
                ],
                resultado.ventana,
            )
            self._actualizar(
                job,
                _estado_del_job(coincidencia),
                resultado=self._resultado_json(
                    job, resultado, coincidencia, diagnostico=diagnostico_corrida
                ),
            )
        except Exception as exc:  # noqa: BLE001 - persiste un fallo visible incluso tras leer el portal
            self._fallar_por_error_inesperado(
                job, exc, paso_final="ingesta_o_clasificacion"
            )

    # --- implementación ---

    def _raspar(
        self,
        job: VerificationJob,
        *,
        intentos_previos: list[dict[str, Any]] | None = None,
    ) -> ScrapeResult:
        """Raspa con reintentos para turno de sesión y fallos transitorios del portal.

        El portal detras de Imperva corta un click con timeout de 30 s cada
        tanto (medido: 3 de 11 corridas en el nodo). El segundo intento entra,
        asi que se reintenta una vez: el operador no tiene que volver a
        apretar el boton.

        Si hay una consulta concurrente o estamos dentro del intervalo de
        seguridad (30 s), espera su turno publicando 'esperando_turno' antes de
        reintentar tomar el slot del navegador, evitando abortar por colisión.
        """
        config = self._config_de(job)

        def progreso(paso: str, pct: int) -> None:
            """Escribe la etapa en `resultado_json` para que el front la muestre."""
            self._jobs.update_job(
                job.tenant,
                job.job_id,
                EstadoJob.EJECUTANDO,
                resultado={"progreso": {"paso": paso, "pct": pct}},
            )

        intento_portal = 0
        intento_slot = 0
        while True:
            try:
                return self._scraper.scrape(config, on_progress=progreso)
            except SessionSlotError as exc:
                reintentable_slot = (
                    exc.motivo in ("ejecucion_concurrente", "intervalo_minimo")
                    and intento_slot < REINTENTOS_TURNO_SESION
                    and self._hay_tiempo_para_reintentar(job, ESPERA_TURNO_SESION_SEG)
                )
                if not reintentable_slot:
                    raise
                intento_slot += 1
                progreso("esperando_turno", 15)
                self._log.info(
                    "Esperando turno seguro de sesion en el banco (%s, job %s); reintento %d/%d en %.0f s",
                    exc.motivo,
                    job.job_id,
                    intento_slot,
                    REINTENTOS_TURNO_SESION,
                    ESPERA_TURNO_SESION_SEG,
                )
                self._esperar(ESPERA_TURNO_SESION_SEG)
            except BankScrapeError as exc:
                intento_portal += 1
                traza_intento = getattr(self._scraper, "ultima_traza", None)
                espera = _calcular_espera_reintento(traza_intento)
                # `reintento_seguro=False`: el banco ya recibió un login en este
                # job y no quedó sesión autenticada que reutilizar. Repetir
                # sería OTRO login, que es lo que dispara su enfriamiento.
                reintento_seguro = bool(getattr(exc, "reintento_seguro", True))
                reintentable = (
                    exc.codigo == CODIGO_PORTAL_NO_DISPONIBLE
                    and reintento_seguro
                    and intento_portal <= REINTENTOS_PORTAL
                    and self._hay_tiempo_para_reintentar(job, espera)
                )
                if not reintentable:
                    if exc.codigo == CODIGO_PORTAL_NO_DISPONIBLE and not reintento_seguro:
                        self._log.info(
                            "Job %s: no se reintenta; ya se enviaron credenciales y no hay "
                            "sesión autenticada que reutilizar",
                            job.job_id,
                        )
                    raise
                if isinstance(traza_intento, dict):
                    registro_reintento = {
                        **traza_intento,
                        "job_id": job.job_id,
                        "estado": "reintentado",
                    }
                    registrar_corrida(job.tenant, registro_reintento)
                else:
                    causa = exc.__cause__ or exc
                    registro_reintento = {
                        "job_id": job.job_id,
                        "tenant": job.tenant,
                        "iniciado_en": self._reloj().isoformat(),
                        "estado": "reintentado",
                        "paso_final": "desconocido",
                        "duracion_total_ms": 0,
                        "pasos": [],
                        "error_codigo": exc.codigo,
                        "error_tipo": type(causa).__name__,
                        "error_detalle": sanitizar_texto_error(str(exc)),
                    }
                if intentos_previos is not None:
                    intentos_previos.append(registro_reintento)
                progreso("reintentando_portal", 15)
                self._log.warning(
                    "El portal no respondio (job %s, paso=%s); reintento %d/%d en %.0f s",
                    job.job_id,
                    registro_reintento.get("paso_final", "desconocido"),
                    intento_portal,
                    REINTENTOS_PORTAL,
                    espera,
                )
                self._esperar(espera)

    def _resultado_en_cache(self, job: VerificationJob) -> tuple[datetime.datetime, ScrapeResult] | None:
        """Reutiliza la última lectura si es reciente y de la misma ventana.

        Verificar varias ventas seguidas repite el mismo scrape: los
        movimientos del día no cambian en 90 segundos. Sin esto, cada venta
        paga el portal completo (login + navegación + tabla).
        """
        ttl = _ttl_cache_scrape()
        if ttl <= 0:
            return None
        with _CACHE_LOCK:
            guardado = _CACHE_SCRAPE.get(job.tenant)
        if guardado is None:
            return None
        leido_en, resultado = guardado
        if (self._reloj() - leido_en).total_seconds() > ttl:
            return None
        config = self._config_de(job)
        if (resultado.ventana[0], resultado.ventana[1]) != (
            config.window_start,
            config.window_end,
        ):
            return None
        self._jobs.update_job(
            job.tenant,
            job.job_id,
            EstadoJob.EJECUTANDO,
            resultado={"progreso": {"paso": "movimientos_recientes", "pct": 90}},
        )
        return leido_en, resultado

    def _recordar_scrape(self, tenant: str, resultado: ScrapeResult) -> None:
        with _CACHE_LOCK:
            _CACHE_SCRAPE[tenant] = (self._reloj(), resultado)

    def _config_de(self, job: VerificationJob) -> NodeConfig:
        """Configuración del nodo con la ventana del job, si el job pide una.

        Sin `fecha` en la solicitud se usa la ventana del nodo (el día en
        curso): el comportamiento histórico no cambia. Con `fecha` la ventana
        pasa a ser ese día completo **para este job**, sin tocar la config del
        proceso ni la de los demás jobs: dos verificaciones simultáneas de días
        distintos no se pisan.

        Una `fecha` ilegible no tumba el job: se cae a la ventana del nodo, que
        es lo que el operador hubiera obtenido sin pedir nada.
        """
        bruto = (job.solicitud or {}).get("fecha")
        if not bruto:
            return self._config
        try:
            dia = datetime.date.fromisoformat(str(bruto))
        except ValueError:
            self._log.warning(
                "Fecha de ventana ilegible en el job %s: se usa la del nodo", job.job_id
            )
            return self._config
        return dataclasses.replace(
            self._config,
            window_start=datetime.datetime.combine(dia, INICIO_DEL_DIA),
            window_end=datetime.datetime.combine(dia, FIN_DEL_DIA),
        )

    def _hay_tiempo_para_reintentar(
        self, job: VerificationJob, segundos: float = ESPERA_REINTENTO_SEG
    ) -> bool:
        """True si el job sigue vivo despues de esperar el intervalo."""
        expira = getattr(job, "expira_en", None)
        if expira is None:
            return True
        return self._reloj() + datetime.timedelta(seconds=segundos) < expira
    def _scraper_por_defecto(self, pedir_codigo: Callable[[str], str]) -> Any:
        """Scraper de producción (Playwright) con la pregunta del OTP marcada."""
        return BankScraper(
            session_factory=self._session_factory,
            vault=self._vault,
            pedir_codigo=pedir_codigo,
            reloj=self._reloj,
        )

    def _preguntar_otp(self, prompt: str) -> str:
        """Marca `esperando_otp` y pide el código en la consola del nodo."""
        job = self._job_actual
        if job is not None:
            self._actualizar(job, EstadoJob.ESPERANDO_OTP)
        return self._pedir_codigo(prompt)

    def _actualizar(
        self,
        job: VerificationJob,
        estado: EstadoJob,
        resultado: dict[str, Any] | None = None,
        error_codigo: str | None = None,
    ) -> None:
        self._jobs.update_job(
            job.tenant,
            job.job_id,
            estado,
            resultado=resultado,
            error_codigo=error_codigo,
            # El nodo que corre el job queda en la fila (columna `nodo`).
            nodo=self._nodo,
        )

    def _fallar_por_error_inesperado(
        self, job: VerificationJob, exc: Exception, *, paso_final: str
    ) -> None:
        """Cierra fallos internos con un código estable y diagnóstico saneado."""
        causa = exc.__cause__ or exc
        diagnostico = {
            "job_id": job.job_id,
            "tenant": job.tenant,
            "iniciado_en": self._reloj().isoformat(),
            "estado": "fallido",
            "paso_final": paso_final,
            "duracion_total_ms": 0,
            "pasos": [],
            "error_codigo": CODIGO_ERROR_INTERNO,
            "error_tipo": type(causa).__name__,
            "error_detalle": sanitizar_texto_error(str(exc)),
        }
        try:
            registrar_corrida(job.tenant, diagnostico)
        except Exception as error_registro:  # noqa: BLE001 - no ocultar el fallo principal
            self._log.error(
                "No se pudo registrar diagnóstico del job %s (%s)",
                job.job_id,
                type(error_registro).__name__,
            )
        self._log.error(
            "Error inesperado en job %s: codigo=%s paso=%s tipo=%s detalle=%s",
            job.job_id,
            CODIGO_ERROR_INTERNO,
            paso_final,
            diagnostico["error_tipo"],
            diagnostico["error_detalle"],
        )
        try:
            self._actualizar(
                job,
                EstadoJob.FALLIDO,
                resultado={"diagnostico": diagnostico},
                error_codigo=CODIGO_ERROR_INTERNO,
            )
        except Exception as error_actualizacion:  # noqa: BLE001 - la base puede estar inaccesible
            self._log.error(
                "No se pudo persistir el fallo del job %s (%s)",
                job.job_id,
                type(error_actualizacion).__name__,
            )

    def _ingerir(self, resultado: ScrapeResult) -> None:
        """Ingesta idempotente de los movimientos leídos."""
        movimientos = [_a_ingesta(movimiento) for movimiento in resultado.movimientos]
        if not movimientos:
            return
        self._store.upsert_movements(resultado.tenant, resultado.tenant, movimientos)

    def _resultado_json(
        self,
        job: VerificationJob,
        resultado: ScrapeResult,
        coincidencia: ValueMatch,
        *,
        diagnostico: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Lo que se persiste en `resultado_json`: ventana, nodo e ingesta.

        El resultado sirve a los dos modos del contrato:

        - **factura**: al candidato se le suman `nitter` y `cliente_nombre` de
          la factura del ERP (es el modo histórico).
        - **pago**: no hay factura; se devuelven los `nitter`/`cliente_nombre`
          que mandó el POS (si los mandó) y el pagador que publicó el banco.

        `nombre_esperado` agrega una **señal** por candidato
        (`coincide_nombre`), nunca una decisión: con dos importes iguales el
        job sigue siendo `ambiguo` aunque uno de los nombres coincida.
        """
        inicio, fin = resultado.ventana
        solicitud = job.solicitud or {}
        modo = solicitud.get("modo", "factura")
        datos_factura: dict[str, str] = {}
        if modo == "factura" and job.factura_id:
            datos_factura = self._datos_factura(job.factura_id)

        detalle = [
            _candidato_con_senales(candidato, modo, solicitud, datos_factura)
            for candidato in coincidencia.candidatos
        ]
        # Orden estable: primero los que coinciden por nombre. Es presentación:
        # la decisión sale del conteo de candidatos, no de este orden.
        detalle.sort(key=lambda item: not item.get("coincide_nombre", False))

        candidato_json = detalle[0] if len(detalle) == 1 else None
        payload: dict[str, Any] = {
            "progreso": {"paso": "listo", "pct": 100},
            "ventana": {"desde": inicio.isoformat(), "hasta": fin.isoformat()},
            "nodo": self._nodo,
            "ingesta_at": resultado.leido_en.isoformat(),
            "cuenta": resultado.cuenta,
            "paginas": resultado.paginas,
            "movimientos": len(resultado.movimientos),
            "candidatos": len(coincidencia.candidatos),
            "candidato": candidato_json,
        }
        if len(detalle) > 1:
            # Sólo cuando es ambiguo: la lista completa para que el operador
            # elija. `candidatos` (el número) se conserva como estaba.
            payload["candidatos_detalle"] = detalle
        if diagnostico is not None:
            payload["diagnostico"] = diagnostico
        return payload

    def _datos_factura(self, factura_id: str) -> dict[str, str]:
        """Datos del cliente de la factura; si el ERP falla, el job no se cae."""
        try:
            return dict(self._facturas(factura_id) or {})
        except Exception:  # noqa: BLE001 - el resultado del banco vale por si solo
            self._log.warning("No pude leer la factura %s para el resultado del job", factura_id)
            return {}

