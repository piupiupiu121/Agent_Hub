import asyncio
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import service
from hub.adapters import Adapter
from hub.api import VERSION, create_app
from main import exclusive


def test_stop_protects_active_work(tmp_path):
    async def wait(*args):
        await asyncio.sleep(60)

    called = []
    app = create_app(
        tmp_path,
        {"a": Adapter("a", Path(__file__), "result", "local")},
        wait,
        shutdown=lambda: called.append(True),
    )
    with TestClient(app) as c:
        instance = c.get("/health").json()["instance"]
        url = "/api/service/stop?instance_id=" + instance
        assert c.post(url).status_code == 401
        assert c.get("/api/service/status").status_code == 401
        c.headers["Authorization"] = "Bearer " + (tmp_path / "token").read_text()
        assert c.post(url + "old").status_code == 409
        c.post("/api/agents", json={"id": "a", "adapter": "a"})
        plan = {
            "goal": "wait",
            "steps": [{"id": "x", "agent": "a", "instruction": "wait"}],
        }
        task = "/api/tasks/" + c.post("/api/tasks", json=plan).json()["id"]
        second = "/api/tasks/" + c.post("/api/tasks", json=plan).json()["id"]
        approval = {"revision": 1, "allow_external_processing": True}
        assert c.post(task + "/approve", json=approval).status_code == 200
        assert c.get("/api/service/status").json()["active_tasks"] == 1
        assert c.post(url).json()["error"] == "TASKS_ACTIVE"
        assert not called
        assert c.post(task + "/cancel").status_code == 200
        assert c.post(url).status_code == 202
        assert called == [True]
        assert c.post(second + "/approve", json=approval).status_code == 503
        assert c.post(url).status_code == 409


def test_lock(tmp_path):
    with exclusive(tmp_path), pytest.raises(OSError), exclusive(tmp_path):
        pytest.fail("same database acquired twice")


def test_refuse_unknown_listener(tmp_path, monkeypatch):
    class Foreign:
        def __init__(self, *args, **kwargs):
            pass

        def connect(self):
            pass

        def close(self):
            pass

    def health(conn, method, path, token=None):
        assert token is None and method == "GET" and path == "/health"
        return {"status": "ok", "version": "0.4.0", "instance": "unrelated"}

    monkeypatch.setattr(service, "DATA", tmp_path)
    (tmp_path / "service.instance").write_text("previous")
    monkeypatch.setattr(service, "HTTPConnection", Foreign)
    monkeypatch.setattr(service, "request", health)
    info = service.inspect_service(report_unmanaged=True)
    assert info["status"] == "unmanaged" and info["reported_version"] == "0.4.0"
    for action in (service.start, service.stop):
        with pytest.raises(service.ServiceError, match="unmanaged"):
            action()


def test_service_cli(tmp_path):
    # Use the real entry points in an isolated checkout and on a free port.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    shutil.copytree(
        service.BASE / "hub",
        tmp_path / "hub",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy(service.BASE / "service.py", tmp_path)
    (tmp_path / "main.py").write_text(
        (service.BASE / "main.py")
        .read_text(encoding="utf-8-sig")
        .replace("PORT = 8765", f"PORT = {port}"),
        encoding="utf8",
    )

    def cli(action, code=0):
        result = subprocess.run(
            [sys.executable, str(tmp_path / "service.py"), action],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert result.returncode == code, (result.stdout, result.stderr)
        return result.stdout if action == "logs" else json.loads(result.stdout)

    try:
        first = cli("start")
        assert first["version"] == VERSION and first["tools"] == 14
        assert cli("start")["instance"] == first["instance"]
        assert cli("status")["pid"] == first["pid"]
        token = (tmp_path / "data/token").read_text()
        new = cli("restart")
        with sqlite3.connect(tmp_path / "data/hub.sqlite3") as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM events WHERE kind='SERVICE_STOP_REQUESTED'"
                ).fetchone()[0]
                == 1
            )
        db.close()
        assert new["instance"] != first["instance"]
        assert (tmp_path / "data/token").read_text() == token
        log = cli("logs")
        assert "Application shutdown complete" in log and token not in log
    finally:
        assert cli("stop")["status"] == "stopped"
    assert cli("status", 1)["status"] == "stopped"
    assert cli("stop")["status"] == "stopped"
