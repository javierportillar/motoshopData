"""Product codes with invisible padding (MasVital, 2026-12-14).

In MasVital's SgHermes the Quinua Club line is stored as
``codprod = "7707322030250\\n"``. The POS catalog trims what it shows, so the
sale arrives with ``7707322030250``; MySQL's PAD SPACE ignores trailing spaces
but not ``\\n``, and the exact lookup answered 422
``lines[1].codprod: El producto no existe`` for a product that exists.

The save must find it AND write the real key (with the ``\\n``) to
``detfventas`` and to the stock UPDATE, or SgHermes' kardex and stock would
point to a product that does not exist.
"""

from __future__ import annotations

from decimal import Decimal

from motoshop_api.erp.idempotency import FakeIdempotencyRepo
from motoshop_api.erp.invoicing.repo import FakeInvoicesRepo, FakeInvoiceStore
from motoshop_api.erp.invoicing.schemas import (
    InvoiceCreate,
    InvoiceLineIn,
    InvoicePaymentIn,
)
from motoshop_api.erp.invoicing.store import RealInvoiceStore
from motoshop_api.erp.journal import FakeJournalRepo

PADDED = "7707322030250\n"
TRIMMED = "7707322030250"


# ─── Real store lookup, through a fake read engine ──────────────────────


class _Row:
    def __init__(self, mapping: dict) -> None:
        self._mapping = mapping


class _Result:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = [_Row(row) for row in rows]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _ProductosTable:
    """Answers the two queries of ``find_producto`` like MySQL would."""

    def __init__(self, codes: list[str]) -> None:
        self.rows = [
            {
                "codprod": code,
                "nomprod": "CEREAL PUFF NATURAL x 70g",
                "actprod": "A",
                "exiprod": 8.0,
                "codmed": "001",
                "codbod": "BD01",
                "cosulc": 9000.0,
            }
            for code in codes
        ]
        self.statements: list[tuple[str, dict]] = []

    def execute(self, statement, params):
        sql = str(statement)
        params = dict(params)
        self.statements.append((sql, params))
        if "REPLACE(" in sql:
            def unpadded(code: str) -> str:
                for char in (params["cr"], params["lf"], params["tab"]):
                    code = code.replace(char, "")
                return code.strip(" ")

            hits = [r for r in self.rows if unpadded(r["codprod"]) == params["c"]]
            return _Result(hits[:2])
        # PAD SPACE: trailing blanks are ignored, "\n" is not.
        hits = [r for r in self.rows if r["codprod"].rstrip(" ") == params["c"].rstrip(" ")]
        return _Result(hits[:1])

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None


class _ReadEngine:
    def __init__(self, table: _ProductosTable) -> None:
        self.table = table

    def connect(self):
        return self.table


def _real_store(codes: list[str]) -> tuple[RealInvoiceStore, _ProductosTable]:
    table = _ProductosTable(codes)
    store = RealInvoiceStore()
    store._read_engine = lambda: _ReadEngine(table)  # type: ignore[method-assign]
    return store, table


def test_exact_code_is_found_with_a_single_query():
    store, table = _real_store(["SOFIA0016"])

    row = store.productos.get("SOFIA0016")

    assert row is not None and row["codprod"] == "SOFIA0016"
    assert len(table.statements) == 1, "the padded fallback only runs on a miss"


def test_trimmed_code_finds_the_padded_product_and_keeps_its_real_key():
    store, table = _real_store([PADDED])

    row = store.productos.get(TRIMMED)

    assert row is not None
    assert row["codprod"] == PADDED, "the caller must write the key SgHermes stores"
    fallback_sql, fallback_params = table.statements[1]
    assert "REPLACE(" in fallback_sql
    assert fallback_params["lf"] == "\n", "the padding is bound, not inlined in the SQL"


def test_unknown_code_is_still_missing():
    store, _ = _real_store([PADDED])

    assert store.productos.get("NO-EXISTE") is None


def test_two_padded_variants_of_one_code_are_rejected_not_guessed():
    store, _ = _real_store([PADDED, "7707322030250\r\n"])

    assert store.productos.get(TRIMMED) is None


# ─── Save engine (fake twin): the real key reaches detfventas and stock ──


def _padded_sale() -> tuple[FakeInvoicesRepo, FakeInvoiceStore, InvoiceCreate]:
    store = FakeInvoiceStore()
    store.productos[PADDED] = {
        "codprod": PADDED,
        "nomprod": "CEREAL PUFF NATURAL x 70g",
        "actprod": "A",
        "exiprod": Decimal("8"),
        "codmed": "001",
        "codbod": "BD01",
        "cosulc": Decimal("9000"),
    }
    repo = FakeInvoicesRepo(
        store=store, journal=FakeJournalRepo(), idempotency=FakeIdempotencyRepo()
    )
    body = InvoiceCreate(
        nitter="222222222222",
        nitvend="VEN01",
        lines=[
            InvoiceLineIn(codprod="PROD2", nomdet="FILTRO ACEITE", valuni=Decimal("4500")),
            InvoiceLineIn(
                codprod=TRIMMED,
                nomdet="CEREAL PUFF NATURAL x 70g",
                valuni=Decimal("14200"),
            ),
        ],
        payments=[InvoicePaymentIn(codpag="F01", amount=Decimal("18700"))],
    )
    return repo, store, body


def _save(repo: FakeInvoicesRepo, body: InvoiceCreate) -> dict:
    return repo.create(
        body,
        tenant="masvital",
        empresa="E01",
        actor="cajero1",
        request_id="r-padded",
        idempotency_key=None,
    )


def test_sale_with_a_trimmed_code_is_saved():
    repo, store, body = _padded_sale()

    result = _save(repo, body)

    assert result["totals"]["totfven"] == Decimal("18700")
    assert len(store.detfventas) == 2


def test_detfventas_keeps_the_key_sgHermes_stores():
    repo, store, body = _padded_sale()

    _save(repo, body)

    assert [row["codprod"] for row in store.detfventas] == ["PROD2", PADDED]
    assert store.detfventas[1]["cosprod"] == Decimal("9000"), "cost comes from that product"
    assert store.detfventas[1]["codbod"] == "BD01"


def test_stock_is_decremented_on_the_padded_product():
    repo, store, body = _padded_sale()

    _save(repo, body)

    assert store.productos[PADDED]["exiprod"] == Decimal("7")
    assert store.productos["PROD2"]["exiprod"] == Decimal("79")
