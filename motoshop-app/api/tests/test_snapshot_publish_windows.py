"""Publishing a DuckDB snapshot while the API still holds the old file open.

On Windows an open handle on the logical file blocks ``Path.replace``. MotoShop's
node opened its pipeline history directly (``/admin/data/status``) before the
first download from R2, so every later publication failed and the API served
the 2026-11-28 file for weeks. These tests simulate that lock so they also run
on Linux.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from motoshop_api.metrics import repo_duckdb
from motoshop_api.metrics.repo_duckdb import (
    _retired_connections,
    _shared_connections,
    close_all_shared_connections,
    get_shared_connection,
    publish_duckdb_snapshot,
)


def _db(path: Path, marker: str) -> None:
    connection = duckdb.connect(str(path))
    try:
        connection.execute("CREATE TABLE snapshot_marker (value VARCHAR)")
        connection.execute("INSERT INTO snapshot_marker VALUES (?)", [marker])
    finally:
        connection.close()


def _marker(path: Path) -> str:
    connection = duckdb.connect(str(path), read_only=True)
    try:
        return connection.execute("SELECT value FROM snapshot_marker").fetchone()[0]
    finally:
        connection.close()


def test_direct_handle_is_closed_before_the_logical_file_is_replaced(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "motoshop_pipeline_runs.duckdb"
    downloaded = tmp_path / ".motoshop_pipeline_runs.duckdb.downloading"
    _db(db_path, "old")
    _db(downloaded, "new")
    key = str(db_path.resolve())
    real_replace = Path.replace
    open_at_replace: list[bool] = []

    def checking_replace(path: Path, target: Path) -> Path:
        if path == downloaded:
            slot = _shared_connections.get(key)
            holds_file = slot is not None and not slot.closed and slot.physical_path == Path(key)
            open_at_replace.append(holds_file)
        return real_replace(path, target)

    close_all_shared_connections()
    shared = get_shared_connection(db_path)  # first access opens the file itself
    assert shared.execute("SELECT value FROM snapshot_marker").fetchone() == ("old",)
    monkeypatch.setattr(Path, "replace", checking_replace)
    try:
        publish_duckdb_snapshot(downloaded, db_path)

        assert open_at_replace == [False]
        assert shared.execute("SELECT value FROM snapshot_marker").fetchone() == ("new",)
        assert _marker(db_path) == "new"
        assert _retired_connections == []
    finally:
        close_all_shared_connections()


def test_locked_logical_file_still_publishes_the_new_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "motoshop_pipeline_runs.duckdb"
    downloaded = tmp_path / ".motoshop_pipeline_runs.duckdb.downloading"
    _db(db_path, "old")
    _db(downloaded, "new")
    real_replace = Path.replace

    def windows_lock(path: Path, target: Path) -> Path:
        if path == downloaded:
            raise PermissionError(13, "Acceso denegado")
        return real_replace(path, target)

    close_all_shared_connections()
    shared = get_shared_connection(db_path)
    in_flight = shared.execute("SELECT value FROM snapshot_marker")  # active reader
    monkeypatch.setattr(Path, "replace", windows_lock)
    monkeypatch.setattr(repo_duckdb, "_ESPERAS_REEMPLAZO", ())
    try:
        publish_duckdb_snapshot(downloaded, db_path)

        assert shared.execute("SELECT value FROM snapshot_marker").fetchone() == ("new",)
        assert in_flight.fetchone() == ("old",)
        assert not downloaded.exists()
        # The logical file keeps the old content until the next publication,
        # and the next query must not fall back to it as "changed on disk".
        assert _marker(db_path) == "old"
        assert shared.execute("SELECT value FROM snapshot_marker").fetchone() == ("new",)
        assert _retired_connections == []
    finally:
        in_flight.close()
        close_all_shared_connections()


def test_pipeline_bootstrap_remembers_a_download_published_from_a_copy(
    tmp_path: Path, monkeypatch
) -> None:
    """The node re-downloaded the whole history from R2 every minute after each failure."""
    from datetime import UTC, datetime

    from motoshop_api.pipeline_runs import repo as runs_repo

    db_path = tmp_path / "motoshop_pipeline_runs.duckdb"
    _db(db_path, "old")
    downloads: list[str] = []

    class FakeS3:
        def head_object(self, Bucket, Key):
            return {"LastModified": datetime(2026, 12, 16, 9, 6, tzinfo=UTC)}

        def download_file(self, bucket, key, target):
            downloads.append(key)
            _db(Path(target), "new")

    class FakeBoto3:
        @staticmethod
        def client(*args, **kwargs):
            return FakeS3()

    real_replace = Path.replace

    def windows_lock(path: Path, target: Path) -> Path:
        if path.name.endswith(".downloading"):
            raise PermissionError(13, "Acceso denegado")
        return real_replace(path, target)

    for name in ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setitem(__import__("sys").modules, "boto3", FakeBoto3)
    monkeypatch.setattr(Path, "replace", windows_lock)
    monkeypatch.setattr(repo_duckdb, "_ESPERAS_REEMPLAZO", ())
    monkeypatch.setattr(runs_repo, "_PIPELINE_R2_LAST_CHECK", {})
    monkeypatch.setattr(runs_repo, "_PIPELINE_R2_DOWNLOADED_MTIME", {})
    monkeypatch.setattr(runs_repo, "_PIPELINE_R2_CHECK_INTERVAL_SEC", 0)

    close_all_shared_connections()
    shared = get_shared_connection(db_path)
    in_flight = shared.execute("SELECT value FROM snapshot_marker")
    try:
        assert runs_repo._bootstrap_pipeline_db_from_r2(db_path, tenant="motoshop") is True
        assert shared.execute("SELECT value FROM snapshot_marker").fetchone() == ("new",)

        assert runs_repo._bootstrap_pipeline_db_from_r2(db_path, tenant="motoshop") is False
        assert downloads == ["motoshop_pipeline_runs.duckdb"]
    finally:
        in_flight.close()
        close_all_shared_connections()
        repo_duckdb._retired_connections.clear()
