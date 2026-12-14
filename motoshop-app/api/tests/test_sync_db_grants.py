"""Permisos de app_writer aplicados en cada arranque de la API.

`infra/sync_db_grants.py` es lo que hace que un permiso nuevo (p. ej. F11-001,
crear clientes desde la caja) llegue a las dos PC con el despliegue normal: el
auto-pull no ejecuta SQL.
"""

from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

RAIZ = Path(__file__).resolve().parents[3]


@pytest.fixture
def grants() -> ModuleType:
    ruta = RAIZ / "infra" / "sync_db_grants.py"
    spec = importlib.util.spec_from_file_location("sync_db_grants", ruta)
    assert spec and spec.loader
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


# ─── Archivos de grants ────────────────────────────────────────


def test_los_archivos_del_repo_declaran_terceros_y_productos(grants: ModuleType) -> None:
    esperados, ignorados = grants.permisos_esperados()

    assert esperados["terceros"] == {"SELECT", "INSERT", "UPDATE", "DELETE"}
    assert esperados["tercecorreo"] == {"SELECT", "INSERT", "DELETE"}
    # F8-004 da SELECT, UPDATE y F11-001 suma INSERT, DELETE.
    assert esperados["productos"] == {"SELECT", "INSERT", "UPDATE", "DELETE"}
    assert {"produndmeds", "prodcodbars", "preciosxpro", "facventas"} <= set(esperados)
    # F5-003 crea el usuario y da permisos de base: eso no se aplica solo.
    assert "F5-003-grant_app_writer.sql" in ignorados


def test_un_archivo_con_algo_mas_que_grants_de_tabla_se_ignora_entero(
    grants: ModuleType, tmp_path: Path
) -> None:
    (tmp_path / "F1-001-grant_app_writer_ok.sql").write_text(
        "-- comentario\nGRANT SELECT, INSERT ON `terceros` TO 'app_writer'@'localhost';\n"
        "SELECT 1 FROM information_schema.TABLE_PRIVILEGES;\n",
        encoding="utf-8",
    )
    (tmp_path / "F1-002-grant_app_writer_global.sql").write_text(
        "GRANT SELECT ON `clientes` TO 'app_writer'@'localhost';\n"
        "GRANT ALL PRIVILEGES ON *.* TO 'app_writer'@'localhost';\n",
        encoding="utf-8",
    )
    (tmp_path / "F1-003-grant_app_writer_otro.sql").write_text(
        "GRANT SELECT ON `cajas` TO 'otro'@'localhost';\n", encoding="utf-8"
    )
    (tmp_path / "F1-004-grant_app_writer_drop.sql").write_text(
        "GRANT DROP ON `cajas` TO 'app_writer'@'localhost';\n", encoding="utf-8"
    )

    esperados, ignorados = grants.permisos_esperados(tmp_path)

    assert esperados == {"terceros": {"SELECT", "INSERT"}}
    assert ignorados == [
        "F1-002-grant_app_writer_global.sql",
        "F1-003-grant_app_writer_otro.sql",
        "F1-004-grant_app_writer_drop.sql",
    ]


# ─── SHOW GRANTS ───────────────────────────────────────────────


def test_permisos_actuales_entiende_tabla_base_y_global(grants: ModuleType) -> None:
    actuales = grants.permisos_actuales(
        [
            "GRANT USAGE ON *.* TO 'app_writer'@'localhost' IDENTIFIED BY PASSWORD '*E07'",
            "GRANT SELECT ON `motoshop2024`.* TO 'app_writer'@'localhost'",
            "GRANT SELECT, INSERT, UPDATE ON `masvital`.`facventas` TO 'app_writer'@'localhost'",
            "GRANT SELECT (nitter, nomter), INSERT ON `masvital`.`terceros` "
            "TO 'app_writer'@'localhost'",
        ]
    )

    assert actuales[("*", "*")] == {"USAGE"}
    assert actuales[("motoshop2024", "*")] == {"SELECT"}
    assert actuales[("masvital", "facventas")] == {"SELECT", "INSERT", "UPDATE"}
    # SELECT por columnas no cubre la tabla.
    assert actuales[("masvital", "terceros")] == {"INSERT"}


def test_faltantes_cuenta_los_permisos_de_base(grants: ModuleType) -> None:
    esperados = {"terceros": {"SELECT", "INSERT"}, "facventas": {"SELECT"}}
    actuales = {("masvital", "*"): {"SELECT"}, ("masvital", "terceros"): {"UPDATE"}}

    assert grants.faltantes(esperados, actuales, "MasVital") == {"terceros": {"INSERT"}}


# ─── Credenciales ──────────────────────────────────────────────


