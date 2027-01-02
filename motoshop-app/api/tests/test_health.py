"""Pruebas mínimas del endpoint /health."""

import pytest
from fastapi.testclient import TestClient

from motoshop_api.main import app

client = TestClient(app)


def test_health_ok() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert "version" in body
    assert "env" in body


@pytest.mark.parametrize(
    ("commit", "esperado"),
    [
        ("7E7DFE12aabbccddeeff00112233445566778899", "7e7dfe12"),
        ("", None),
        ("no-es-un-sha", None),
    ],
)
def test_health_en_render_informa_el_commit_desplegado(
    monkeypatch: pytest.MonkeyPatch, commit: str, esperado: str | None
) -> None:
    """En la nube no hay Guardian: el commit lo da Render."""
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("RENDER_GIT_COMMIT", commit)

    assert client.get("/health").json()["deployed_commit"] == esperado
