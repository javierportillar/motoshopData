#!/usr/bin/env python3
"""Captura incremental de ventas nuevas desde MySQL.

En la PC de MotoShop la corren dos tareas: MotoShop_CaptureDia cada 5 min de
07:00 a 17:45 (la registra ``infra/asegurar_captura_dia.ps1`` desde el
auto-pull) y MotoShop_CaptureNewSales cada 2 min de 17:50 a 23:50. Sin la de
día, el respaldo de la nube se quedaba con la foto de la mañana y, si la PC se
apagaba antes de las 17:50, las facturas del día no se veían en ningún lado.

  1. Lee MAX(fecha_documento_ts) desde silver_fact_ventas
  2. Consulta MySQL por facventas + detfventas nuevas
  3. Si hay datos nuevos, los inserta en silver y rebuild gold
  4. Sube a R2 el artefacto chico (lo que lee Render); el gold completo sólo
     si el artefacto no se pudo construir
  5. Refresca API via REFRESH_TOKEN

Si la base MySQL configurada no es la del negocio de ``TENANT``, no hace nada:
así nunca publica las ventas de un negocio con el nombre del otro.

Uso:
    python scripts/capture_new_sales.py
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

import duckdb

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("capture")

TENANT = os.environ.get("TENANT", "motoshop")
DB_PATH = Path(os.environ.get("DUCKDB_PATH", f"out/{TENANT}_gold.duckdb"))

#: Base de SgHermes de cada negocio (``tenants.yaml`` → ``erp.database``).
BASE_POR_TENANT = {"motoshop": "motoshop2024", "masvital": "masvital"}

#: Los egresos se releen completos: basta cada 30 min (y en cada build diario).
MARCA_EGRESOS = Path("out/egresos_ultimo_refresco.txt")
EGRESOS_CADA_MINUTOS = 30


def base_del_tenant_coincide(tenant: str | None = None, base: str | None = None) -> bool:
    """``False`` si ``MYSQL_DATABASE`` es la base de OTRO negocio.

    Mismo valor por defecto que ``pipeline.mysql_source``. Un tenant sin base
    conocida no se bloquea.
    """
    tenant = (tenant if tenant is not None else TENANT).strip().lower()
    if base is None:
        base = os.environ.get("MYSQL_DATABASE", "motoshop2024")
    esperada = BASE_POR_TENANT.get(tenant)
    return esperada is None or base.strip().lower() == esperada


#: Pausas (s) mientras otro proceso tiene tomado el DuckDB (la API lo copia, las
#: evaluaciones de compras lo leen unos segundos).
ESPERAS_ARCHIVO_OCUPADO = (1, 2, 4, 8)


def _abrir_para_escribir(path: Path) -> duckdb.DuckDBPyConnection:
    """Abre el DuckDB para escribir; si está ocupado, reintenta unos segundos."""
    for espera in ESPERAS_ARCHIVO_OCUPADO:
        try:
            return duckdb.connect(str(path))
        except duckdb.IOException as exc:
            logger.info("DuckDB ocupado, reintento en %ss: %s", espera, exc)
            time.sleep(espera)
    return duckdb.connect(str(path))


# ── Heler: comparar timestamps ───────────────────────────────────────────────

def _fetchall_dict(cur, sql, params=None):
    """Ejecuta SQL y devuelve lista de dicts."""
    cur.execute(sql, params or [])
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


# ── Paso 1: detectar nuevas ventas ───────────────────────────────────────────

def _get_max_silver_ts(con: duckdb.DuckDBPyConnection):
    """Devuelve el fecha_documento_ts más alto en silver."""
    row = con.execute(
        "SELECT MAX(fecha_documento_ts) FROM silver_fact_ventas"
    ).fetchone()
    return row[0] if row and row[0] else "2020-01-01 00:00:00"


def _solo_las_que_faltan(con: duckdb.DuckDBPyConnection, headers: list[dict]) -> list[dict]:
    """Quita las facturas que silver ya tiene."""
    if not headers:
        return []
    desde = min(str(h["fecfven"])[:10] for h in headers)
    ya = set(con.execute(
        "SELECT num_documento, cod_clase FROM silver_fact_ventas WHERE business_date >= CAST(? AS DATE)",
        [desde],
    ).fetchall())
    return [h for h in headers if (h["numfven"].strip(), h["codclas"].strip()) not in ya]


def _fetch_new_headers(mysql_cur, since_ts: str) -> list[dict]:
    """Lee las facventas del día de ``since_ts`` en adelante.

    Se relee el día completo: una venta que quedó pendiente entra con la hora
    en que se cobró, anterior a la última capturada, y comparando sólo contra
    ese máximo no llegaría a la nube hasta la carga de la madrugada. Las
    repetidas las quita ``_solo_las_que_faltan``.
    """
    rows = _fetchall_dict(mysql_cur, """
        SELECT
            numfven, codclas, prefven,
            fecfven, nitter, clifven,
            nitvend, venfven, codpag,
            diasfven, subfven, totdct,
            totiva, totipo, retfte,
            retiva, retica, totfven,
            obsfven, estfven, codsuc,
            codemp, codres
        FROM facventas
        WHERE fecfven >= %s
          AND estfven IN ('A', 'B')
          AND fecfven IS NOT NULL
          AND fecfven <= NOW()
        ORDER BY fecfven ASC
    """, [f"{since_ts[:10]} 00:00:00"])
    return rows


def _fetch_new_details(mysql_cur, headers: list[dict]) -> list[dict]:
    """Lee detfventas para las facturas nuevas."""
    if not headers:
        return []
    # Build IN clause
    pairs = [(h["numfven"], h["codclas"]) for h in headers]
    placeholders = ", ".join([f"(%s,%s)" for _ in pairs])
    flat = [v for p in pairs for v in p]
    rows = _fetchall_dict(mysql_cur, f"""
        SELECT
            d.numfven, d.codclas, d.codprod,
            d.nomdet, d.candet, d.valuni,
            d.dctpor, d.dctpes, d.ivapor,
            d.ivapes, d.ipopor, d.ipopes,
            d.totdet, d.cosprod, d.numite,
            d.codbod, d.codcos
        FROM detfventas d
        WHERE (d.numfven, d.codclas) IN ({placeholders})
        ORDER BY d.numfven, d.numite
    """, flat)
    return rows


def _fetch_new_payments(mysql_cur, headers: list[dict]) -> list[dict]:
    """Lee detapago para las facturas nuevas."""
    if not headers:
        return []
    pairs = [(h["numfven"], h["codclas"]) for h in headers]
    placeholders = ", ".join([f"(%s,%s)" for _ in pairs])
    flat = [v for p in pairs for v in p]
    try:
        rows = _fetchall_dict(mysql_cur, f"""
            SELECT
                d.numnum, d.codclas, d.predoc,
                d.numite, d.fecdoc, d.valpag,
                d.valefe, d.despag, d.numpag,
                d.codpag, d.estado
            FROM detapago d
            WHERE (d.numnum, d.codclas) IN ({placeholders})
            ORDER BY d.numnum, d.numite
        """, flat)
        return rows
    except Exception as e:
        logger.warning("No se pudo leer detapago de MySQL: %s", e)
        return []


# ── Paso 2: insertar en silver ──────────────────────────────────────────────

def _insert_headers(con: duckdb.DuckDBPyConnection, rows: list[dict]) -> int:
    """Inserta nuevas facturas en silver_fact_ventas."""
    if not rows:
        return 0
    count = len(rows)
    # Insert en batches de 500
    batch_size = 500
    total = 0
    for i in range(0, count, batch_size):
        batch = []
        for h in rows[i:i + batch_size]:
            try:
                ts = h["fecfven"]
                if hasattr(ts, "strftime"):
                    ts_str = ts.strftime("%Y-%m-%d %H:%M:%S")
                else:
                    ts_str = str(ts)
                batch.append((
                    h["numfven"].strip(), h["codclas"].strip(), h.get("prefven", "").strip(),
                    ts_str, ts_str[:10],
                    h.get("nitter", "").strip(), h.get("clifven", "").strip(),
                    h.get("nitvend", "").strip(), h.get("venfven", "").strip(),
                    h.get("codpag", "").strip(),
                    int(h.get("diasfven", 0) or 0),
                    float(h.get("subfven", 0) or 0),
                    float(h.get("totdct", 0) or 0),
                    float(h.get("totiva", 0) or 0),
                    float(h.get("totiva", 0) or 0) + float(h.get("totipo", 0) or 0),
                    float(h.get("retfte", 0) or 0),
                    float(h.get("retiva", 0) or 0),
                    float(h.get("retica", 0) or 0),
                    float(h.get("totfven", 0) or 0),
                    h.get("obsfven", "").strip(),
                    h.get("estfven", "").strip(),
                    h.get("codsuc", "").strip(),
                    h.get("codemp", "").strip(),
                    None,  # cod_empresa_alt
                    h.get("codres", "").strip(),
                    ts_str[:10],  # ingest_date_silver
                ))
            except (ValueError, TypeError) as e:
                logger.warning("Saltando fila %s: %s", h.get("numfven"), e)
                continue
        if batch:
            con.executemany("""
                INSERT INTO silver_fact_ventas
                    (num_documento, cod_clase, prefijo,
                     fecha_documento_ts, business_date,
                     nit_cliente, nombre_cliente,
                     nit_vendedor, nombre_vendedor,
                     cod_formapago, dias_formapago,
                     subtotal, total_descuentos,
                     total_iva, total_impuesto,
                     retencion_fuente, retencion_iva, retencion_ica,
                     total_factura, observaciones,
                     estado_documento, cod_sucursal,
                     cod_empresa, cod_empresa_alt,
                     cod_resolucion, ingest_date_silver)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, batch)
            total += len(batch)
    return total