def test_candidatos_admin_en_orden_y_sin_app_writer(grants: ModuleType) -> None:
    env = {
        "MYSQL_ADMIN_USER": "dba",
        "MYSQL_ADMIN_PASSWORD": "x",
        "MYSQL_ROOT_PASSWORD": "",
        "MYSQL_USER": "root",
        "MYSQL_PASSWORD": "",
    }
    assert grants.candidatos_admin(env, "app_writer") == [
        ("dba", "x", "MYSQL_ADMIN_USER"),
        ("root", "", "MYSQL_ROOT_PASSWORD"),
    ]
    assert grants.candidatos_admin({"MYSQL_USER": "app_writer"}, "app_writer") == []


def test_leer_env_el_ultimo_archivo_y_el_entorno_ganan(
    grants: ModuleType, tmp_path: Path
) -> None:
    api = tmp_path / "api.env"
    raiz = tmp_path / "raiz.env"
    api.write_text("MYSQL_USER=api_read\nMYSQL_PASSWORD='a=b'\n# X=1\n", encoding="utf-8")
    raiz.write_text("MYSQL_USER=root\n", encoding="utf-8")

    env = grants.leer_env([api, raiz], {"mysql_database": "masvital"})

    assert env["MYSQL_USER"] == "root"
    assert env["MYSQL_PASSWORD"] == "a=b"
    assert env["MYSQL_DATABASE"] == "masvital"
    assert "X" not in env


# ─── Flujo completo con un MySQL simulado ──────────────────────


class _MySqlFalso:
    """Un servidor con usuarios, permisos y tablas; registra lo que se ejecuta."""

    def __init__(self, tablas: set[str], admins: set[str]) -> None:
        self.tablas = tablas
        self.admins = admins
        self.permisos: dict[str, set[str]] = {"facventas": {"SELECT", "INSERT", "UPDATE"}}
        self.grants: list[str] = []
        self.conexiones: list[str] = []

    def __call__(self, **kwargs: Any) -> _Conexion:
        self.conexiones.append(kwargs["user"])
        if kwargs["user"] == "caido":
            raise _ErrorMySql(2003, "Can't connect to MySQL server")
        return _Conexion(self, kwargs["user"], kwargs["database"])


class _ErrorMySql(Exception):
    pass


class _Conexion:
    def __init__(self, servidor: _MySqlFalso, usuario: str, base: str) -> None:
        self.servidor = servidor
        self.usuario = usuario
        self.base = base

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def close(self) -> None:
        pass


class _Cursor:
    def __init__(self, con: _Conexion) -> None:
        self.con = con
        self.filas: list[tuple[str, ...]] = []

    def execute(self, sql: str, params: tuple[str, ...] = ()) -> None:
        servidor = self.con.servidor
        if sql == "SELECT CURRENT_USER()":
            self.filas = [(f"{self.con.usuario}@localhost",)]
        elif sql == "SHOW GRANTS FOR CURRENT_USER()":
            destino = "TO 'app_writer'@'localhost'"
            self.filas = [
                (f"GRANT {', '.join(sorted(p))} ON `{self.con.base}`.`{t}` {destino}",)
                for t, p in servidor.permisos.items()
            ]
        elif sql.startswith("SHOW TABLES LIKE"):
            nombre = params[0].replace("\\_", "_")
            self.filas = [(nombre,)] if nombre in servidor.tablas else []
        elif sql.startswith("GRANT "):
            if self.con.usuario not in servidor.admins:
                raise _ErrorMySql(1044, "Access denied")
            servidor.grants.append(sql)
            privs, resto = sql[len("GRANT "):].split(" ON ", 1)
            tabla = resto.split("`.`", 1)[1].split("`", 1)[0]
            servidor.permisos.setdefault(tabla, set()).update(p.strip() for p in privs.split(","))
        else:
            raise AssertionError(f"SQL inesperado: {sql}")

    def fetchone(self) -> tuple[str, ...] | None:
        return self.filas[0] if self.filas else None

    def fetchall(self) -> list[tuple[str, ...]]:
        return self.filas

    def close(self) -> None:
        pass


ENV = {
    "MYSQL_DATABASE": "masvital",
    "MYSQL_APP_WRITER_USER": "app_writer",
    "MYSQL_APP_WRITER_PASSWORD": "secreta",
    "MYSQL_USER": "root",
    "MYSQL_PASSWORD": "",
}


def _grants_dir(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "F8-004-grant_app_writer_erp.sql").write_text(
        "GRANT SELECT, INSERT, UPDATE ON `facventas` TO 'app_writer'@'localhost';\n",
        encoding="utf-8",
    )
    (tmp_path / "F11-001-grant_app_writer_maestros.sql").write_text(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON `terceros` TO 'app_writer'@'localhost';\n"
        "GRANT SELECT, INSERT ON `app_bank_nodes` TO 'app_writer'@'localhost';\n",
        encoding="utf-8",
    )
    return tmp_path


