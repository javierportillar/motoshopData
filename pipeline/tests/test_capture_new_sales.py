"""Captura incremental de ventas: no cruza negocios y sube sólo el artefacto chico.

Con la tarea de día (``infra/asegurar_captura_dia.ps1``) la captura corre cada
5 min con la tienda abierta: no puede subir el gold completo en cada ciclo, ni
publicar las ventas de una PC con el nombre del otro negocio.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import capture_new_sales as captura  # noqa: E402
from scripts import upload_duckdb_to_r2 as subida  # noqa: E402


def test_la_base_tiene_que_ser_la_del_negocio() -> None:
    assert captura.base_del_tenant_coincide("motoshop", "motoshop2024")
    assert captura.base_del_tenant_coincide("motoshop", " MotoShop2024 ")
    assert captura.base_del_tenant_coincide("masvital", "masvital")
    assert not captura.base_del_tenant_coincide("motoshop", "masvital")
    assert not captura.base_del_tenant_coincide("masvital", "motoshop2024")
    # Un tenant sin base conocida no se bloquea.
    assert captura.base_del_tenant_coincide("otro", "cualquiera")


def test_sin_mysql_database_vale_la_base_por_defecto_de_motoshop(monkeypatch) -> None:
    monkeypatch.delenv("MYSQL_DATABASE", raising=False)
    assert captura.base_del_tenant_coincide("motoshop")
    assert not captura.base_del_tenant_coincide("masvital")


def test_con_la_base_de_otro_negocio_no_captura_ni_publica(monkeypatch) -> None:
    monkeypatch.setattr(captura, "TENANT", "motoshop")
    monkeypatch.setenv("MYSQL_DATABASE", "masvital")
    llamadas: list[str] = []
    monkeypatch.setattr(captura, "_upload_to_r2", lambda: llamadas.append("r2"))
    monkeypatch.setattr(captura, "_publicar_historial", lambda **_: llamadas.append("runs"))
    monkeypatch.setattr(captura, "_refresh_api", lambda: llamadas.append("refresh"))

    assert captura.main() == 0
    assert llamadas == []


def test_la_captura_pide_subir_solo_el_artefacto(monkeypatch) -> None:
    pedidos: list[dict] = []
    monkeypatch.setattr(subida, "main", lambda **kw: pedidos.append(kw))

    captura._upload_to_r2(7)

    assert pedidos == [{"solo_artefacto": True, "run_id": 7}]


class _S3Falso:
    def __init__(self) -> None:
        self.claves: list[str] = []

    def upload_file(self, _local: str, _bucket: str, clave: str) -> None:
        self.claves.append(clave)


@pytest.fixture
def r2(monkeypatch, tmp_path):
    import boto3

    s3 = _S3Falso()
    monkeypatch.setattr(boto3, "client", lambda *a, **k: s3)
    monkeypatch.setattr(subida, "R2_KEY", "clave")
    monkeypatch.setattr(subida, "R2_SECRET", "secreto")
    monkeypatch.setattr(subida, "TENANT", "motoshop")
    monkeypatch.delenv("UPLOAD_PIPELINE_ONLY", raising=False)
    gold = tmp_path / "motoshop_gold.duckdb"
    gold.write_bytes(b"gold")
    artefacto = tmp_path / "motoshop_metrics.duckdb"
    artefacto.write_bytes(b"metrics")
    monkeypatch.setattr(subida, "DB_PATH", gold)
    monkeypatch.setattr(subida, "PIPELINE_DB_PATH", tmp_path / "sin_runs.duckdb")
    return s3, artefacto


def test_solo_artefacto_no_sube_el_gold(monkeypatch, r2) -> None:
    s3, artefacto = r2
    monkeypatch.setattr(subida, "_construir_artefacto_chico", lambda: artefacto)

    subida.main(solo_artefacto=True)

    assert s3.claves == ["motoshop_metrics.duckdb"]


def test_solo_artefacto_sube_el_gold_si_el_artefacto_falla(monkeypatch, r2) -> None:
    s3, _ = r2
    monkeypatch.setattr(subida, "_construir_artefacto_chico", lambda: None)

    subida.main(solo_artefacto=True)

    assert s3.claves == ["motoshop_gold.duckdb"]


def test_la_publicacion_completa_sigue_subiendo_los_dos(monkeypatch, r2) -> None:
    s3, artefacto = r2
    monkeypatch.setattr(subida, "_construir_artefacto_chico", lambda: artefacto)

    subida.main()

    assert s3.claves == ["motoshop_gold.duckdb", "motoshop_metrics.duckdb"]
