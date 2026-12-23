"""Check a consistent database snapshot without starting the scheduler or migrating."""

import hashlib
import re
import sqlite3
from contextlib import closing

from .store import SCHEMA_VERSION


def verify(root):
    uri = (root / "hub.sqlite3").resolve().as_uri() + "?mode=ro"
    report = {"ok": False, "checked_files": 0, "issues": 0, "examples": []}

    def issue(reason, key=None):
        report["issues"] += 1
        if len(report["examples"]) < 20:
            report["examples"].append({"reason": reason, "id": key})

    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        report["schema"] = version
        if version not in (4, 5, 6, 7, SCHEMA_VERSION):
            issue("UNSUPPORTED_SCHEMA")
            return report
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            issue("SQLITE_CHECK_FAILED")
            return report

        checks = {
            "DANGLING_VERSION": """SELECT v.file_id FROM versions v
                LEFT JOIN files f ON v.file_id=f.id
                LEFT JOIN workspaces w ON v.space=w.id
                WHERE f.id IS NULL OR w.id IS NULL""",
            "INVALID_TASK": "SELECT id FROM tasks WHERE NOT json_valid(body)",
            "MISSING_STEP_FILE": """SELECT t.id FROM tasks t,
                json_each(CASE WHEN json_valid(t.body) THEN t.body ELSE '{}' END,'$.steps') step
                LEFT JOIN files f ON f.id=json_extract(step.value,'$.file_id')
                WHERE json_extract(step.value,'$.file_id') IS NOT NULL AND f.id IS NULL""",
        }
        if version >= 8:
            checks["MISSING_ARTIFACT_REFERENCE"] = """SELECT t.id FROM tasks t,
                json_each(CASE WHEN json_valid(t.body) THEN t.body ELSE '{}' END,'$.steps') s,
                json_each(s.value,'$.artifacts') product
                WHERE NOT EXISTS (SELECT 1 FROM artifacts a
                    WHERE a.task=t.id AND a.step=s.key AND a.path=product.key
                    AND a.file_id=product.value)"""
            checks["DANGLING_WORKTREE"] = """SELECT w.child FROM worktrees w
                LEFT JOIN projects p ON p.id=w.parent LEFT JOIN projects c ON c.id=w.child
                WHERE p.id IS NULL OR c.id IS NULL OR (w.removed=1 AND c.enabled=1)"""
            checks["DANGLING_ARTIFACT"] = """SELECT a.file_id FROM artifacts a
                LEFT JOIN files f ON f.id=a.file_id AND f.task=a.task AND f.step=a.step
                LEFT JOIN tool_runs r ON r.id=a.run AND r.task=a.task AND r.step=a.step
                WHERE f.id IS NULL OR r.id IS NULL OR r.status!='PASSED'"""
            for key, size, digest, data in db.execute(
                "SELECT id,size,digest,payload FROM dependency_caches"
            ):
                if (
                    not isinstance(data, bytes)
                    or len(data) != size
                    or hashlib.sha256(data).hexdigest() != digest
                ):
                    issue("CACHE_INTEGRITY", key)
        if version >= 5:
            checks["DANGLING_SUBMISSION"] = """SELECT s.task FROM submissions s
                LEFT JOIN tasks t ON t.id=s.task WHERE t.id IS NULL"""
        for reason, sql in checks.items():
            for (key,) in db.execute(sql):
                issue(reason, key)

        folder = root / "files"
        for key, size, expected in db.execute("SELECT id,size,sha256 FROM files"):
            report["checked_files"] += 1
            if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
                issue("INVALID_FILE_ID")
                continue
            path = folder / key
            try:
                if (
                    folder.is_symlink()
                    or folder.is_junction()
                    or path.is_symlink()
                    or not path.is_file()
                ):
                    issue("MISSING_OR_UNSAFE_FILE", key)
                    continue
                with path.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                if path.stat().st_size != size or digest != expected:
                    issue("FILE_MISMATCH", key)
            except OSError:
                issue("UNREADABLE_FILE", key)
    report["ok"] = report["issues"] == 0
    return report