def _insert_details(con: duckdb.DuckDBPyConnection, rows: list[dict], headers_date_map: dict) -> int:
    """Inserta nuevo detalle en silver_fact_ventas_detalle."""
    if not rows:
        return 0
    count = len(rows)
    batch_size = 500
    total = 0
    for i in range(0, count, batch_size):
        batch = []
        for d in rows[i:i + batch_size]:
            try:
                key = (d["numfven"].strip(), d["codclas"].strip())
                biz_date = headers_date_map.get(key, "2026-01-01")
                batch.append((
                    d["numfven"].strip(), d["codclas"].strip(), d.get("codprod", "").strip(),
                    d.get("nomdet", "").strip(),
                    float(d.get("candet", 0) or 0),
                    float(d.get("valuni", 0) or 0),
                    float(d.get("dctpor", 0) or 0),
                    float(d.get("dctpes", 0) or 0),
                    float(d.get("ivapor", 0) or 0),
                    float(d.get("ivapes", 0) or 0),
                    float(d.get("ipopor", 0) or 0),
                    float(d.get("ipopes", 0) or 0),
                    float(d.get("totdet", 0) or 0),
                    float(d.get("cosprod", 0) or 0),
                    int(d.get("numite", 0) or 0),
                    d.get("codbod", "").strip(),
                    d.get("codcos", "").strip(),
                    biz_date,
                ))
            except (ValueError, TypeError) as e:
                logger.warning("Saltando detalle %s: %s", d.get("numfven"), e)
                continue
        if batch:
            con.executemany("""
                INSERT INTO silver_fact_ventas_detalle
                    (num_documento, cod_clase, cod_producto,
                     nombre_detalle, cantidad, valor_unitario,
                     descuento_porcentaje, descuento_valor,
                     iva_porcentaje, iva_valor,
                     ipo_porcentaje, ipo_valor,
                     total_detalle, costo_producto,
                     num_item, cod_bodega, cod_centro_costo,
                     business_date)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, batch)
            total += len(batch)
    return total


def _insert_payments(con: duckdb.DuckDBPyConnection, rows: list[dict], headers_date_map: dict) -> int:
    """Inserta nuevos pagos en silver_fact_ventas_pagos."""
    if not rows:
        return 0
    con.execute("""
        CREATE TABLE IF NOT EXISTS silver_fact_ventas_pagos (
            num_documento VARCHAR,
            cod_clase VARCHAR,
            prefijo VARCHAR,
            num_item INTEGER,
            fecha_documento_ts TIMESTAMP,
            business_date DATE,
            cod_formapago VARCHAR,
            valor DOUBLE,
            valor_efectivo DOUBLE,
            referencia VARCHAR,
            descripcion VARCHAR,
            estado VARCHAR
        )
    """)
    batch = []
    for p in rows:
        try:
            num = str(p.get("numnum", "")).strip()
            clas = str(p.get("codclas", "")).strip()
            ts = p.get("fecdoc")
            if hasattr(ts, "strftime"):
                ts_str = ts.strftime("%Y-%m-%d %H:%M:%S")
            else:
                ts_str = str(ts) if ts else None
            b_date = headers_date_map.get((num, clas)) or (ts_str[:10] if ts_str else None)
            batch.append((
                num, clas, str(p.get("predoc", "")).strip(),
                int(p.get("numite", 1) or 1),
                ts_str, b_date,
                str(p.get("codpag", "")).strip(),
                float(p.get("valpag", 0) or 0),
                float(p.get("valefe", 0) or 0),
                str(p.get("numpag", "") or "").strip(),
                str(p.get("despag", "") or "").strip(),
                str(p.get("estado", "B")).strip(),
            ))
        except (ValueError, TypeError):
            continue
    if batch:
        con.executemany("""
            INSERT INTO silver_fact_ventas_pagos
                (num_documento, cod_clase, prefijo, num_item,
                 fecha_documento_ts, business_date, cod_formapago,
                 valor, valor_efectivo, referencia, descripcion, estado)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, batch)
    return len(batch)


