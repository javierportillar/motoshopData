"""Gastos del balance desde los egresos de SgHermes + lo cargado a mano."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from motoshop_api.erp.cash.egresos_lectura import Carga, Egreso, Linea
from motoshop_api.gastos import fuentes
from motoshop_api.gastos import router as gastos_router  # noqa: F401 — registra rutas
from motoshop_api.gastos.clasificacion import (
    MOTIVO_COSTO,
    MOTIVO_DUENOS,
    MOTIVO_MISMA_CUENTA,
    MOTIVO_SIN_CUENTA,
    MOTIVO_TERCERO,
    MOTIVO_TRASLADO,
    clasificar_cuenta,
)
from motoshop_api.tenants import Tenant, _tenants_cache


@pytest.fixture(autouse=True)
def _sin_cache():
    fuentes.limpiar_cache()
    yield
    fuentes.limpiar_cache()


@pytest.fixture()
def tenant_masvital():
    _tenants_cache["masvital"] = Tenant(
        id="masvital",
        nombre="MasVital",
        r2_object_key="masvital.duckdb",
        local_db_path="/tmp/masvital.duckdb",
    )
    yield
    _tenants_cache.pop("masvital", None)


# ─── clasificación por cuenta débito ───────────────────────────────────


@pytest.mark.parametrize(
    ("cuenta", "nombre", "tipo", "categoria"),
    [
        # Visto en MasVital: aseo pagado a "FAMILIA MASVITAL" sigue siendo gasto.
        ("519525", "ELEMENTOS DE ASEO Y CAFETERIA", "gasto", "otros"),
        ("513530", "ENERGIA ELECTRICA", "gasto", "servicios"),
        ("513535", "TELEFONO", "gasto", "servicios"),
        ("512010", "CONSTRUCCIONES Y EDIFICACIONES", "gasto", "arriendo"),
        ("510506", "SUELDOS", "gasto", "nomina"),
        ("511025", "ASESORIA JURIDICA", "gasto", "nomina"),
        ("523560", "PUBLICIDAD, PROPAGANDA Y PROMOCION", "gasto", "marketing"),
        ("519535", "COMBUSTIBLES Y LUBRICANTES", "gasto", "combustible"),
        ("519530", "UTILES, PAPELERIA Y FOTOCOPIAS", "gasto", "papeleria"),
        ("514505", "CONSTRUCCIONES Y EDIFICACIONES", "gasto", "mantenimiento"),
        ("519595", "OTROS", "gasto", "otros"),
        ("530505", "GASTOS BANCARIOS", "gasto", "otros"),
        ("250505", "SALARIOS POR PAGAR", "gasto", "nomina"),
        ("237005", "APORTES A EPS", "gasto", "nomina"),
        ("241205", "INDUSTRIA Y COMERCIO", "gasto", "impuestos"),
        # Subcuenta propia del negocio: el nombre decide la categoría.
        ("519599", "PAGO INTERNET LOCAL", "gasto", "servicios"),
        ("220505", "PROVEEDORES NACIONALES", "no_gasto", None),
        ("143501", "MERCANCIAS NO FABRICADAS", "no_gasto", None),
        ("620505", "COMPRAS DE MERCANCIA", "no_gasto", None),
        ("111005", "BANCOS NACIONALES", "no_gasto", None),
        ("133005", "ANTICIPOS A PROVEEDORES", "no_gasto", None),
        ("210505", "BANCOS NACIONALES", "no_gasto", None),
        ("152405", "EQUIPO DE OFICINA", "no_gasto", None),
        ("310505", "CAPITAL", "no_gasto", None),
        ("235505", "DEUDAS CON SOCIOS", "no_gasto", None),
        ("236540", "RETENCION EN LA FUENTE COMPRAS", "no_gasto", None),
        ("240801", "IVA POR PAGAR", "no_gasto", None),
        ("233595", "OTROS COSTOS Y GASTOS POR PAGAR", "por_clasificar", None),
        ("280505", "ANTICIPOS DE CLIENTES", "por_clasificar", None),
        ("417505", "DEVOLUCIONES EN VENTAS", "por_clasificar", None),
    ],
)
def test_clasificacion_por_defecto(cuenta, nombre, tipo, categoria) -> None:
    clas = clasificar_cuenta(cuenta, nombre)
    assert (clas.tipo, clas.categoria) == (tipo, categoria)
    assert clas.regla == "defecto"


def test_motivos_de_lo_que_no_es_gasto() -> None:
    assert clasificar_cuenta("220505").motivo == MOTIVO_COSTO
    assert clasificar_cuenta("111005").motivo == MOTIVO_TRASLADO
    assert clasificar_cuenta("370505").motivo == MOTIVO_DUENOS
    assert clasificar_cuenta("").motivo == MOTIVO_SIN_CUENTA


def test_reglas_del_negocio_ganan_y_el_prefijo_mas_largo_manda() -> None:
    reglas = {"2335": "servicios", "51": "no_gasto", "519525": "otros", "1105": "arriendo"}
    assert clasificar_cuenta("233595", "", reglas).categoria == "servicios"
    assert clasificar_cuenta("233595", "", reglas).regla == "usuario"
    assert clasificar_cuenta("513530", "ENERGIA", reglas).tipo == "no_gasto"
    assert clasificar_cuenta("519525", "ASEO", reglas).categoria == "otros"
    # Una regla con un valor que ya no existe no rompe: vuelve al defecto.
    assert clasificar_cuenta("220505", "", {"22": "inexistente"}).tipo == "no_gasto"


# ─── agrupación y combinación ──────────────────────────────────────────


def _egreso(
    numero, dia, lineas, *, estado="B", total=None, nit="100", tercero="FAMILIA MASVITAL"
) -> Egreso:
    lineas_obj = [
        Linea(item=i, cuenta=c, nombre_cuenta=n, detalle="", debito=Decimal(d),
              credito=Decimal(h), nit="100")
        for i, (c, n, d, h) in enumerate(lineas, start=1)
    ]
    suma = sum((linea.debito for linea in lineas_obj), Decimal("0"))
    return Egreso(
        numero=numero, prefijo="CE", fecha_hora=None, fecha=dia, nit=nit,
        tercero=tercero, concepto="", total=Decimal(total) if total else suma,
        forma_pago="", caja="", estado=estado, fuente="respaldo", lineas=lineas_obj,
    )


EGRESOS = [
    _egreso("1", date(2026, 11, 3), [("519525", "ELEMENTOS DE ASEO", "50000", "0"),
                                     ("110505", "CAJA GENERAL", "0", "50000")]),
    _egreso("2", date(2026, 11, 5), [("512010", "ARRIENDO LOCAL", "2500000", "0"),
                                     ("111005", "BANCOS", "0", "2500000")]),
    _egreso("3", date(2026, 11, 9), [("220505", "PROVEEDORES", "1000000", "0"),
                                     ("110505", "CAJA GENERAL", "0", "1000000")]),
    _egreso("4", date(2026, 11, 9), [("513530", "ENERGIA", "300000", "0")], estado="A"),
    _egreso("5", date(2026, 12, 2), [], total="30000"),
    _egreso("6", date(2026, 12, 4), [("513530", "ENERGIA", "200000", "0"),
                                     ("240801", "IVA", "38000", "0"),
                                     ("110505", "CAJA", "0", "238000")]),
]


def test_agrupar_suma_lineas_debito_y_omite_anulados() -> None:
    agrupado = fuentes.agrupar_egresos(EGRESOS, {})
    assert agrupado.por_mes_categoria["2026-11"] == {
        "otros": Decimal("50000"), "arriendo": Decimal("2500000"),
    }
    assert agrupado.no_gasto_por_mes["2026-11"] == Decimal("1000000")
    assert agrupado.por_mes_categoria["2026-12"] == {"servicios": Decimal("200000")}
    assert agrupado.no_gasto_por_mes["2026-12"] == Decimal("38000")
    assert agrupado.por_clasificar_por_mes["2026-12"] == Decimal("30000")
    # El anulado (CE 4) no aparece en ninguna cuenta.
    assert agrupado.cuentas["513530"].total == Decimal("200000")
    assert agrupado.cuentas[""].clasificacion.motivo == MOTIVO_SIN_CUENTA
    assert agrupado.cuentas[""].editable is False
    assert agrupado.cuentas["513530"].editable is True


LUX = "890301884"

# Vistos en MasVital: egresos que salen y entran a la misma caja (CE38: pedido
# de agua a Gaseosas Lux; CE39: compra de plásticos), un pedido de gaseosas
# registrado como flete (CE43, 523550) y un traslado real de banco a caja.
EGRESOS_CAJA = [
    _egreso("38", date(2026, 10, 19), [("11050501", "CAJA GENERAL", "14000", "0"),
                                       ("11050501", "CAJA GENERAL", "0", "14000")],
            nit=LUX, tercero="GASESOSAS LUX SAS"),
    _egreso("39", date(2026, 10, 20), [("11050501", "", "14300", "0"),
                                       ("11050501", "", "0", "14300")],
            nit="59312669", tercero="JENNY  ARMERO"),
    _egreso("43", date(2026, 11, 3), [("523550", "TRANSPORTE, FLETES Y ACARREOS", "44499", "0"),
                                      ("11050501", "CAJA GENERAL", "0", "44499")],
            nit=LUX, tercero="GASESOSAS LUX SAS"),
    _egreso("47", date(2026, 11, 12), [("523550", "TRANSPORTE, FLETES Y ACARREOS", "44900", "0"),
                                       ("11050501", "CAJA GENERAL", "0", "44900")],
            nit="777", tercero="yen  alimentos"),
    _egreso("50", date(2026, 11, 20), [("11050501", "CAJA GENERAL", "500000", "0"),
                                       ("111005", "BANCOS", "0", "500000")], nit=""),
]


def test_lo_que_sale_y_entra_a_la_misma_caja_queda_por_clasificar() -> None:
    agrupado = fuentes.agrupar_egresos(EGRESOS_CAJA, {})
    assert agrupado.por_clasificar_por_mes["2026-10"] == Decimal("28300")
    misma = agrupado.cuentas["misma:11050501"]
    assert misma.cuenta == "11050501"
    assert misma.nombre == "CAJA GENERAL"
    assert misma.clasificacion.motivo == MOTIVO_MISMA_CUENTA
    assert misma.editable is False  # una regla de cuenta no sirve: va por tercero
    # El traslado real de banco a caja sigue sin ser gasto, en su propia fila.
    traslado = agrupado.cuentas["11050501"]
    assert traslado.clasificacion.motivo == MOTIVO_TRASLADO
    assert traslado.total == Decimal("500000")
    assert agrupado.terceros["59312669"].por_clasificar_por_mes == {"2026-10": Decimal("14300")}
    # Sin NIT no hay fila de tercero.
    assert "" not in agrupado.terceros


def test_cuenta_lo_que_cada_cuenta_recibe_neto() -> None:
    egreso = _egreso("9", date(2026, 11, 2), [("11050501", "CAJA", "100", "0"),
                                              ("523550", "FLETES", "50", "0"),
                                              ("11050501", "CAJA", "0", "150")])
    agrupado = fuentes.agrupar_egresos([egreso], {})
    assert agrupado.por_mes_categoria["2026-11"] == {"transporte": Decimal("50")}
    assert agrupado.por_clasificar_por_mes == {}
    assert set(agrupado.cuentas) == {"523550"}


def test_la_regla_del_tercero_gana_sobre_la_cuenta() -> None:
    agrupado = fuentes.agrupar_egresos(
        EGRESOS_CAJA, {"523550": "transporte"}, {LUX: "no_gasto", "59312669": "otros"}
    )
    # Los pedidos de Lux (en caja→caja y en "fletes") no son gasto: mercancía.
    assert agrupado.no_gasto_por_mes["2026-10"] == Decimal("14000")
    assert agrupado.no_gasto_por_mes["2026-11"] == Decimal("544499")
    assert agrupado.por_mes_categoria["2026-10"] == {"otros": Decimal("14300")}
    # El flete real de otro tercero sigue en transporte.
    assert agrupado.por_mes_categoria["2026-11"] == {"transporte": Decimal("44900")}
    assert "2026-10" not in agrupado.por_clasificar_por_mes
    # Lo que decide un tercero no se suma en las cuentas.
    assert agrupado.cuentas["523550"].total == Decimal("44900")
    assert "misma:11050501" not in agrupado.cuentas
    lux = agrupado.terceros[LUX]
    assert lux.regla == "no_gasto"
    assert lux.clasificacion.motivo == MOTIVO_TERCERO
    assert lux.total == Decimal("58499")
    assert lux.por_mes == {"2026-10": Decimal("14000"), "2026-11": Decimal("44499")}
    assert lux.por_clasificar_por_mes == {}
    assert fuentes.tercero_a_json(lux)["valor"] == "no_gasto"
    assert fuentes.tercero_a_json(agrupado.terceros["777"])["valor"] is None


def test_una_regla_de_tercero_invalida_no_rompe() -> None:
    agrupado = fuentes.agrupar_egresos(EGRESOS_CAJA, {}, {LUX: "inexistente"})
    assert agrupado.terceros[LUX].regla is None
    assert agrupado.por_mes_categoria["2026-11"]["transporte"] == Decimal("89399")


def test_combinar_usa_una_sola_fuente_por_mes_y_categoria() -> None:
    agrupado = fuentes.agrupar_egresos(EGRESOS, {})
    manual = fuentes.manuales_por_mes([
        {"mes": "2026-10", "categoria": "arriendo", "monto": 2500000},
        {"mes": "2026-11", "categoria": "arriendo", "monto": 2500000},
        {"mes": "2026-11", "categoria": "nomina", "monto": 5000000},
        {"mes": "2026-12", "categoria": "nomina", "monto": 5000000},
    ])
    meses = fuentes.combinar(
        ["2026-10", "2026-11", "2026-12"], manual, agrupado, {"nomina": "manual"}
    )
    por_mes = {m["mes"]: {c["categoria"]: c for c in m["categorias"]} for m in meses}

    # Octubre: sin egresos → lo manual.
    assert por_mes["2026-10"]["arriendo"]["usa"] == "manual"
    # Noviembre: el arriendo está en los dos lados → SgHermes, no se suma doble.
    assert por_mes["2026-11"]["arriendo"]["usa"] == "sghermes"
    assert por_mes["2026-11"]["arriendo"]["monto"] == 2500000
    assert por_mes["2026-11"]["nomina"]["usa"] == "manual"
    total_nov = next(m for m in meses if m["mes"] == "2026-11")
    assert total_nov["total"] == 2500000 + 50000 + 5000000
    assert total_nov["total_sghermes"] == 2550000
    assert total_nov["no_gasto"] == 1000000
    dic = next(m for m in meses if m["mes"] == "2026-12")
    assert dic["por_clasificar"] == 30000
    assert "mantenimiento" not in por_mes["2026-12"]


def test_fuente_sghermes_forzada_ignora_lo_manual_aunque_no_haya_egresos() -> None:
    assert fuentes.fuente_usada("sghermes", Decimal("0"), Decimal("100")) == "sghermes"
    assert fuentes.fuente_usada("manual", Decimal("50"), Decimal("0")) == "manual"
    assert fuentes.fuente_usada("auto", Decimal("0"), Decimal("0")) is None


def test_prorratear_reparte_el_mes_entre_sus_dias() -> None:
    diarios = fuentes.prorratear({"2026-12": Decimal("310000")}, "2026-12-01", "2026-12-15")
    assert len(diarios) == 15
    assert diarios["2026-12-01"] == 10000.0
    assert fuentes.prorratear({"2026-11": Decimal("0")}, "2026-11-01", "2026-11-30") == {}


def test_meses_entre_cruza_el_año() -> None:
    assert fuentes.meses_entre("2026-11-15", "2027-02") == [
        "2026-11", "2026-12", "2027-01", "2027-02",
    ]
    assert fuentes.mes_actual_menos(2, hoy=date(2027, 1, 20)) == "2026-11"


# ─── balance ───────────────────────────────────────────────────────────


def _kwargs(*, egresos=EGRESOS, manuales=None, reglas=None, falla=False):
    def cargador(tenant, desde, hasta):
        if falla:
            raise RuntimeError("sin respaldo")
        return Carga(
            egresos=[e for e in egresos if desde <= e.fecha <= hasta], fuente="respaldo"
        )

    return {
        "cargador": cargador,
        "leer_manuales": lambda tenant, desde, hasta: (manuales or [], True),
        "leer_reglas": lambda tenant: reglas or {"cuenta": {}, "categoria": {}},
        "hoy": date(2026, 12, 16),
    }


def test_gastos_del_balance_combina_y_prorratea() -> None:
    manuales = [{"mes": "2026-11", "categoria": "nomina", "monto": 3000000}]
    diarios, info = fuentes.gastos_del_balance(
        "masvital", "2026-11-01", "2026-11-30", **_kwargs(manuales=manuales)
    )
    assert round(sum(diarios.values())) == 2500000 + 50000 + 3000000
    assert round(sum(info["por_dia_sghermes"].values())) == 2550000
    assert round(sum(info["por_dia_manual"].values())) == 3000000
    assert info["fuente_egresos"] == "respaldo"
    assert info["aviso"] is None


def test_sin_egresos_el_balance_sigue_con_lo_manual() -> None:
    manuales = [{"mes": "2026-11", "categoria": "arriendo", "monto": 3000000}]
    diarios, info = fuentes.gastos_del_balance(
        "masvital", "2026-11-01", "2026-11-30", **_kwargs(manuales=manuales, falla=True)
    )
    assert round(sum(diarios.values())) == 3000000
    assert info["aviso"] == fuentes.AVISO_SIN_EGRESOS


def test_el_endpoint_de_balance_informa_las_fuentes(monkeypatch) -> None:
    from motoshop_api.metrics.router import _con_fuentes_de_gastos

    resultado = {"items": [{"date": "2026-12-01"}, {"date": "2026-12-02"}], "total_ventas": 1}
    info = {
        "por_dia_sghermes": {"2026-12-01": 100.0, "2026-12-02": 100.0, "2026-12-03": 100.0},
        "por_dia_manual": {"2026-12-01": 50.0},
        "por_clasificar": 30000.0,
        "fuente_egresos": "mixto",
        "aviso": None,
    }
    salida = _con_fuentes_de_gastos(resultado, info)
    # Sólo los días que trae el balance (el 3 no tiene ventas todavía).
    assert salida["gastos_fuentes"]["sghermes"] == 200.0
    assert salida["gastos_fuentes"]["manual"] == 50.0
    assert "gastos_fuentes" not in resultado  # no toca el dict cacheado


# ─── API ───────────────────────────────────────────────────────────────


def test_fuentes_endpoint(client, admin_token, tenant_masvital, monkeypatch) -> None:
    real = fuentes.calcular
    monkeypatch.setattr(
        fuentes, "calcular", lambda tenant, desde, hasta: real(tenant, desde, hasta, **_kwargs())
    )
    resp = client.get(
        "/api/gastos/fuentes?desde=2026-11&hasta=2026-12",
        headers={"Authorization": f"Bearer {admin_token}", "X-Tenant": "masvital"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [m["mes"] for m in body["meses"]] == ["2026-11", "2026-12"]
    # Lo por clasificar va primero; luego gastos y lo que no es gasto.
    assert body["cuentas"][0]["tipo"] == "por_clasificar"
    assert {c["cuenta"]: c["tipo"] for c in body["cuentas"]}["220505"] == "no_gasto"
    assert body["fuentes_categoria"]["arriendo"] == "auto"
    assert {c["clave"]: c["editable"] for c in body["cuentas"]}[""] is False
    assert body["terceros"][0]["nit"] == "100"
    assert body["terceros"][0]["valor"] is None


def test_fuentes_endpoint_valida_el_rango(client, admin_token, tenant_masvital) -> None:
    headers = {"Authorization": f"Bearer {admin_token}", "X-Tenant": "masvital"}
    assert client.get("/api/gastos/fuentes?desde=2026-13", headers=headers).status_code == 422
    assert client.get(
        "/api/gastos/fuentes?desde=2026-12&hasta=2026-01", headers=headers
    ).status_code == 422


def test_reglas_solo_admin_o_gerente(client, vendedor_token, tenant_masvital) -> None:
    resp = client.put(
        "/api/gastos/reglas",
        json={"tipo": "cuenta", "clave": "233595", "valor": "servicios"},
        headers={"Authorization": f"Bearer {vendedor_token}", "X-Tenant": "masvital"},
    )
    assert resp.status_code == 403


@pytest.mark.parametrize(
    ("payload", "esperado"),
    [
        ({"tipo": "cuenta", "clave": "233595", "valor": "servicios"},
         ("cuenta", "233595", "servicios")),
        ({"tipo": "cuenta", "clave": "233595", "valor": None}, ("cuenta", "233595", None)),
        ({"tipo": "categoria", "clave": "Nomina", "valor": "manual"},
         ("categoria", "nomina", "manual")),
        ({"tipo": "categoria", "clave": "nomina", "valor": "auto"}, ("categoria", "nomina", None)),
        ({"tipo": "tercero", "clave": " 890301884 ", "valor": "no_gasto"},
         ("tercero", "890301884", "no_gasto")),
        ({"tipo": "tercero", "clave": "890301884-1", "valor": "transporte"},
         ("tercero", "890301884-1", "transporte")),
        ({"tipo": "tercero", "clave": "890301884", "valor": None}, ("tercero", "890301884", None)),
    ],
)
def test_reglas_guardan(
    client, admin_token, tenant_masvital, monkeypatch, payload, esperado
) -> None:
    from motoshop_api.gastos import supabase_client

    guardadas = []
    monkeypatch.setattr(
        supabase_client,
        "guardar_regla",
        lambda tenant, tipo, clave, valor, updated_by: guardadas.append((tipo, clave, valor)),
    )
    resp = client.put(
        "/api/gastos/reglas",
        json=payload,
        headers={"Authorization": f"Bearer {admin_token}", "X-Tenant": "masvital"},
    )
    assert resp.status_code == 204, resp.text
    assert guardadas == [esperado]


@pytest.mark.parametrize(
    "payload",
    [
        {"tipo": "cuenta", "clave": "abc", "valor": "servicios"},
        {"tipo": "cuenta", "clave": "233595", "valor": "inventado"},
        {"tipo": "categoria", "clave": "inventada", "valor": "manual"},
        {"tipo": "categoria", "clave": "nomina", "valor": "excel"},
        {"tipo": "otro", "clave": "nomina", "valor": "manual"},
        {"tipo": "tercero", "clave": "GASESOSAS LUX", "valor": "no_gasto"},
        {"tipo": "tercero", "clave": "890301884", "valor": "manual"},
    ],
)
def test_reglas_rechazan_valores_invalidos(client, admin_token, tenant_masvital, payload) -> None:
    resp = client.put(
        "/api/gastos/reglas",
        json=payload,
        headers={"Authorization": f"Bearer {admin_token}", "X-Tenant": "masvital"},
    )
    assert resp.status_code == 422
