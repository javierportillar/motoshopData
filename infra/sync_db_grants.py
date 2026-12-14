"""Deja a `app_writer` con los permisos MySQL que declaran los archivos de grants.

Corre en cada arranque de la API, en las dos PC, igual que ``sync_api_deps.py``:

- MotoShop: ``api_launcher.py`` (tarea MotoShopBackendSvc y ``start_api.ps1``).
- MasVital: ``start_api_masvital.ps1`` (tarea MasVitalBackendService).

Así un permiso nuevo (p. ej. F11-001, para crear clientes y productos) llega a
cada nodo con el despliegue normal (auto-pull o guardián, que reinician la API),
sin pasos a mano. El auto-pull no ejecuta SQL: por eso el paso vive aquí.

Reglas:

- Fuente: ``infra/migrations/F*-*grant_app_writer*.sql``. Sólo cuentan los
  archivos hechos únicamente de ``GRANT <SELECT|INSERT|UPDATE|DELETE> ON
  `tabla` TO 'app_writer'@'localhost'`` (más SELECT de verificación). Un archivo
  con cualquier otra cosa (CREATE USER, FLUSH, permisos de base o globales) se
  ignora entero: ese sigue siendo trabajo del operador.
- Primero pregunta al propio ``app_writer`` (``SHOW GRANTS``) qué tiene. Si no le
  falta nada, no se conecta con ningún usuario privilegiado.
- Si falta algo, prueba en orden los usuarios del .env que podrían dar permisos:
  ``MYSQL_ADMIN_USER``/``MYSQL_ADMIN_PASSWORD``, ``root``/``MYSQL_ROOT_PASSWORD``
  y el usuario de lectura de la API (``MYSQL_USER``; en MasVital es root).
- Sólo da permisos de tabla, y sólo a la cuenta con la que entra la API
  (``CURRENT_USER()``). Nunca crea usuarios ni da permisos de base o globales.
- Una tabla que no existe en esta base se salta (p. ej. las del banco en un
  nodo que no lo usa).
- Nunca impide el arranque. El resultado queda en ``infra/logs/db_grants.json``,
  que ``/health`` publica como ``permisos_bd`` para verlo sin entrar a la PC.

Uso manual: ``<api>\\.venv\\Scripts\\python.exe infra\\sync_db_grants.py``.
Log: ``logs\\db_grants.log``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

INFRA = Path(__file__).resolve().parent
PROJECT = INFRA.parent
API_DIR = PROJECT / "motoshop-app" / "api"
MIGRATIONS = INFRA / "migrations"
PATRON_ARCHIVOS = "F*-*grant_app_writer*.sql"
ESTADO = INFRA / "logs" / "db_grants.json"
LOG_FILE = PROJECT / "logs" / "db_grants.log"
ENV_OMITIR = "MOTOSHOP_SKIP_DB_GRANTS"

PRIVILEGIOS_PERMITIDOS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE"})
#: MySQL "este usuario no puede": se prueba el siguiente candidato.
#: 1044/1142 sin derecho a GRANT, 1045 clave mala, 1227 falta un privilegio.
_SIN_PERMISO = frozenset({1044, 1045, 1142, 1227})
#: Tope por conexión. Corto a propósito: el guardián de MasVital espera 150 s a
#: que la API vuelva después de un despliegue.
TIEMPO_MAX_S = 8

_IDENT = re.compile(r"[A-Za-z0-9_$]+")
_GRANT_ARCHIVO = re.compile(
    r"^GRANT\s+(?P<privs>[A-Z ,]+?)\s+ON\s+`(?P<tabla>[A-Za-z0-9_$]+)`\s+"
    r"TO\s+'app_writer'@'localhost'$",
    re.IGNORECASE,
)
_GRANT_ACTUAL = re.compile(
    r"^GRANT\s+(?P<privs>.+?)\s+ON\s+(?P<objeto>\S+)\s+TO\s", re.IGNORECASE
)
_OBJETO = re.compile(r"(`[^`]+`|\*)\.(`[^`]+`|\*)")
_CUENTA = re.compile(r"(?P<usuario>[A-Za-z0-9_]+)@(?P<host>[A-Za-z0-9_.%:-]+)")

Conectar = Callable[..., Any]


# ─── Lo que declaran los archivos ──────────────────────────────


def _sentencias(texto: str) -> list[str]:
    """Sentencias de un archivo F-series, sin comentarios y en una línea."""
    vivas = [
        linea
        for linea in texto.splitlines()
        if linea.strip() and not linea.strip().startswith("--")
    ]
    return [" ".join(s.split()) for s in "\n".join(vivas).split(";") if s.strip()]


def permisos_esperados(
    directorio: Path = MIGRATIONS,
) -> tuple[dict[str, set[str]], list[str]]:
    """(tabla -> privilegios) de los archivos elegibles, y los archivos ignorados."""
    esperados: dict[str, set[str]] = {}
    ignorados: list[str] = []
    for ruta in sorted(directorio.glob(PATRON_ARCHIVOS)):
        propios: dict[str, set[str]] = {}
        valido = True
        texto = ruta.read_text(encoding="utf-8-sig", errors="replace")
        for sentencia in _sentencias(texto):
            if sentencia.upper().startswith("SELECT "):
                continue  # verificación del operador, no cambia nada
            coincide = _GRANT_ARCHIVO.match(sentencia)
            privs = (
                {p.strip().upper() for p in coincide.group("privs").split(",") if p.strip()}
                if coincide
                else set()
            )
            if not coincide or not privs or not privs <= PRIVILEGIOS_PERMITIDOS:
                valido = False
                break
            propios.setdefault(coincide.group("tabla").lower(), set()).update(privs)
        if not valido or not propios:
            ignorados.append(ruta.name)
            continue
        for tabla, privs in propios.items():
            esperados.setdefault(tabla, set()).update(privs)
    return esperados, ignorados


# ─── Lo que tiene app_writer ───────────────────────────────────


def permisos_actuales(lineas: Iterable[str]) -> dict[tuple[str, str], set[str]]:
    """{(base, tabla): privilegios} de un ``SHOW GRANTS``; ``*`` significa todas.

    Nunca se guarda ni se registra la línea: la de USAGE trae el hash de la clave.
    """
    actuales: dict[tuple[str, str], set[str]] = {}
    for linea in lineas:
        coincide = _GRANT_ACTUAL.match(linea.strip())
        if not coincide:
            continue
        objeto = _OBJETO.fullmatch(coincide.group("objeto"))
        if not objeto:
            continue
        base = objeto.group(1).strip("`").replace("\\_", "_").replace("\\%", "%").lower()
        tabla = objeto.group(2).strip("`").lower()
        # Los permisos por columna ("SELECT (a, b)") no cubren la tabla entera.
        privs = re.sub(r"\([^)]*\)", "(columnas)", coincide.group("privs")).upper()
        conjunto = {p.strip() for p in privs.split(",") if p.strip() and "(" not in p}
        if conjunto & {"ALL", "ALL PRIVILEGES"}:
            conjunto |= PRIVILEGIOS_PERMITIDOS
        actuales.setdefault((base, tabla), set()).update(conjunto)
    return actuales


def faltantes(
    esperados: Mapping[str, set[str]],
    actuales: Mapping[tuple[str, str], set[str]],
    base: str,
) -> dict[str, set[str]]:
    """Privilegios declarados que app_writer no tiene en `base`."""
    base = base.lower()
    global_ = actuales.get(("*", "*"), set()) | actuales.get((base, "*"), set())
    resultado: dict[str, set[str]] = {}
    for tabla, privs in esperados.items():
        falta = privs - (global_ | actuales.get((base, tabla), set()))
        if falta:
            resultado[tabla] = falta
    return resultado


# ─── Credenciales ──────────────────────────────────────────────


def _rutas_env() -> list[Path]:
    """Los mismos .env que lee la API, en su orden (el último gana)."""
    origen = str(API_DIR / "src")
    if origen not in sys.path:
        sys.path.insert(0, origen)
    try:
        from motoshop_api.config import _candidate_env_paths

        return list(_candidate_env_paths())
    except Exception:  # noqa: BLE001 - sin la API se usan las dos rutas de siempre
        return [p for p in (API_DIR / ".env", PROJECT / ".env") if p.is_file()]


def leer_env(rutas: Iterable[Path], entorno: Mapping[str, str]) -> dict[str, str]:
    """Variables de los .env (el último gana) con el entorno del proceso encima."""
    valores: dict[str, str] = {}
    for ruta in rutas:
        try:
            lineas = ruta.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        for linea in lineas:
            linea = linea.strip()
            if not linea or linea.startswith("#") or "=" not in linea:
                continue
            clave, valor = linea.split("=", 1)
            valores[clave.strip().upper()] = valor.strip().strip("\"'")
    for clave, valor in entorno.items():
        valores[clave.upper()] = valor
    return valores


def candidatos_admin(
    env: Mapping[str, str], usuario_app: str
) -> list[tuple[str, str, str]]:
    """(usuario, clave, variable de origen) que podrían dar permisos, sin repetir."""
    crudos: list[tuple[str, str, str]] = []
    if env.get("MYSQL_ADMIN_USER"):
        crudos.append(
            (env["MYSQL_ADMIN_USER"], env.get("MYSQL_ADMIN_PASSWORD", ""), "MYSQL_ADMIN_USER")
        )
    if "MYSQL_ROOT_PASSWORD" in env:
        crudos.append(("root", env["MYSQL_ROOT_PASSWORD"], "MYSQL_ROOT_PASSWORD"))
    if env.get("MYSQL_USER"):
        crudos.append((env["MYSQL_USER"], env.get("MYSQL_PASSWORD", ""), "MYSQL_USER"))
    vistos: set[tuple[str, str]] = set()
    resultado: list[tuple[str, str, str]] = []
    for usuario, clave, origen in crudos:
        if usuario.lower() == usuario_app.lower() or (usuario, clave) in vistos:
            continue
        vistos.add((usuario, clave))
        resultado.append((usuario, clave, origen))
    return resultado


# ─── MySQL ─────────────────────────────────────────────────────


def _codigo_mysql(exc: BaseException) -> int | None:
    args = getattr(exc, "args", ())
    return args[0] if args and isinstance(args[0], int) else None


def _conectar_pymysql(**kwargs: Any) -> Any:
    import pymysql

    return pymysql.connect(**kwargs)


def _abrir(conectar: Conectar, env: Mapping[str, str], usuario: str, clave: str) -> Any:
    return conectar(
        host=env.get("MYSQL_HOST") or "localhost",
        port=int(env.get("MYSQL_PORT") or 3306),
        user=usuario,
        password=clave,
        database=env.get("MYSQL_DATABASE") or "motoshop2024",
        charset="latin1",
        connect_timeout=TIEMPO_MAX_S,
        read_timeout=TIEMPO_MAX_S,
        write_timeout=TIEMPO_MAX_S,
    )


def _leer_permisos(
    conectar: Conectar, env: Mapping[str, str], usuario: str, clave: str
) -> tuple[str, dict[tuple[str, str], set[str]]]:
    """Cuenta real (``usuario@host``) de app_writer y sus permisos."""
    con = _abrir(conectar, env, usuario, clave)
    try:
        cur = con.cursor()
        try:
            cur.execute("SELECT CURRENT_USER()")
            cuenta = str(cur.fetchone()[0])
            cur.execute("SHOW GRANTS FOR CURRENT_USER()")
            lineas = [str(fila[0]) for fila in cur.fetchall()]
        finally:
            cur.close()
    finally:
        con.close()
    return cuenta, permisos_actuales(lineas)


def _destinatario(cuenta: str, usuario_app: str) -> str:
    coincide = _CUENTA.fullmatch(cuenta)
    if not coincide or coincide.group("usuario").lower() != usuario_app.lower():
        raise ValueError("la cuenta de escritura no es la esperada")
    return f"'{coincide.group('usuario')}'@'{coincide.group('host')}'"


def _like_exacto(tabla: str) -> str:
    return tabla.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")


def _otorgar(
    conectar: Conectar,
    env: Mapping[str, str],
    usuario: str,
    clave: str,
    destinatario: str,
    falta: Mapping[str, set[str]],
) -> tuple[list[str], list[str]]:
    """Da los permisos que faltan. Devuelve (tablas con permiso nuevo, tablas que no existen)."""
    base = env.get("MYSQL_DATABASE") or "motoshop2024"
    if not _IDENT.fullmatch(base):
        raise ValueError("nombre de base inesperado")
    aplicadas: list[str] = []
    inexistentes: list[str] = []
    con = _abrir(conectar, env, usuario, clave)
    try:
        cur = con.cursor()
        try:
            for tabla in sorted(falta):
                privs = sorted(falta[tabla])
                if not _IDENT.fullmatch(tabla) or not set(privs) <= PRIVILEGIOS_PERMITIDOS:
                    raise ValueError("permiso fuera de la lista permitida")
                cur.execute("SHOW TABLES LIKE %s", (_like_exacto(tabla),))
                if cur.fetchone() is None:
                    inexistentes.append(tabla)
                    continue
                cur.execute(
                    f"GRANT {', '.join(privs)} ON `{base}`.`{tabla}` TO {destinatario}"
                )
                aplicadas.append(tabla)
        finally:
            cur.close()
    finally:
        con.close()
    return aplicadas, inexistentes


def _describir(falta: Mapping[str, set[str]]) -> str:
    return "; ".join(f"{t}: {', '.join(sorted(p))}" for t, p in sorted(falta.items()))


def _sincronizar(
    log: logging.Logger, conectar: Conectar, env: Mapping[str, str], directorio: Path
) -> dict[str, Any]:
    esperados, ignorados = permisos_esperados(directorio)
    if ignorados:
        log.info("permisos: los aplica el operador, no este paso: %s", ", ".join(ignorados))
    usuario_app = env.get("MYSQL_APP_WRITER_USER") or "app_writer"
    if usuario_app.lower() != "app_writer":
        return {"estado": "omitido", "detalle": "el usuario de escritura no es app_writer"}
    clave_app = env.get("MYSQL_APP_WRITER_PASSWORD", "")

    cuenta, actuales = _leer_permisos(conectar, env, usuario_app, clave_app)
    base = env.get("MYSQL_DATABASE") or "motoshop2024"
    falta = faltantes(esperados, actuales, base)
    if not falta:
        log.info("permisos: app_writer ya tiene los de %d tablas", len(esperados))
        return {"estado": "ok"}
    log.info("permisos: a app_writer le faltan %s", _describir(falta))
    destinatario = _destinatario(cuenta, usuario_app)

    for usuario, clave, origen in candidatos_admin(env, usuario_app):
        try:
            aplicadas, inexistentes = _otorgar(
                conectar, env, usuario, clave, destinatario, falta
            )
        except Exception as exc:
            codigo = _codigo_mysql(exc)
            if codigo in _SIN_PERMISO:
                log.info(
                    "permisos: el usuario de %s no puede dar permisos (MySQL %s)", origen, codigo
                )
                continue
            raise
        if inexistentes:
            log.info("permisos: no existen en esta base, se saltan: %s", ", ".join(inexistentes))
        _, despues = _leer_permisos(conectar, env, usuario_app, clave_app)
        pendientes = {t: p for t, p in esperados.items() if t not in inexistentes}
        sigue = faltantes(pendientes, despues, base)
        estado = "ok" if not sigue else "incompleto"
        log.info(
            "permisos: %s con el usuario de %s; nuevos en %s%s",
            estado,
            origen,
            ", ".join(aplicadas) or "ninguna tabla",
            f"; siguen faltando {_describir(sigue)}" if sigue else "",
        )
        return {
            "estado": estado,
            "faltan": sorted(sigue),
            "aplicadas": aplicadas,
            "inexistentes": inexistentes,
            "admin": origen,
        }

    log.warning(
        "permisos: ningún usuario del .env puede dar permisos. Agrega MYSQL_ROOT_PASSWORD "
        "al .env (o aplica a mano los archivos de infra/migrations) y reinicia la API."
    )
    return {"estado": "sin_credencial", "faltan": sorted(falta)}


def sincronizar(
    log: logging.Logger | None = None,
    *,
    conectar: Conectar | None = None,
    env: Mapping[str, str] | None = None,
    directorio: Path = MIGRATIONS,
    estado: Path | None = ESTADO,
) -> dict[str, Any]:
    """Aplica los permisos que falten. Nunca lanza: el arranque sigue pase lo que pase."""
    log = log or logging.getLogger("db_grants")
    resultado: dict[str, Any] = {"estado": "error", "faltan": []}
    if os.environ.get(ENV_OMITIR):
        log.info("permisos: %s presente, no se revisan", ENV_OMITIR)
        return {"estado": "omitido", "faltan": []}
    try:
        variables = env if env is not None else leer_env(_rutas_env(), os.environ)
        resultado.update(_sincronizar(log, conectar or _conectar_pymysql, variables, directorio))
    except Exception as exc:
        codigo = _codigo_mysql(exc)
        resultado["detalle"] = f"{type(exc).__name__}" + (f" (MySQL {codigo})" if codigo else "")
        log.warning(
            "permisos: no se pudieron revisar (%s); la API arranca igual", resultado["detalle"]
        )
    resultado["fecha"] = datetime.now(UTC).isoformat(timespec="seconds")
    if estado is not None:
        try:
            estado.parent.mkdir(parents=True, exist_ok=True)
            estado.write_text(json.dumps(resultado, ensure_ascii=False), encoding="utf-8")
        except OSError:
            log.warning("permisos: no pude escribir %s", estado)
    return resultado


def main() -> int:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG_FILE, maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(message)s"))
    log = logging.getLogger("db_grants")
    log.handlers[:] = [handler]
    if sys.stdout is not None:
        log.addHandler(logging.StreamHandler(sys.stdout))
    log.setLevel(logging.INFO)
    resultado = sincronizar(log)
    log.info("permisos: estado=%s", resultado["estado"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