# ── Paso 3: Rebuild gold ───────────────────────────────────────────────────

def _rebuild_gold(con: duckdb.DuckDBPyConnection) -> None:
    """Reconstruye gold.mart_ventas_diarias_sku desde silver."""
    from pipeline.gold import mart_ventas_diarias_sku
    mart_ventas_diarias_sku(con)
    logger.info("Gold ventas diarias rebuilt")


# ── Paso 4: Upload + Refresh ────────────────────────────────────────────────

#: Última vez que se subió el historial de corridas.
MARCA_HISTORIAL = Path("out/pipeline_runs_ultima_subida.txt")
HISTORIAL_CADA_MINUTOS = 10


def _publicar_historial(*, subir_ya: bool = False) -> None:
    """Deja el historial al día en esta PC y lo sube a R2 cada 10 min.

    Con ``subir_ya`` (la corrida falló) no espera. Nunca lanza: un corte de
    internet no puede marcar como fallida una captura que salió bien.
    """
    try:
        from pipeline import egresos
        from scripts import upload_duckdb_to_r2 as subida
        from scripts.pipeline_runs_db import preparar_publicacion

        if not subir_ya and not egresos.toca_refrescar(
            MARCA_HISTORIAL, cada_minutos=HISTORIAL_CADA_MINUTOS
        ):
            preparar_publicacion(TENANT)
            return
        s3 = subida.cliente_r2()
        if s3 is None:
            logger.warning("R2 credentials no configuradas, no se sube el historial")
            preparar_publicacion(TENANT)
            return
        subida.subir_historial(s3)
        egresos.marcar_refresco(MARCA_HISTORIAL)
    except Exception as exc:
        logger.warning("No se pudo publicar el historial de corridas: %s", exc)


