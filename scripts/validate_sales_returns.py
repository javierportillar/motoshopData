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
        required = {
            "bronze_notascxccxp",
            "bronze_detnotcxccxp",
            "silver_fact_ventas_devoluciones",
        }
        missing = sorted(required - tables)
        if missing:
            print(f"Missing return tables: {', '.join(missing)}")
            return 1

        linked_source_rows = con.execute(
            """
            SELECT COUNT(*)
            FROM bronze_notascxccxp
            WHERE TRIM(COALESCE(codclas, '')) = 'S16'
              AND TRIM(COALESCE(afeclas, '')) = 'S15'
              AND TRIM(COALESCE(numfac, '')) <> ''
              AND TRIM(COALESCE(estnot, 'B')) <> 'A'
            """
        ).fetchone()[0]
        source_lines = con.execute(
            """
            SELECT COUNT(*)
            FROM bronze_notascxccxp h
            INNER JOIN bronze_detnotcxccxp d
              ON TRIM(d.numnot) = TRIM(h.numnot)
             AND TRIM(d.codclas) = TRIM(h.codclas)
            WHERE TRIM(COALESCE(h.codclas, '')) = 'S16'
              AND TRIM(COALESCE(h.afeclas, '')) = 'S15'
              AND TRIM(COALESCE(h.numfac, '')) <> ''
              AND TRIM(COALESCE(h.estnot, 'B')) <> 'A'
            """
        ).fetchone()[0]
        return_rows = con.execute(
            "SELECT COUNT(*) FROM silver_fact_ventas_devoluciones"
        ).fetchone()[0]
        print(
            f"S16 invoice references: {linked_source_rows}; "
            f"source detail lines: {source_lines}; linked return lines: {return_rows}"
        )
        if linked_source_rows == 0 or source_lines == 0 or return_rows == 0:
            print("Credit-note return data is incomplete; snapshot not publishable.")
            return 1
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
