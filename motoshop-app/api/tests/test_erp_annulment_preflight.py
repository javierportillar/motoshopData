"""Focused regression tests for the annulment write preflight.

Two production failures are pinned here:

- The INSERT dry-run must emit ``FROM DUAL``. MySQL 5.0.45 rejects a SELECT
  without FROM when a WHERE is present (ERROR 1064), which aborted every
  annulment during preflight before any row was written.
- The audit reason is truncated to ``MOTANU_MAX_LEN``. The deployed
  ``motanudoc.motanu`` is ``varchar(300)``; a longer reason would fail with
  ERROR 1406 during the MyISAM apply phase and leave a partial annulment.

Neither test needs a database: the SQL shape is captured from the write engine.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from motoshop_api.erp.annulment.repo import FakeAnnulmentRepo
from motoshop_api.erp.annulment.schemas import MOTANU_MAX_LEN, AnnulmentRequest
from motoshop_api.erp.annulment.store import FakeAnnulmentStore, RealAnnulmentStore
from motoshop_api.erp.idempotency import FakeIdempotencyRepo
from motoshop_api.erp.journal import FakeJournalRepo

KEY = "3c4d5e6f-7a8b-4c1d-9e2f-3a4b5c6d7e8f"


# ─── SQL shape: the dry-run INSERT must be valid on MySQL 5.0 ───


class _CapturingConnection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.commits = 0

    def execute(self, statement, params=None):
        self.calls.append((str(statement), dict(params or {})))
        return None

    def commit(self) -> None:
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


class _CapturingEngine:
    def __init__(self, connection: _CapturingConnection) -> None:
        self._connection = connection

    def connect(self) -> _CapturingConnection:
        return self._connection


def _motanudoc_row() -> dict:
    return {
        "numnum": "4850",
        "fecanu": date(2026, 12, 11),
        "motanu": "PRUEBA",
        "codemp": "59312669",
        "horanu": 7,
        "codclas": "S15",
        "fecdoc": date(2026, 12, 11),
        "tipo": "A",
    }


def test_preflight_insert_uses_from_dual():
    """The zero-row INSERT dry-run must carry FROM DUAL (MySQL 5.0 syntax)."""
    conn = _CapturingConnection()
    store = RealAnnulmentStore(engine_factory=lambda: _CapturingEngine(conn))
    store.stage_motanudoc(_motanudoc_row())

    store.commit()

    assert len(conn.calls) == 2, "one preflight execute plus one apply execute"
    dry_run_sql, _ = conn.calls[0]
    apply_sql, _ = conn.calls[1]
    assert "FROM DUAL WHERE 1 = 0" in dry_run_sql
    assert "SELECT" in dry_run_sql and "VALUES" not in dry_run_sql
    assert "VALUES" in apply_sql
    assert conn.commits == 1


def test_preflight_insert_keeps_named_parameters():
    """FROM DUAL must not drop the bound parameters of the dry-run."""
    conn = _CapturingConnection()
    store = RealAnnulmentStore(engine_factory=lambda: _CapturingEngine(conn))
    store.stage_motanudoc(_motanudoc_row())

    store.commit()

    dry_run_sql, params = conn.calls[0]
    for column in _motanudoc_row():
        assert f":{column}" in dry_run_sql
        assert column in params


# ─── Reason length: never exceed the varchar(300) column ───


def _store_with_document() -> FakeAnnulmentStore:
    store = FakeAnnulmentStore()
    store.facventas.append(
        {
            "numfven": "4850",
            "codclas": "S15",
            "prefven": "FVP",
            "pref": "FVP",
            "fecfven": date(2026, 12, 11),
            "nitter": "222222222222",
            "nitvend": "VEN01",
            "estado": "B",
            "estfven": "B",
            "estfin": "B",
            "totfven": Decimal("100"),
        }
    )
    store.detfventas.append(
        {
            "numfven": "4850",
            "numlin": 1,
            "codprod": "OLAM002",
            "candet": Decimal("2"),
            "valuni": Decimal("50"),
            "totdet": Decimal("100"),
        }
    )
    store.detapago.append(
        {"numfven": "4850", "codpag": "F01", "valpag": Decimal("100")}
    )
    store.productos["OLAM002"] = {"codprod": "OLAM002", "exiprod": Decimal("2895")}
    return store


def test_reason_is_truncated_to_the_verified_column_width():
    store = _store_with_document()
    repo = FakeAnnulmentRepo(
        store=store, journal=FakeJournalRepo(), idempotency=FakeIdempotencyRepo()
    )

    repo.annul(
        AnnulmentRequest(motivo="x" * (MOTANU_MAX_LEN + 50)),
        codclas="S15",
        numfven=4850,
        tenant="motoshop",
        empresa="E01",
        actor="ger1",
        actor_role="gerente",
        request_id="r-1",
        idempotency_key=KEY,
    )

    assert MOTANU_MAX_LEN == 300
    assert len(store.motanudoc) == 1
    assert len(store.motanudoc[0]["motanu"]) == MOTANU_MAX_LEN
