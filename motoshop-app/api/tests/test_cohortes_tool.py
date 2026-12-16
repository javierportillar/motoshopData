"""La herramienta de cohortes filtra por los últimos N meses de cohorte."""

import duckdb

from motoshop_api.llm.tools import ToolExecutor


def test_cohortes_returns_last_n_cohorts(tmp_path):
    db = tmp_path / "t.duckdb"
    con = duckdb.connect(str(db))
    con.execute("""
        CREATE TABLE gold_mart_cohortes_clientes AS
        SELECT * FROM (VALUES
            ('2026-01-01', '2026-01-01', 'A', 100.0, TRUE),
            ('2026-05-01', '2026-05-01', 'B', 80.0, TRUE),
            ('2026-05-01', '2026-06-01', 'B', 90.0, FALSE),
            ('2026-06-01', '2026-06-01', 'C', 50.0, TRUE),
            ('2026-06-01', '2026-06-01', 'D', 70.0, TRUE)
        ) t(mes_cohorte, business_month, nit_cliente, ticket_promedio, compro_este_mes)
    """)
    con.close()
    result = ToolExecutor(tenant="masvital", duckdb_path=str(db)).get_cohortes_clientes(limit=2)
    cohorts = {row["mes_cohorte"] for row in result["cohortes"]}
    assert cohorts == {"2026-05-01", "2026-06-01"}
    june = [r for r in result["cohortes"] if r["mes_cohorte"] == "2026-06-01"][0]
    assert june["clientes_activos"] == 2 and june["ticket_promedio"] == 60.0
