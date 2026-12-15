"""Consulta de comprobantes de egreso (SgHermes S02 / CE) — Movimientos → Egresos.

Cubre:
- la combinación de fuentes: ventana en vivo (MySQL) + respaldo (silver), y
  qué pasa si la MySQL falla o el respaldo todavía no trae egresos;
- el resumen: anulados fuera de los totales, meses sin egresos en cero,
  repartos por tipo (grupo PUC), cuenta, origen (caja/banco) y tercero;
- las consultas reales: MySQL (contra SQLite) y DuckDB;
- el router: módulo ``erp-cash`` + rol admin/gerente, y los rangos.

Las filas imitan lo que SgHermes escribe (MasVital, CE 2 de 2026-06-12):
débito a 519525 (aseo y cafetería), crédito a 11050501 (caja).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import duckdb
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from motoshop_api.auth.jwt import create_access_token
from motoshop_api.auth.module_access import require_route_module
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User, _users_cache
from motoshop_api.erp.cash import egresos_lectura as el
from motoshop_api.erp.cash.router import lector_egresos
from motoshop_api.erp.cash.router import router as cash_router
from motoshop_api.erp.guards import require_erp_tenant
from motoshop_api.tenants import Tenant, TenantErpConfig, _tenants_cache


def _egreso(numero, fecha, total, *, estado="B", lineas=None, fuente="respaldo", hora=10):
    egreso = el.Egreso(
        numero=numero,
        prefijo="CE",
        fecha_hora=datetime(fecha.year, fecha.month, fecha.day, hora, 0),
        fecha=fecha,
        nit="100",
        tercero="FAMILIA MASVITAL",
        concepto="COMPRA UTENCILIOS",
        total=Decimal(str(total)),
        forma_pago="",
        caja="",
        estado=estado,
        fuente=fuente,
    )
    egreso.lineas = lineas if lineas is not None else [
        el.Linea(1, "519525", "Elementos de aseo y cafetería", "", Decimal(str(total)),
                 Decimal("0"), "100"),
        el.Linea(2, "11050501", "Caja general", "", Decimal("0"), Decimal(str(total)), "100"),
    ]
    return egreso


class _Lector:
    def __init__(self, vivo=(), respaldo=(), *, disponible=True, falla_vivo=None,
                 sin_respaldo=False):
        self.vivo = list(vivo)
        self.respaldo = list(respaldo)
        self.disponible = disponible
        self.falla_vivo = falla_vivo
        self.sin_respaldo = sin_respaldo
        self.llamadas: list[tuple[str, date, date]] = []

    def vivo_disponible(self):
        return self.disponible

    def leer_vivo(self, desde, hasta):
        self.llamadas.append(("vivo", desde, hasta))
        if self.falla_vivo:
            raise self.falla_vivo
        return [e for e in self.vivo if desde <= e.fecha <= hasta]

    def leer_respaldo(self, desde, hasta):
        self.llamadas.append(("respaldo", desde, hasta))
        if self.sin_respaldo:
            raise el.RespaldoSinEgresos("Table silver_fact_egresos does not exist")
        return [e for e in self.respaldo if desde <= e.fecha <= hasta]


HOY = date(2026, 12, 15)
VENTANA = date(2026, 12, 13)


# ─── combinación de fuentes ────────────────────────────────────────────


def test_rango_que_cruza_la_ventana_lee_vivo_y_respaldo_sin_solaparse():
    lector = _Lector(
        vivo=[_egreso("41", date(2026, 12, 14), 7000, fuente="en_vivo")],
        respaldo=[_egreso("40", date(2026, 12, 2), 52400)],
    )

    carga = el.cargar_egresos(lector, date(2026, 12, 1), HOY, inicio_ventana=VENTANA)

    assert lector.llamadas == [
        ("vivo", VENTANA, HOY),
        ("respaldo", date(2026, 12, 1), date(2026, 12, 12)),
    ]
    assert carga.fuente == "mixto"
    assert carga.aviso is None
    assert [e.numero for e in carga.egresos] == ["41", "40"]  # más reciente primero


def test_rango_viejo_solo_lee_el_respaldo():
    lector = _Lector(respaldo=[_egreso("3", date(2026, 6, 13), 7020)])

    carga = el.cargar_egresos(lector, date(2026, 6, 1), date(2026, 6, 30), inicio_ventana=VENTANA)

    assert lector.llamadas == [("respaldo", date(2026, 6, 1), date(2026, 6, 30))]
    assert carga.fuente == "respaldo"
    assert carga.aviso is None


def test_mysql_caida_usa_el_respaldo_para_todo_el_rango_y_avisa():
    lector = _Lector(
        respaldo=[_egreso("41", date(2026, 12, 14), 7000)],
        falla_vivo=RuntimeError("Lost connection"),
    )

    carga = el.cargar_egresos(lector, date(2026, 12, 1), HOY, inicio_ventana=VENTANA)

    assert lector.llamadas[-1] == ("respaldo", date(2026, 12, 1), HOY)
    assert carga.fuente == "respaldo"
    assert carga.aviso == el.AVISO_SIN_PC
    assert [e.numero for e in carga.egresos] == ["41"]


def test_sin_mysql_en_este_proceso_tambien_cae_al_respaldo():
    lector = _Lector(respaldo=[_egreso("41", date(2026, 12, 14), 7000)], disponible=False)

    carga = el.cargar_egresos(lector, VENTANA, HOY, inicio_ventana=VENTANA)

    assert lector.llamadas == [("respaldo", VENTANA, HOY)]
    assert carga.aviso == el.AVISO_SIN_PC


def test_respaldo_sin_tablas_avisa_que_faltan_los_dias_viejos():
    lector = _Lector(vivo=[_egreso("41", date(2026, 12, 14), 7000)], sin_respaldo=True)

    carga = el.cargar_egresos(lector, date(2026, 12, 1), HOY, inicio_ventana=VENTANA)

    assert carga.fuente == "en_vivo"
    assert carga.aviso == el.AVISO_RESPALDO_PARCIAL.format(dia="2026-12-13")
    assert [e.numero for e in carga.egresos] == ["41"]


def test_sin_pc_y_sin_respaldo_responde_vacio_con_aviso():
    lector = _Lector(disponible=False, sin_respaldo=True)

    carga = el.cargar_egresos(lector, date(2026, 12, 1), HOY, inicio_ventana=VENTANA)

    assert carga.egresos == []
    assert carga.aviso == f"{el.AVISO_SIN_PC} {el.AVISO_RESPALDO_VACIO}"


# ─── normalización y resumen ───────────────────────────────────────────


def test_numero_repetido_se_cuenta_una_sola_vez():
    encabezados = [
        {"numero": "7", "fecha_hora": datetime(2026, 12, 1, 9), "total": 1000, "estado": "B"},
        {"numero": "7", "fecha_hora": datetime(2026, 12, 1, 11), "total": 1500, "estado": "B"},
        {"numero": "8", "fecha_hora": "0000-00-00 00:00:00", "total": 99, "estado": "B"},
    ]

    egresos = el.egresos_desde_filas(encabezados, [], fuente="en_vivo")

    assert [(e.numero, e.total) for e in egresos] == [("7", Decimal("1500.00"))]


def test_resumen_excluye_anulados_y_llena_los_meses_vacios():
    egresos = [
        _egreso("1", date(2026, 10, 3), 83700),
        _egreso("2", date(2026, 10, 9), 52400),
        _egreso("3", date(2026, 12, 2), 7020),
        _egreso("4", date(2026, 12, 5), 99999, estado="A"),
    ]

    resumen = el.resumir(egresos, date(2026, 10, 1), date(2026, 12, 15))

    assert resumen["totales"] == {
        "documentos": 3,
        "anulados": 1,
        "total": "143120.00",
        "promedio": "47706.67",
    }
    assert resumen["por_mes"] == [
        {"mes": "2026-10", "documentos": 2, "anulados": 0, "total": "136100.00"},
        {"mes": "2026-11", "documentos": 0, "anulados": 0, "total": "0.00"},
        {"mes": "2026-12", "documentos": 1, "anulados": 1, "total": "7020.00"},
    ]
    assert resumen["por_grupo"] == [
        {"grupo": "51", "nombre": "Gastos de administración", "documentos": 3,
         "total": "143120.00"},
    ]
    assert resumen["por_origen"] == [
        {"tipo": "caja", "cuenta": "11050501", "nombre": "Caja general", "documentos": 3,
         "total": "143120.00"},
    ]
    assert resumen["por_tercero"][0]["nombre"] == "FAMILIA MASVITAL"


def test_resumen_reparte_por_cuenta_y_marca_los_que_no_tienen_detalle():
    pago_proveedor = _egreso("5", date(2026, 12, 3), 500000, lineas=[
        el.Linea(1, "220505", "Proveedores nacionales", "", Decimal("500000"), Decimal("0"), "9"),
        el.Linea(2, "11100501", "Bancolombia", "", Decimal("0"), Decimal("500000"), "9"),
    ])
    sin_lineas = _egreso("6", date(2026, 12, 4), 1000, lineas=[])

    resumen = el.resumir(
        [pago_proveedor, sin_lineas, _egreso("7", date(2026, 12, 5), 2000)],
        date(2026, 12, 1), date(2026, 12, 31),
    )

    assert [(g["grupo"], g["total"]) for g in resumen["por_grupo"]] == [
        ("22", "500000.00"), ("51", "2000.00"), ("", "1000.00"),
    ]
    assert resumen["por_grupo"][0]["nombre"] == "Proveedores"
    assert [(o["tipo"], o["total"]) for o in resumen["por_origen"]] == [
        ("banco", "500000.00"), ("caja", "2000.00"), ("sin_detalle", "1000.00"),
    ]


def test_egreso_a_json_trae_la_cuenta_y_el_origen_principales():
    datos = el.egreso_a_json(_egreso("2", date(2026, 6, 12), 52400, fuente="en_vivo"))

    assert datos["documento"] == "CE2"
    assert datos["fecha"] == "2026-06-12"
    assert datos["hora"] == "10:00"
    assert datos["total"] == "52400.00"
    assert datos["anulado"] is False
    assert (datos["cuenta"], datos["grupo"], datos["grupo_nombre"]) == (
        "519525", "51", "Gastos de administración",
    )
    assert (datos["origen_cuenta"], datos["origen_tipo"]) == ("11050501", "caja")
    assert datos["lineas"][0] == {
        "item": 1, "cuenta": "519525", "nombre_cuenta": "Elementos de aseo y cafetería",
        "detalle": "", "debito": "52400.00", "credito": "0.00", "nit": "100",
    }


# ─── consultas reales ──────────────────────────────────────────────────


@pytest.fixture
def mysql_simulada():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE comprobantes (numegr TEXT, codclas TEXT, preegr TEXT, "
            "fecegr TEXT, nitter TEXT, cliegr TEXT, obsegr TEXT, totegr REAL, "
            "codpag TEXT, codcaj TEXT, estegr TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE detcuentas (numnum TEXT, codclas TEXT, numite INTEGER, "
            "codcue TEXT, detcue TEXT, valdeb REAL, valhab REAL, nitter TEXT)"
        ))
        conn.execute(text("CREATE TABLE cuentaspuc (codcue TEXT PRIMARY KEY, nomcue TEXT)"))
        conn.execute(text(
            "INSERT INTO comprobantes VALUES "
            "('41','S02','CE','2026-12-14 09:30:00','100','FAMILIA MASVITAL',"
            "'PAGO FLETE',83700,'','','B'),"
            "('42','S02','CE','2026-12-15 17:05:00','100','FAMILIA MASVITAL',"
            "'ASEO',7020,'','','A'),"
            "('40','S02','CE','2026-12-10 08:00:00','100','X','VIEJO',1,'','','B'),"
            "('41','S03','CI','2026-12-14 09:30:00','100','INGRESO','NO',5,'','','B')"
        ))
        conn.execute(text(
            "INSERT INTO detcuentas VALUES "
            "('41','S02',1,'523550','FLETE',83700,0,'100'),"
            "('41','S02',2,'11050501','PAGO FLETE',0,83700,'100'),"
            "('41','S03',1,'11050501','NO',5,0,'100'),"
            "('42','S02',1,'519525','ASEO',7020,0,'100'),"
            "('42','S02',2,'11050501','ASEO',0,7020,'100')"
        ))
        conn.execute(text(
            "INSERT INTO cuentaspuc VALUES ('523550','Transporte, fletes y acarreos'),"
            "('11050501','Caja general')"
        ))
    return engine


def test_lectura_en_vivo_filtra_por_clase_y_fechas(mysql_simulada):
    lector = el.LectorEgresosReal("masvital", engine_factory=lambda: mysql_simulada)

    egresos = lector.leer_vivo(date(2026, 12, 13), date(2026, 12, 15))

    por_numero = {e.numero: e for e in egresos}
    assert set(por_numero) == {"41", "42"}
    flete = por_numero["41"]
    assert flete.fuente == "en_vivo"
    assert flete.total == Decimal("83700.00")
    assert [(l.cuenta, l.nombre_cuenta, l.debito) for l in flete.lineas] == [
        ("523550", "Transporte, fletes y acarreos", Decimal("83700.00")),
        ("11050501", "Caja general", Decimal("0.00")),
    ]
    assert por_numero["42"].anulado is True
    # Sin nombre en cuentaspuc, la línea conserva su detalle.
    assert el.egreso_a_json(por_numero["42"])["nombre_cuenta"] == "ASEO"


def _silver_en_memoria(con):
    con.execute(
        "CREATE TABLE silver_fact_egresos (num_documento VARCHAR, cod_clase VARCHAR, "
        "prefijo VARCHAR, fecha_documento_ts TIMESTAMP, business_date DATE, "
        "nit_tercero VARCHAR, nombre_tercero VARCHAR, concepto VARCHAR, subtotal DOUBLE, "
        "total DOUBLE, cod_formapago VARCHAR, cod_caja VARCHAR, estado_documento VARCHAR)"
    )
    con.execute(
        "CREATE TABLE silver_fact_egresos_detalle (num_documento VARCHAR, cod_clase VARCHAR, "
        "prefijo VARCHAR, num_item INTEGER, cod_cuenta VARCHAR, nombre_cuenta VARCHAR, "
        "detalle VARCHAR, debito DOUBLE, credito DOUBLE, nit_tercero VARCHAR, "
        "business_date DATE)"
    )
    con.execute(
        "INSERT INTO silver_fact_egresos VALUES "
        "('2','S02','CE','2026-06-12 12:25:53','2026-06-12','100','FAMILIA MASVITAL',"
        "'COMPRA UTENCILIOS',52400,52400,'','','B'),"
        "('9','S02','CE','2026-07-01 08:00:00','2026-07-01','100','X','FUERA',1,1,'','','B')"
    )
    con.execute(
        "INSERT INTO silver_fact_egresos_detalle VALUES "
        "('2','S02','CE',1,'519525','Elementos de aseo y cafetería','',52400,0,'100',"
        "'2026-06-12'),"
        "('2','S02','CE',2,'11050501','Caja general','',0,52400,'100','2026-06-12')"
    )


def test_lectura_del_respaldo_usa_el_silver():
    con = duckdb.connect(":memory:")
    _silver_en_memoria(con)

    def consulta(sql, params):
        cursor = con.execute(sql, params)
        columnas = [d[0] for d in cursor.description]
        return [dict(zip(columnas, fila)) for fila in cursor.fetchall()]

    lector = el.LectorEgresosReal("masvital", consulta_respaldo=consulta)
    egresos = lector.leer_respaldo(date(2026, 6, 1), date(2026, 6, 30))

    assert [e.numero for e in egresos] == ["2"]
    assert egresos[0].fuente == "respaldo"
    assert egresos[0].fecha_hora == datetime(2026, 6, 12, 12, 25, 53)
    assert [l.cuenta for l in egresos[0].lineas] == ["519525", "11050501"]


def test_respaldo_sin_tablas_lanza_respaldo_sin_egresos():
    con = duckdb.connect(":memory:")

    def consulta(sql, params):
        return con.execute(sql, params).fetchall()

    lector = el.LectorEgresosReal("masvital", consulta_respaldo=consulta)
    with pytest.raises(el.RespaldoSinEgresos):
        lector.leer_respaldo(date(2026, 6, 1), date(2026, 6, 30))


# ─── router: permisos y rangos ─────────────────────────────────────────


def _user(username, role, allowed_modules) -> User:
    return User(
        username=username,
        hashed_password="x",
        email=f"{username}@test.com",
        role=role,
        tenants_allowed=["masvital"],
        allowed_modules=allowed_modules,
        source="supabase",
    )


@pytest.fixture(autouse=True)
def _tenant():
    _tenants_cache.clear()
    tenant = Tenant(
        id="masvital",
        nombre="MasVital",
        r2_object_key="masvital_gold.duckdb",
        local_db_path="/tmp/masvital_gold.duckdb",
    )
    tenant.erp = TenantErpConfig(enabled=True, empresa="E01")
    _tenants_cache["masvital"] = tenant
    yield
    _tenants_cache.clear()
    _users_cache.clear()


def _cliente(lector) -> TestClient:
    app = FastAPI()
    app.include_router(cash_router, prefix="/api", dependencies=[Depends(require_route_module)])
    app.dependency_overrides[get_tenant] = lambda: "masvital"
    app.dependency_overrides[require_erp_tenant] = lambda: _tenants_cache["masvital"]
    app.dependency_overrides[lector_egresos] = lambda: lector
    return TestClient(app)


def _headers(role, username, modules) -> dict:
    _users_cache[username] = _user(username, role, list(modules))
    token = create_access_token(username, role, ["masvital"])
    return {"Authorization": f"Bearer {token}", "X-Tenant": "masvital"}


def _lector_del_mes():
    hoy = el_hoy()
    return _Lector(
        vivo=[_egreso("41", hoy, 7000, fuente="en_vivo")],
        respaldo=[_egreso("40", hoy.replace(day=1), 52400)] if hoy.day > 3 else [],
    )


def el_hoy() -> date:
    from motoshop_api.metrics.mysql_live_sales import hoy_bogota

    return hoy_bogota()


def test_gerente_con_erp_cash_ve_los_egresos_del_mes_por_defecto():
    lector = _lector_del_mes()
    cliente = _cliente(lector)

    respuesta = cliente.get(
        "/api/erp/cash/egresos", headers=_headers("gerente", "ger1", ("erp-cash",))
    )

    assert respuesta.status_code == 200, respuesta.text
    cuerpo = respuesta.json()
    hoy = el_hoy()
    assert cuerpo["desde"] == hoy.replace(day=1).isoformat()
    assert cuerpo["hasta"] == hoy.isoformat()
    assert cuerpo["egresos"][0]["documento"] == "CE41"
    assert cuerpo["resumen"]["totales"]["documentos"] == len(cuerpo["egresos"])
    assert cuerpo["truncado"] is False


def test_limit_corta_la_lista_pero_no_el_resumen():
    hoy = el_hoy()
    lector = _Lector(vivo=[
        _egreso("41", hoy, 7000, fuente="en_vivo", hora=9),
        _egreso("42", hoy, 3000, fuente="en_vivo", hora=11),
    ])
    cliente = _cliente(lector)

    respuesta = cliente.get(
        "/api/erp/cash/egresos",
        params={"desde": hoy.isoformat(), "hasta": hoy.isoformat(), "limit": 1},
        headers=_headers("admin", "adm", ()),
    )

    cuerpo = respuesta.json()
    assert [e["numero"] for e in cuerpo["egresos"]] == ["42"]
    assert cuerpo["truncado"] is True
    assert cuerpo["total_documentos"] == 2
    assert cuerpo["resumen"]["totales"]["total"] == "10000.00"


def test_resumen_por_defecto_cubre_doce_meses():
    cliente = _cliente(_lector_del_mes())

    respuesta = cliente.get(
        "/api/erp/cash/egresos/resumen", headers=_headers("gerente", "ger1", ("erp-cash",))
    )

    assert respuesta.status_code == 200, respuesta.text
    cuerpo = respuesta.json()
    assert len(cuerpo["por_mes"]) == 12
    assert cuerpo["por_mes"][-1]["mes"] == el_hoy().strftime("%Y-%m")
    assert "egresos" not in cuerpo


def test_vendedor_con_erp_cash_no_ve_los_egresos():
    cliente = _cliente(_lector_del_mes())

    respuesta = cliente.get(
        "/api/erp/cash/egresos", headers=_headers("vendedor", "caj1", ("erp-cash",))
    )

    assert respuesta.status_code == 403
    assert "egreso" in respuesta.json()["detail"]


def test_gerente_sin_erp_cash_no_entra():
    lector = _lector_del_mes()
    cliente = _cliente(lector)

    respuesta = cliente.get(
        "/api/erp/cash/egresos/resumen",
        headers=_headers("gerente", "ger2", ("ventas-summary",)),
    )

    assert respuesta.status_code == 403
    assert lector.llamadas == []


@pytest.mark.parametrize(
    "params",
    [
        {"desde": "2026-12-10", "hasta": "2026-12-01"},
        {"desde": "2025-01-01", "hasta": "2026-12-01"},
    ],
)
def test_rangos_invalidos_son_422(params):
    cliente = _cliente(_Lector())

    respuesta = cliente.get(
        "/api/erp/cash/egresos", params=params, headers=_headers("admin", "adm", ())
    )

    assert respuesta.status_code == 422


def test_las_rutas_estan_en_la_matriz_con_erp_cash():
    from motoshop_api.auth.module_access import route_modules

    assert route_modules("GET", "/api/erp/cash/egresos") == ("erp-cash",)
    assert route_modules("GET", "/api/erp/cash/egresos/resumen") == ("erp-cash",)
