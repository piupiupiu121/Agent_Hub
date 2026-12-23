import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub import workspace
from hub.api import create_app
from hub.backup import backup, restore
from hub.store import Store

PASS = "example-only-password"
GRANT = {"allow_external_processing": False, "revision": 1, "allow_tools": True}


def test_backup_round_trip(tmp_path):
    root = tmp_path / "home"
    db = Store(root)
    ws = workspace.create(db, "text")["id"]
    with db.publication():
        workspace.put(db, ws, "a.txt", 0, "sensitive text", "a")
    db.save(
        {"id": "w", "steps": {"one": {"status": "RUNNING"}}, "status": "RUNNING"},
        "TEST",
    )
    (root / "token").write_text("do not copy")
    src = tmp_path / "backup.hub"
    backup(root, src, PASS)
    db.db.close()
    assert b"sensitive text" not in src.read_bytes()
    dest = tmp_path / "new"
    with pytest.raises(ValueError):
        restore(src, dest, PASS + "x")
    assert not dest.exists()
    assert restore(src, dest, PASS)["ok"]
    assert not (dest / "token").exists()
    new = Store(dest)
    assert workspace.read(new, ws, "a.txt", 1) == "sensitive text"
    assert new.get("w")["status"] == "INTERRUPTED"
    assert new.get("w")["steps"]["one"]["status"] == "INTERRUPTED"
    new.db.close()
    with pytest.raises(FileExistsError):
        restore(src, dest, PASS)
    blob = bytearray(src.read_bytes())
    blob[70] ^= 1
    src.write_bytes(blob)
    with pytest.raises(ValueError):
        restore(src, tmp_path / "broken", PASS)


@contextmanager
def client(home):
    with TestClient(create_app(home)) as c:
        c.headers["Authorization"] = "Bearer " + (home / "token").read_text()
        yield c


def wait(c, path):
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        task = c.get(path).json()
        if task["status"] not in ["QUEUED", "RUNNING"]:
            assert task["status"] == "COMPLETED", task.get("error")
            return c.get(path + "/tools").json()[0]["details"]
        time.sleep(0.2)
    pytest.fail("timeout")


def project(c, root, files, tool):
    r = c.post(
        "/api/projects",
        json={
            "name": "test",
            "root": str(root),
            "files": files,
            "commands": [tool],
            "confirm_local_access": True,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_mcp(tmp_path):
    home = tmp_path / "data"
    root = tmp_path / "project"
    root.mkdir()
    (root / "args.json").write_text('{"a":17,"b":25}')
    with client(home) as c:
        config = home / "mcp-servers.json"
        settings = {
            "math": {
                "command": sys.executable,
                "args": [
                    str(Path(__file__).resolve().parents[1] / "examples/math_server.py")
                ],
                "allow": ["add"],
            }
        }
        config.write_text(json.dumps(settings))
        assert c.post("/api/mcp/math/discover").status_code == 403
        disc = c.post("/api/mcp/math/discover?confirm_start=true")
        assert disc.status_code == 200 and list(disc.json()) == ["add"], disc.text
        tool = "mcp.sum"
        spec = {"id": tool, "server": "math", "method": "add"}
        assert c.post("/api/tools", json=dict(spec, method="other")).status_code == 403
        assert c.post("/api/tools", json=spec).status_code == 201
        pr = project(c, root, ["args.json"], tool)
        step = {
            "id": "sum",
            "instruction": "add",
            "agent": "@mcp",
            "tool": tool,
            "reads": ["args.json"],
        }
        plan = {
            "workspace_id": pr["workspace_id"],
            "goal": "sum",
            "steps": [step],
            "sources": pr["sources"],
        }
        changed = c.post(
            "/api/projects",
            json={
                "name": "editable",
                "root": str(root),
                "files": ["args.json"],
                "writable": ["args.json"],
                "commands": [tool],
                "confirm_local_access": True,
            },
        ).json()
        refused = c.post(
            "/api/tasks", json=dict(plan, workspace_id=changed["workspace_id"])
        )
        assert (
            refused.status_code == 403
            and refused.json()["error"] == "MCP_INPUT_MUST_BE_PINNED"
        )
        assert (
            c.post(
                "/api/tasks", json=dict(plan, steps=[dict(step, agent="@sandbox")])
            ).status_code
            == 422
        )
        r = c.post("/api/tasks", json=plan)
        assert r.status_code == 201, r.text
        path = "/api/tasks/" + r.json()["id"]
        approval = dict(GRANT, allow_external_processing=True)
        assert (
            c.post(path + "/approve", json=approval).json()["error"]
            == "MCP_APPROVAL_REQUIRED"
        )
        assert (
            c.post(path + "/approve", json=dict(approval, allow_mcp=True)).status_code
            == 200
        )
        details = wait(c, path)
        assert "42" in details["output"] and details["container"] is None
        settings["math"]["args"].append("changed")
        config.write_text(json.dumps(settings))
        assert c.post("/api/tasks", json=plan).status_code == 409


def test_immutable_registration(tmp_path):
    spec = {"id": "custom.lint", "npm_script": "lint:all"}
    with client(tmp_path) as c:
        for bad in [
            dict(spec, id="python.run"),
            dict(spec, npm_script="--help"),
            dict(spec, command="bad"),
        ]:
            assert c.post("/api/tools", json=bad).status_code == 422
        assert c.post("/api/tools", json=spec).status_code == 201
    with client(tmp_path) as c:
        assert c.post("/api/tools", json=spec).status_code == 409
        assert c.put("/api/tools/custom.lint/enabled?enabled=false").status_code == 200
        assert c.put("/api/tools/python.run/enabled?enabled=false").status_code == 404


@pytest.mark.skipif(os.getenv("HUB_TEST_DOCKER") != "1", reason="Docker")
def test_project_docker(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "package.json").write_text(
        json.dumps({"scripts": {"lint": "node main.js"}})
    )
    (root / "main.js").write_text(
        "console.log(require('fs').readFileSync('file20.txt','utf8'))"
    )
    for i in range(21):
        (root / f"file{i}.txt").write_text("verified")
    (root / "secret.txt").write_text("hidden")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "skip.js").write_text("hidden")
    with client(tmp_path / "data") as c:
        tool = "custom.lint"
        assert (
            c.post("/api/tools", json={"id": tool, "npm_script": "lint"}).status_code
            == 201
        )
        files = c.post(
            "/api/projects/scan", json={"root": str(root), "confirm_local_access": True}
        ).json()["files"]
        assert len(files) == 23 and "secret.txt" not in files
        pr = project(c, root, files, tool)
        r = c.post(
            "/api/projects/" + pr["workspace_id"] + "/run-plan", json={"tool": tool}
        )
        assert r.status_code == 201, r.text
        path = "/api/tasks/" + r.json()["id"]
        c.put("/api/tools/custom.lint/enabled?enabled=false")
        assert c.post(path + "/approve", json=GRANT).status_code == 403
        c.put("/api/tools/custom.lint/enabled?enabled=true")
        assert c.post(path + "/approve", json=GRANT).status_code == 200
        details = wait(c, path)
        assert details["service"] == "sandbox-npm" and "verified" in details["output"]
