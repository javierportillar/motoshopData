#!/usr/bin/env python3
"""Validate the Bronze/Silver credit-note return tables before publishing Gold."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", required=True, type=Path)
    args = parser.parse_args()

    if not args.db_path.is_file():
        print(f"Missing DuckDB snapshot: {args.db_path}")
        return 2

    con = duckdb.connect(str(args.db_path), read_only=True)
    try:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        required = {"bronze_detcuentas", "silver_fact_ventas_devoluciones"}
        missing = sorted(required - tables)
        if missing:
            print(f"Missing return tables: {', '.join(missing)}")
            return 1

        linked_source_rows = con.execute(
            """
            SELECT COUNT(*)
            FROM bronze_detcuentas
            WHERE TRIM(COALESCE(codclas, '')) = 'S16'
              AND TRIM(COALESCE(clasafe, '')) = 'S15'
              AND TRIM(COALESCE(docafe, '')) <> ''
              AND TRIM(COALESCE(estcue, 'B')) <> 'A'
            """
        ).fetchone()[0]
        return_rows = con.execute(
            "SELECT COUNT(*) FROM silver_fact_ventas_devoluciones"
        ).fetchone()[0]
        print(
            f"S16 source references: {linked_source_rows}; "
            f"linked return lines: {return_rows}"
        )
        if linked_source_rows == 0 or return_rows == 0:
            print("Credit-note return data is incomplete; snapshot not publishable.")
            return 1
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
