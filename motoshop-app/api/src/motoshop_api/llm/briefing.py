"""BriefingGenerator — genera briefing diario narrativo desde DuckDB.

Flujo:
1. build_context() → consulta DuckDB y arma dict < 4K tokens
2. generate() → envía contexto al LLM, parsea respuesta, valida contra alucinaciones
"""

from __future__ import annotations

import logging
import re
from contextlib import suppress
from datetime import UTC, date, timedelta
from pathlib import Path

import duckdb

from motoshop_api.llm.briefing_stock import consultar_stock, texto_stock
from motoshop_api.metrics.repo_duckdb import net_sales_headers_sql

logger = logging.getLogger(__name__)

# ── Prompt template ────────────────────────────────────────────────────────

BRIEFING_SYSTEM_TEMPLATE = """Sos un asistente que prepara para la gerencia de
{company_name} un briefing diario corto y útil.

Reglas:
- Tono colombiano natural, directo, sin emojis cursis ni saludos protocolares largos
- Máximo 8 oraciones
- Usás SOLO las cifras del CONTEXTO. Si una cifra no está, no la inventés
- Empezá con "Buen día, gerente." y enseguida indicá la fecha del briefing
- Usá el campo "fecha" del contexto; por ejemplo: "Briefing del 10 de junio de 2026."
- Los valores monetarios se expresan en pesos colombianos (COP)
- Del stock decí sólo cuántos productos que se venden están agotados y cuántos por agotarse;
  la lista detallada va debajo del briefing, no la anuncies ni nombres productos agotados
- Si no hay datos para un rubro (ej: no hay dormidos recuperados), simplemente no lo mencionés
- No uses formato markdown, solo texto plano"""

BRIEFING_PROMPT = """CONTEXTO (datos reales del día de hoy y comparativas).
El campo "fecha" es la fecha del briefing y DEBE aparecer al inicio:

{context_json}

Generá el briefing en español colombiano."""