def _upload_to_r2(run_id: int | None = None) -> None:
    """Sube a R2 el artefacto chico (el gold completo si no se pudo armar).

    Corre cada pocos minutos con la tienda abierta: subir los ~116 MB del gold
    en cada factura saturaba el internet del local. El gold completo lo publica
    el refresh diario (``infra/refresh_v15.ps1``).
    """
    from scripts.upload_duckdb_to_r2 import main as upload_main
    upload_main(solo_artefacto=True, run_id=run_id)


def _refresh_api() -> None:
    """Llama a los endpoints de refresh via token compartido."""
    import urllib.request
    import json

    refresh_token = os.environ.get("REFRESH_TOKEN", "")
    if not refresh_token:
        logger.warning("REFRESH_TOKEN no configurado, saltando refresh API")
        return

    api_base = os.environ.get("API_BASE_URL", "http://localhost:8000")
    headers = {
        "Authorization": f"Bearer {refresh_token}",
        "Content-Type": "application/json",
    }

    for endpoint in ["/api/admin/data/refresh", "/api/admin/pipeline/refresh"]:
        url = f"{api_base}{endpoint}"
        # Render tiene múltiples instancias -> refrescar 3 veces para cubrirlas
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = json.loads(resp.read().decode())
                    logger.info("Refresh %s (attempt %d/3): %s", endpoint, attempt, body.get("status"))
            except Exception as e:
                logger.warning("Refresh %s (attempt %d/3) falló: %s", endpoint, attempt, e)


