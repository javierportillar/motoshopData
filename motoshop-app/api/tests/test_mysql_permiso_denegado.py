"""MySQL 1142 (permiso denegado) no se reporta como una caída genérica."""

from __future__ import annotations

import asyncio
import json

import pymysql
import sqlalchemy.exc
from starlette.requests import Request

from motoshop_api.main import mysql_offline_handler


def _request(path: str) -> Request:
    scope = {"type": "http", "method": "POST", "path": path, "headers": [], "query_string": b""}
    return Request(scope)


def _error(code: int, mensaje: str) -> sqlalchemy.exc.OperationalError:
    return sqlalchemy.exc.OperationalError(
        "INSERT INTO terceros ...", {}, pymysql.err.OperationalError(code, mensaje)
    )


def _responder(path: str, exc: sqlalchemy.exc.OperationalError) -> tuple[int, dict]:
    resp = asyncio.run(mysql_offline_handler(_request(path), exc))
    return resp.status_code, json.loads(resp.body)


def test_insert_denegado_nombra_la_tabla_y_no_habla_de_facturas() -> None:
    status, body = _responder(
        "/api/pos/customers",
        _error(1142, "INSERT command denied to user 'app_writer'@'localhost' for table 'terceros'"),
    )

    assert status == 503
    assert body["error_code"] == "database_permission_denied"
    assert body["database_error_code"] == 1142
    assert body["database_table"] == "terceros"
    assert "«terceros»" in body["detail"]
    assert "factura" not in body["detail"]
    assert "Reintentar no lo arregla" in body["detail"]


def test_permiso_de_base_sin_tabla() -> None:
    status, body = _responder(
        "/api/pos/sales",
        _error(1044, "Access denied for user 'app_writer'@'localhost' to database 'motoshop2024'"),
    )

    assert status == 503
    assert body["error_code"] == "database_permission_denied"
    assert body["database_table"] is None
    assert "MySQL 1044" in body["detail"]


def test_otros_errores_siguen_con_el_mensaje_de_siempre() -> None:
    status, body = _responder("/api/pos/sales", _error(2013, "Lost connection to MySQL server"))

    assert status == 503
    assert body["error_code"] == "database_operational_error"
    assert "database_table" not in body