class BriefingGenerator:
    """Genera briefing diario para el gerente vía LLM."""

    def __init__(
        self,
        duckdb_path: str | None = None,
        tenant: str = "motoshop",
        company_name: str | None = None,
    ):
        from motoshop_api.metrics.repo_duckdb import (
            _bootstrap_duckdb_from_r2,
            _make_db_path,
            _open_connection,
        )

        path = Path(duckdb_path) if duckdb_path else _make_db_path(tenant)
        _bootstrap_duckdb_from_r2(path, tenant)
        self._con = _open_connection(path, f"briefing:{tenant}:{path}")
        self._company_name = company_name or ("MotoShop" if tenant == "motoshop" else tenant)
        #: Agotados y por agotarse, listo para enviar. Lo llena build_context();
        #: None si no se pudo calcular.
        self.detalle_stock: str | None = None

    def _ventas_netas_sql(self) -> str:
        """Una fila por factura válida, con la misma regla del tablero."""
        devoluciones = self._con.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_name = 'silver_fact_ventas_devoluciones'"
        ).fetchone()
        return net_sales_headers_sql(devoluciones is not None)

    def _ventas_del_dia(self, dia: date) -> tuple[float, int]:
        """Total vendido y número de facturas.

        No sale de ``gold_mart_ventas_diarias_sku``: va por producto, y sumar
        sus ``num_facturas`` cuenta cada factura una vez por cada producto.
        """
        total, facturas = self._con.execute(
            f"""
            SELECT COALESCE(ROUND(SUM(total_factura_neta), 2), 0), COUNT(*)
            FROM ({self._ventas_netas_sql()}) ventas_netas
            WHERE business_date = CAST(? AS DATE)
            """,
            [dia.isoformat()],
        ).fetchone()
        return float(total), int(facturas)

    def build_context(self) -> dict:
        """Consulta DuckDB y arma un dict compacto con los KPIs del día anterior.

        Usa MAX(business_date) en vez de date.today() porque el DuckDB es un snapshot
        estático (no real-time). En producción con pipeline diario, la diferencia es 0.
        """
        max_date_row = self._con.execute("""
            SELECT MAX(business_date) FROM gold_mart_ventas_diarias_sku
        """).fetchone()
        max_date = max_date_row[0] if max_date_row and max_date_row[0] else date.today()

        ayer = max_date
        anteayer = max_date - timedelta(days=1)
        semana_pasada = max_date - timedelta(days=7)

        ctx = {}

        # ── Ventas ────────────────────────────────────────────────────────
        ventas, facturas = self._ventas_del_dia(ayer)
        ctx["ventas_ayer"] = ventas
        ctx["facturas_ayer"] = facturas
        ctx["ticket_promedio_ayer"] = round(ventas / facturas, 2) if facturas else 0.0
        ctx["fecha"] = ayer.isoformat()

        # Comparación vs anteayer
        ventas_anteayer, _ = self._ventas_del_dia(anteayer)
        if ventas_anteayer > 0:
            ctx["ventas_vs_anteayer_pct"] = round(
                (ventas - ventas_anteayer) / ventas_anteayer * 100, 1
            )
            ctx["ventas_anteayer"] = ventas_anteayer

        # Comparación vs mismo día semana pasada
        ventas_semana_pasada, _ = self._ventas_del_dia(semana_pasada)
        if ventas_semana_pasada > 0:
            ctx["ventas_vs_semana_pasada_pct"] = round(
                (ventas - ventas_semana_pasada) / ventas_semana_pasada * 100, 1
            )

        # ── Top SKUs vendidos ──────────────────────────────────────────────
        top = self._con.execute("""
            SELECT cod_producto, nom_producto, ROUND(SUM(valor_total), 2) AS valor
            FROM gold_mart_ventas_diarias_sku
            WHERE business_date = ?
            GROUP BY cod_producto, nom_producto
            ORDER BY valor DESC
            LIMIT 5
        """, [ayer.isoformat()]).fetchall()
        ctx["top_skus"] = [{"sku": r[0], "nombre": r[1], "valor": float(r[2])} for r in top if r[2]]

        # ── Stock: el LLM sólo recibe los totales; la lista va aparte ──────
        self.detalle_stock = None
        try:
            stock = consultar_stock(self._con, ayer)
        except duckdb.Error:
            logger.exception("briefing: no se pudo calcular el stock")
        else:
            self.detalle_stock = texto_stock(stock)
            ctx["stock"] = {
                "agotados_que_se_venden": len(stock.agotados),
                "por_agotarse": len(stock.por_agotarse),
            }

        # ── Dormidos recuperados ───────────────────────────────────────────
        dormidos = self._con.execute("""
            SELECT d.cod_producto, d.nom_producto, d.dias_sin_venta,
                   ROUND(SUM(v.valor_total), 2) AS ventas
            FROM gold_mart_productos_dormidos d
            INNER JOIN gold_mart_ventas_diarias_sku v
                ON d.cod_producto = v.cod_producto AND v.business_date = ?
            GROUP BY d.cod_producto, d.nom_producto, d.dias_sin_venta
            ORDER BY ventas DESC
            LIMIT 3
        """, [ayer.isoformat()]).fetchall()
        ctx["dormidos_recuperados"] = [
            {"sku": r[0], "nombre": r[1], "dias_dormido": int(r[2]) if r[2] is not None else 0, "ventas_hoy": float(r[3])}
            for r in dormidos if r[3]
        ]

        # ── Vendedor top ───────────────────────────────────────────────────
        top_v = self._con.execute(f"""
            SELECT COALESCE(NULLIF(nit_vendedor,''),'Sin asignar') AS nit,
                   COALESCE(NULLIF(nombre_vendedor,''),'Sin asignar') AS nombre,
                   COUNT(*) AS facturas, ROUND(SUM(total_factura_neta), 2) AS total
            FROM ({self._ventas_netas_sql()}) ventas_netas
            WHERE business_date = ?
            GROUP BY nit_vendedor, nombre_vendedor
            ORDER BY total DESC
            LIMIT 1
        """, [ayer.isoformat()]).fetchone()
        if top_v:
            ctx["vendedor_top"] = {
                "nombre": top_v[1],
                "facturas": int(top_v[2]),
                "total": float(top_v[3]),
            }

        logger.info(
            "build_context: ventas_ayer=%.2f facturas=%d",
            ctx["ventas_ayer"],
            ctx["facturas_ayer"],
        )
        return ctx

    def generate(self, context: dict) -> dict:
        """Llama al LLM con el contexto y devuelve {briefing_text, tokens_used, model, cost_usd}."""
        import json as _json

        from motoshop_api.llm.client import get_llm_client
        context_str = _json.dumps(context, ensure_ascii=False, indent=2)
        prompt = BRIEFING_PROMPT.format(context_json=context_str)

        # El LLMClient usa el modelo GO configurado y el fallback configurado en Zen.
        # max_tokens=None delega en el default del backend (800 en GO, 8000 en Zen).
        client = get_llm_client()
        result = client.complete(
            prompt=prompt,
            system=BRIEFING_SYSTEM_TEMPLATE.format(company_name=self._company_name),
        )

        text = result["text"].strip()
        # Limpiar posibles artifacts del LLM
        if text.startswith('"') and text.endswith('"'):
            text = text[1:-1]

        # ── Anti-hallucination: verificar que cada número del output esté en el contexto ──
        self._validate_numbers(text, context)

        # ── Cost logging (best-effort, nunca bloquea) ──
        _log_cost(result["model"], result["tokens_input"], result["tokens_output"])

        return {
            "briefing_text": text,
            "tokens_used": result["tokens_used"],
            "tokens_input": result["tokens_input"],
            "tokens_output": result["tokens_output"],
            "model": result["model"],
            "cost_usd": result["cost_usd"],
        }

    @staticmethod
    def _validate_numbers(text: str, context: dict) -> None:
        """Verifica que los números en el texto del LLM aparezcan en el contexto."""
        context_str = str(context)
        # Extraer todos los números (enteros y decimales) del texto
        numbers_in_text = set()
        for match in re.finditer(r'[\d,]+\.?\d*', text):
            num = match.group().replace(",", "")
            with suppress(ValueError):
                numbers_in_text.add(float(num))

        # Extraer todos los números del contexto
        numbers_in_context = set()
        for match in re.finditer(r'[\d,]+\.?\d*', context_str):
            num = match.group().replace(",", "")
            with suppress(ValueError):
                numbers_in_context.add(float(num))

        # Verificar que cada número del texto aparezca en el contexto (±0.01 para floats)
        for num in numbers_in_text:
            if num == 0.0:  # Permitir "0" (ej: "0 alertas")
                continue
            found = False
            for ctx_num in numbers_in_context:
                if abs(num - ctx_num) < 0.02:
                    found = True
                    break
            if not found:
                logger.warning(
                    "anti_hallucination: number %.2f found in briefing but NOT in context", num
                )

    def close(self):
        self._con.close()


def _log_cost(model: str, tokens_input: int, tokens_output: int) -> None:
    """Log de uso a JSONL en /tmp/. Best-effort, nunca bloquea."""
    try:
        import json as _json
        from datetime import datetime
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "endpoint": "briefing",
            "model": model,
            "tokens_input": tokens_input,
            "tokens_output": tokens_output,
            "success": True,
        }
        with open("/tmp/llm_usage.jsonl", "a") as f:
            f.write(_json.dumps(entry) + "\n")
    except Exception:
        pass