# ── Main ────────────────────────────────────────────────────────────────────

def main() -> int:
    """Ejecuta captura incremental con tracking en pipeline_runs.duckdb.
    Retorna cantidad de facturas nuevas.
    """
    if not base_del_tenant_coincide():
        logger.error(
            "MYSQL_DATABASE=%s no es la base de %s: no se captura ni se publica nada",
            os.environ.get("MYSQL_DATABASE", ""),
            TENANT,
        )
        return 0

    from scripts.pipeline_runs_db import (
        capture_layer_stats,
        complete_stats_run,
        start_stats_run,
    )

    # ── 0. Iniciar pipeline run ───────────────────────────────────────────
    stats_run_id = None
    try:
        stats_run_id = start_stats_run("capture_new_sales")
        logger.info("Pipeline run #%s started", stats_run_id)
    except Exception as exc:
        logger.warning("Pipeline run init falló: %s — continuando sin tracking", exc)

    count = 0
    egresos_cambiaron = False

    try:
        # ── 1. Conectar DuckDB ───────────────────────────────────────────
        if not DB_PATH.exists():
            logger.warning("DuckDB no encontrado en %s", DB_PATH)
        else:
            con = _abrir_para_escribir(DB_PATH)
            try:
                max_ts = _get_max_silver_ts(con)
                logger.info("Silver max fecha_documento_ts: %s", max_ts)

                # ── 2. Conectar MySQL ─────────────────────────────────────
                from pipeline.mysql_source import get_mysql_connection
                mysql_conn = get_mysql_connection()

                if mysql_conn is None:
                    logger.warning("MySQL no disponible, saltando captura")
                else:
                    headers: list[dict] = []
                    details: list[dict] = []
                    payments: list[dict] = []

                    try:
                        cur = mysql_conn.cursor()

                        # ── 3. Leer facturas nuevas ───────────────────────
                        headers = _fetch_new_headers(
                            cur, str(max_ts) if max_ts else "2020-01-01 00:00:00"
                        )
                        headers = _solo_las_que_faltan(con, headers)
                        if not headers:
                            logger.info("No hay ventas nuevas desde %s", max_ts)
                        else:
                            logger.info("Nuevas facturas encontradas: %d", len(headers))

                            # ── 4. Leer detalle y pagos ───────────────────
                            details = _fetch_new_details(cur, headers)
                            logger.info("Nuevos detalles encontrados: %d", len(details))

                            payments = _fetch_new_payments(cur, headers)
                            logger.info("Nuevos pagos encontrados en detapago: %d", len(payments))

                    finally:
                        mysql_conn.close()

                    # ── 5. Insertar en silver ─────────────────────────────
                    if headers:
                        h_count = _insert_headers(con, headers)
                        logger.info("Insertadas %d facturas en silver_fact_ventas", h_count)

                        # Build header date map for detail insertion
                        header_date_map = {}
                        for h in headers:
                            key = (h["numfven"].strip(), h["codclas"].strip())
                            ts = h["fecfven"]
                            if hasattr(ts, "strftime"):
                                biz = ts.strftime("%Y-%m-%d")
                            else:
                                biz = str(ts)[:10]
                            header_date_map[key] = biz

                        d_count = _insert_details(con, details, header_date_map)
                        logger.info("Insertados %d detalles en silver_fact_ventas_detalle", d_count)

                        p_count = _insert_payments(con, payments, header_date_map)
                        logger.info("Insertados %d pagos en silver_fact_ventas_pagos", p_count)

                        # ── 6. Rebuild gold ───────────────────────────────
                        _rebuild_gold(con)
                        count = len(headers)

                # ── 6b. Comprobantes de egreso (S02) ──────────────────────
                # Se releen completos, así que no en cada ciclo: cada 30 min
                # alcanza para el respaldo (hoy y dos días atrás se leen en
                # vivo de la PC). Nunca lanza.
                from pipeline import egresos

                if egresos.toca_refrescar(MARCA_EGRESOS, cada_minutos=EGRESOS_CADA_MINUTOS):
                    egresos_cambiaron = egresos.refrescar(con)
                    egresos.marcar_refresco(MARCA_EGRESOS)

            finally:
                con.close()

        # ── 7. Completar run (status final local) ─────────────────────────
        if stats_run_id is not None:
            complete_stats_run(stats_run_id, "success", rows_processed=count)

            # Stats capture (solo si hubo datos, DuckDB ya está cerrado)
            if count > 0:
                for layer in ("silver", "gold"):
                    try:
                        capture_layer_stats(stats_run_id, layer, str(DB_PATH))
                    except Exception as exc:
                        logger.warning("Stats capture %s falló: %s", layer, exc)

        # ── 8. Upload gold + Refresh (solo si hay datos nuevos) ────────────
        if count > 0 or egresos_cambiaron:
            import shutil
            for cand_dir in [Path("motoshop-app/api/out"), Path("../motoshop-app/api/out")]:
                if cand_dir.exists():
                    target_file = cand_dir / DB_PATH.name
                    try:
                        shutil.copy2(DB_PATH, target_file)
                        logger.info("DuckDB copiado a %s", target_file)
                    except Exception as e:
                        logger.warning("No se pudo copiar a %s: %s", target_file, e)

            _upload_to_r2(stats_run_id)    # también sube el historial de corridas
            _refresh_api()
        else:
            _publicar_historial()

        return count

    except Exception as exc:
        # Marcar como failed si el run existe y todavía está running
        if stats_run_id is not None:
            try:
                complete_stats_run(
                    stats_run_id, "failed", error_message=f"{type(exc).__name__}: {exc}"
                )
            except Exception:
                pass
            _publicar_historial(subir_ya=True)
        raise


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    try:
        count = main()
        if count > 0:
            print(f"[OK] Capturadas {count} facturas nuevas")
        else:
            print("[OK] Sin datos nuevos")
    except Exception:
        logger.exception("Error fatal en captura incremental")
        print("[ERROR] Ver logs para detalles")
        sys.exit(0)  # No matar la tarea programada, que siga el próximo ciclo
