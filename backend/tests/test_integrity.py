import sqlite3

import pytest

from hub import workspace
from hub.integrity import verify
from hub.store import SCHEMA_VERSION, Store


def test_rollback_submission(tmp_path):
    store = Store(tmp_path)

    def fail():
        space = workspace.create(store, "temporary")["id"]
        with store.publication():
            workspace.put(store, space, "demo.txt", 0, "content", "a")
        raise RuntimeError("failed after publish")

    try:
        with pytest.raises(RuntimeError, match="after publish"):
            store.submit("retry", "retry", "id", fail)
        for table in ("submissions", "files", "workspaces", "versions", "events"):
            assert not store.rows(f"SELECT * FROM {table}")
        assert not list((tmp_path / "files").iterdir())
    finally:
        store.db.close()


def test_verify_missing_and_changed(tmp_path):
    store = Store(tmp_path)
    try:
        space = workspace.create(store, "test")["id"]
        with store.publication():
            for name in ["a", "b", "c"]:
                workspace.put(store, space, name, 0, "hello", "a")
        assert verify(tmp_path)["ok"]
        a, b, c = sorted((tmp_path / "files").iterdir())
        a.write_text("other")
        b.unlink()
        with store.db:
            store.db.execute("DELETE FROM files WHERE id=?", (c.name,))
        report = verify(tmp_path)
        assert not report["ok"] and report["issues"] == 3
        assert {i["reason"] for i in report["examples"]} == {
            "FILE_MISMATCH",
            "MISSING_OR_UNSAFE_FILE",
            "DANGLING_VERSION",
        }
        assert a.read_text() == "other" and not b.exists()
    finally:
        store.db.close()


def test_schema_compatibility(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        verify(tmp_path)
    assert not (tmp_path / "hub.sqlite3").exists()
    store = Store(tmp_path)
    store.db.executescript("DROP TABLE submissions; PRAGMA user_version=4;")
    store.db.close()
    assert verify(tmp_path)["schema"] == 4
    store = Store(tmp_path)
    assert verify(tmp_path)["schema"] == SCHEMA_VERSION
    store.db.execute("PRAGMA user_version=99")
    store.db.close()
    with pytest.raises(RuntimeError, match="newer"):
        Store(tmp_path)
    assert verify(tmp_path)["schema"] == 99


def test_missing_product_reference(tmp_path):
    store = Store(tmp_path)
    try:
        with store.db:
            store.db.execute(
                "INSERT INTO tasks VALUES(?,?,?)",
                (
                    "task",
                    '{"steps":{"build":{"artifacts":{"a.jar":"missing"}}}}',
                    "now",
                ),
            )
        assert verify(tmp_path)["examples"] == [
            {"reason": "MISSING_ARTIFACT_REFERENCE", "id": "task"}
        ]
    finally:
        store.db.close()
