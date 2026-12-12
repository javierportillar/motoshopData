"""Verifica que el saneador de perfil Chrome limpie crash/translate sin perder datos."""

from __future__ import annotations

import json
from pathlib import Path

from motoshop_api.erp.bankreconciliation.scraper import _sanear_perfil_chrome


def test_sanear_perfil_chrome_limpia_crash_y_desactiva_translate(tmp_path: Path):
    prefs_dir = tmp_path / "Default"
    prefs_dir.mkdir(parents=True)
    prefs_path = prefs_dir / "Preferences"
    prefs_path.write_text(
        json.dumps(
            {
                "profile": {"exit_type": "Crashed", "exited_cleanly": False, "name": "Person 1"},
                "translate": {"enabled": True},
                "browser": {"window_placement": {}},
            }
        ),
        encoding="utf-8",
    )

    _sanear_perfil_chrome(tmp_path)

    updated = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert updated["profile"]["exit_type"] == "Normal"
    assert updated["profile"]["exited_cleanly"] is True
    assert updated["profile"]["name"] == "Person 1"
    assert updated["translate"]["enabled"] is False
    assert "browser" in updated


def test_sanear_perfil_chrome_quita_ventana_maximizada_guardada(tmp_path: Path):
    """Una ventana guardada como maximizada volvería a salir en la caja."""
    prefs_dir = tmp_path / "Default"
    prefs_dir.mkdir(parents=True)
    prefs_path = prefs_dir / "Preferences"
    prefs_path.write_text(
        json.dumps(
            {"browser": {"window_placement": {"maximized": True, "left": 0, "top": 0}}}
        ),
        encoding="utf-8",
    )

    _sanear_perfil_chrome(tmp_path)

    colocacion = json.loads(prefs_path.read_text(encoding="utf-8"))["browser"]["window_placement"]
    assert colocacion["maximized"] is False
    assert colocacion["left"] == 0