def test_aplica_lo_que_falta_con_el_usuario_privilegiado(
    grants: ModuleType, tmp_path: Path
) -> None:
    mysql = _MySqlFalso(tablas={"facventas", "terceros"}, admins={"root"})
    estado = tmp_path / "estado.json"

    resultado = grants.sincronizar(
        conectar=mysql, env=ENV, directorio=_grants_dir(tmp_path / "m"), estado=estado
    )

    assert mysql.grants == [
        "GRANT DELETE, INSERT, SELECT, UPDATE ON `masvital`.`terceros` TO 'app_writer'@'localhost'"
    ]
    assert resultado["estado"] == "ok"
    assert resultado["inexistentes"] == ["app_bank_nodes"]
    assert resultado["admin"] == "MYSQL_USER"
    guardado = json.loads(estado.read_text(encoding="utf-8"))
    assert guardado["estado"] == "ok" and guardado["fecha"]
    assert "secreta" not in estado.read_text(encoding="utf-8")


def test_si_no_falta_nada_no_se_conecta_como_admin(
    grants: ModuleType, tmp_path: Path
) -> None:
    mysql = _MySqlFalso(tablas={"facventas", "terceros"}, admins={"root"})
    mysql.permisos["terceros"] = {"SELECT", "INSERT", "UPDATE", "DELETE"}
    mysql.permisos["app_bank_nodes"] = {"SELECT", "INSERT"}

    resultado = grants.sincronizar(
        conectar=mysql, env=ENV, directorio=_grants_dir(tmp_path), estado=None
    )

    assert resultado["estado"] == "ok"
    assert mysql.conexiones == ["app_writer"]
    assert mysql.grants == []


def test_sin_usuario_que_pueda_dar_permisos_lo_reporta(
    grants: ModuleType, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    mysql = _MySqlFalso(tablas={"facventas", "terceros"}, admins=set())
    env = {**ENV, "MYSQL_USER": "api_read", "MYSQL_ROOT_PASSWORD": "mala"}

    with caplog.at_level(logging.INFO):
        resultado = grants.sincronizar(
            conectar=mysql, env=env, directorio=_grants_dir(tmp_path), estado=None
        )

    assert resultado["estado"] == "sin_credencial"
    assert "terceros" in resultado["faltan"]
    assert mysql.conexiones == ["app_writer", "root", "api_read"]
    assert "mala" not in caplog.text and "secreta" not in caplog.text


def test_mysql_caido_no_frena_el_arranque(grants: ModuleType, tmp_path: Path) -> None:
    mysql = _MySqlFalso(tablas=set(), admins=set())
    env = {**ENV, "MYSQL_APP_WRITER_USER": "app_writer"}

    def caido(**kwargs: Any) -> Any:
        return mysql(**{**kwargs, "user": "caido"})

    resultado = grants.sincronizar(
        conectar=caido, env=env, directorio=_grants_dir(tmp_path), estado=None
    )

    assert resultado["estado"] == "error"
    assert resultado["detalle"] == "_ErrorMySql (MySQL 2003)"


# ─── Arranque y /health ────────────────────────────────────────


def test_las_dos_pc_lo_corren_al_arrancar_la_api() -> None:
    lanzador = (RAIZ / "infra" / "api_launcher.py").read_text(encoding="utf-8")
    masvital = (RAIZ / "infra" / "start_api_masvital.ps1").read_text(encoding="utf-8")

    assert "_sincronizar_permisos(log)" in lanzador
    assert lanzador.index("_sincronizar_permisos(log)") < lanzador.index("uvicorn.run(")
    assert "sync_db_grants.py" in masvital
    assert masvital.index("sync_db_grants.py") < masvital.index("motoshop_api.main:app")


def test_health_publica_el_estado_de_los_permisos(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from motoshop_api import main

    archivo = tmp_path / "infra" / "logs" / "db_grants.json"
    archivo.parent.mkdir(parents=True)
    archivo.write_text(
        json.dumps({"estado": "sin_credencial", "faltan": ["terceros"], "fecha": "2026-12-14"}),
        encoding="utf-8",
    )
    falso_main = tmp_path / "a" / "b" / "c" / "d" / "main.py"
    monkeypatch.setattr(main, "__file__", str(falso_main))

    permisos = main._permisos_bd()

    assert permisos is not None
    assert permisos.estado == "sin_credencial"
    assert permisos.faltan == ["terceros"]
    archivo.write_text("{roto", encoding="utf-8")
    assert main._permisos_bd() is None
