"""Integration regression: the annulment preflight INSERT must parse on MySQL 5.0.

The production failure was ERROR 1064: MySQL 5.0.45 rejects a SELECT without
FROM when a WHERE is present. The fix appends FROM DUAL. This suite proves both
shapes against a real server in a throwaway schema; it NEVER touches production
tables.

Run it with:
    python -m pytest tests/test_erp_annulment_integration.py -m integration
"""

from __future__ import annotations

import os

import pytest

pymysql = pytest.importorskip("pymysql")

pytestmark = pytest.mark.integration

TEST_SCHEMA = "motoshop_erp_annul_test"

_DDL = """
CREATE TABLE motanudoc (
  numnum  VARCHAR(20)  NOT NULL DEFAULT '',
  fecanu  DATE         NULL,
  motanu  VARCHAR(300) NOT NULL DEFAULT '',
  codemp  VARCHAR(15)  NOT NULL DEFAULT '',
  horanu  TINYINT      NULL,
  codclas VARCHAR(4)   NOT NULL DEFAULT '',
  fecdoc  DATE         NULL,
  tipo    CHAR(1)      NOT NULL DEFAULT 'A'
) ENGINE=MyISAM DEFAULT CHARSET=latin1;
"""

_COLUMNS = "numnum, fecanu, motanu, codemp, horanu, codclas, fecdoc, tipo"
_PARAMS = ("4850", "2026-12-11", "PRUEBA", "59312669", 7, "S15", "2026-12-11", "A")

# The buggy shape that shipped in 8f6b4a2 (ERROR 1064 on MySQL 5.0).
_INSERT_OLD = (
    f"INSERT INTO motanudoc ({_COLUMNS}) "
    "SELECT %s, %s, %s, %s, %s, %s, %s, %s WHERE 1 = 0"
)

# The fixed shape: DUAL makes the zero-row SELECT legal on MySQL 5.0.
_INSERT_FIXED = (
    f"INSERT INTO motanudoc ({_COLUMNS}) "
    "SELECT %s, %s, %s, %s, %s, %s, %s, %s FROM DUAL WHERE 1 = 0"
)


def _connect(database: str | None = None):
    return pymysql.connect(
        host=os.getenv("MYSQL_HOST", "localhost"),
        port=int(os.getenv("MYSQL_PORT", "3306")),
        user=os.getenv("ERP_TEST_MYSQL_USER", "root"),
        password=os.getenv("ERP_TEST_MYSQL_PASSWORD", ""),
        database=database,
        charset="latin1",
        connect_timeout=8,
    )


def _schema_ready() -> bool:
    try:
        conn = _connect()
    except Exception:
        return False
    try:
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS {TEST_SCHEMA}")
        cur.execute(f"CREATE DATABASE {TEST_SCHEMA}")
        cur.execute(f"USE {TEST_SCHEMA}")
        cur.execute(_DDL)
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


@pytest.fixture(scope="function", name="live_mysql")
def _live_mysql():
    if not _schema_ready():
        pytest.skip(
            "MySQL local no disponible: define ERP_TEST_MYSQL_USER/"
            "ERP_TEST_MYSQL_PASSWORD (o MYSQL_HOST/MYSQL_PORT)"
        )
    yield
    try:
        conn = _connect()
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS {TEST_SCHEMA}")
        conn.commit()
        conn.close()
    except Exception:
        pass


def test_fixed_from_dual_form_executes_and_writes_zero_rows(live_mysql):
    conn = _connect(TEST_SCHEMA)
    try:
        cur = conn.cursor()
        cur.execute(_INSERT_FIXED, _PARAMS)
        assert cur.rowcount == 0
        conn.commit()
        cur.execute("SELECT COUNT(*) FROM motanudoc")
        assert cur.fetchone()[0] == 0
    finally:
        conn.close()


def test_old_form_raises_1064_on_mysql_50(live_mysql):
    conn = _connect(TEST_SCHEMA)
    try:
        cur = conn.cursor()
        with pytest.raises(pymysql.err.ProgrammingError) as excinfo:
            cur.execute(_INSERT_OLD, _PARAMS)
        assert excinfo.value.args[0] == 1064
    finally:
        conn.close()
