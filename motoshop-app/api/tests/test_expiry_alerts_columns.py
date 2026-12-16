"""La tabla de vencimientos del asistente usa las columnas reales de expiry_lots."""

from datetime import date, timedelta

import duckdb

from motoshop_api.llm import tools as tools_module
from motoshop_api.llm.tools import ToolExecutor


class _Repo:
    def list_alerts(self, *, tenant, expires_before):
        return [{
            "product_sku": "2201", "product_name": "Colágeno 500 g",
            "lot_code": "L-778", "remaining_quantity": 12,
            "received_quantity": 20,
            "expires_on": (date.today() + timedelta(days=10)).isoformat(),
        }]


def test_expiry_table_shows_lot_code_and_remaining_quantity(tmp_path, monkeypatch):
    db = tmp_path / "t.duckdb"
    duckdb.connect(str(db)).close()
    monkeypatch.setattr("motoshop_api.expiry.repo.get_expiry_lots_repo", lambda: _Repo())
    executor = ToolExecutor(tenant="masvital", duckdb_path=str(db))
    result = executor.get_expiry_alerts(days=30)
    text = "\n".join(str(v) for v in result.values() if isinstance(v, str))
    assert "L-778" in text
    assert "| 12 |" in text
    assert tools_module  # módulo importado sin efectos
