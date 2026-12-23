import asyncio
import io
import json
import os
import subprocess
import time
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from hub import cache as snapshots
from hub import sandbox
from hub.adapters import Adapter
from hub.api import create_app
from hub.backup import backup, restore
from hub.integrity import verify
from hub.models import Step
from hub.store import Store

YES = {"revision": 1, "allow_external_processing": True, "allow_tools": True}


def wait(c, path):
    deadline = time.monotonic() + 70
    while time.monotonic() < deadline:
        task = c.get(path).json()
        if task["status"] in ("COMPLETED", "FAILED"):
            assert task["status"] == "COMPLETED", task.get("error")
            return task
        time.sleep(0.08)
    pytest.fail("task did not finish")


@pytest.mark.parametrize("conflict", [True, False])
def test_git_parallel(tmp_path, monkeypatch, conflict):
    def filename(agent):
        return "lib.py" if conflict or agent == "a" else "other.py"

    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=root, text=True, timeout=15
        ).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Hub Test")
    git("config", "core.autocrlf", "false")
    (root / "lib.py").write_text("x=0")
    (root / "other.py").write_text("x=0")
    (root / "test_lib.py").write_text(
        "import unittest,lib,other\nclass Check(unittest.TestCase):\n def test_value(self): self.assertIn(lib.x+other.x,[97,98])"
    )

    (root / "requirements.txt").write_text("sample")
    (root / ".gitignore").write_text("vendor/")
    (root / "vendor").mkdir()
    (root / "vendor/sample.py").write_text("x=1")
    git("add", "lib.py", "other.py", "test_lib.py", "requirements.txt", ".gitignore")
    git("commit", "-qm", "initial")
    head = git("rev-parse", "HEAD")
    running = set()

    async def worker(adapter, prompt, cwd, notify):
        running.add(adapter.label)
        async with asyncio.timeout(6):
            while len(running) < 2:
                await asyncio.sleep(0.01)
        return json.dumps(
            {
                "answer": "ok",
                "files": {filename(adapter.label): "x=" + str(ord(adapter.label))},
            }
        )

    async def success(*args, **kwargs):
        return 0, "ok\nHUB_TESTS_OK"

    if os.getenv("HUB_TEST_DOCKER") != "1":
        monkeypatch.setattr(sandbox, "run", success)
    home = tmp_path / "data"
    with TestClient(
        create_app(
            home, {n: Adapter(n, Path(__file__), "result", n) for n in "ab"}, worker
        )
    ) as c:
        c.headers["Authorization"] = "Bearer " + (home / "token").read_text()
        for n in "ab":
            c.post("/api/agents", json={"id": n, "adapter": n})
        parent = c.post(
            "/api/projects",
            json={
                "name": "test",
                "root": str(root),
                "files": ["lib.py", "other.py", "test_lib.py", "requirements.txt"],
                "writable": ["lib.py", "other.py"],
                "agents": ["a", "b"],
                "commands": ["python.unittest"],
                "confirm_local_access": True,
            },
        ).json()
        url = "/api/projects/" + parent["workspace_id"] + "/git"
        assert c.get(url).json()["head"] == head
        trees = []
        for agent in "ab":
            grant = {"head": head, "agent": agent, "confirm_create": True}
            assert (
                c.post(url + "/worktrees", json=dict(grant, head="0" * 40)).status_code
                == 409
            )
            r = c.post(url + "/worktrees", json=grant)
            assert r.status_code == 201, r.text
            trees.append(r.json())
        assert len(c.get(url).json()["worktrees"]) == 2
        parent_cache = c.post(
            url[:-4] + "/caches", json={"kind": "python", "confirm_import": True}
        ).json()["id"]
        tasks = []
        for child in trees:
            copy = (
                "/api/projects/"
                + child["workspace_id"]
                + "/caches/"
                + parent_cache
                + "/copy"
            )
            assert c.post(copy).status_code == 403
            copied = c.post(copy + "?confirm_copy=true").json()["id"]
            assert copied != parent_cache
            steps = [
                {
                    "id": "write",
                    "agent": child["agents"][0],
                    "instruction": "edit",
                    "reads": [filename(child["agents"][0])],
                    "writes": [filename(child["agents"][0])],
                },
                {
                    "id": "test",
                    "agent": "@sandbox",
                    "tool": "python.unittest",
                    "cache_id": copied,
                    "instruction": "test",
                    "needs": ["write"],
                    "reads": ["lib.py", "other.py", "test_lib.py", "requirements.txt"],
                },
            ]
            r = c.post(
                "/api/tasks",
                json={
                    "workspace_id": child["workspace_id"],
                    "sources": child["sources"],
                    "goal": "parallel",
                    "steps": steps,
                },
            )
            assert r.status_code == 201, r.text
            tasks.append("/api/tasks/" + r.json()["id"])
        for path in tasks:
            assert c.post(path + "/approve", json=YES).status_code == 200
        for child, path in zip(trees, tasks, strict=True):
            task = wait(c, path)
            key = "/api/projects/" + child["workspace_id"]
            data = {
                "task": task["id"],
                "path": filename(child["agents"][0]),
                "version": 2,
            }
            diff = c.get(key + "/diff", params=data).json()
            assert (
                c.post(
                    key + "/apply",
                    json=dict(data, digest=diff["digest"], confirm_write=True),
                ).status_code
                == 200
            )
            assert (
                c.delete(key + "/git/worktree?confirm_remove=true").status_code == 409
            )
            review = c.get(key + "/git/review")
            assert review.status_code == 200, review.text
            assert "x=" + str(ord(child["agents"][0])) in review.json()["diff"]
            commit = {
                "message": "verified edit",
                "digest": review.json()["digest"],
                "confirm_commit": True,
            }
            assert (
                c.post(
                    key + "/git/commit", json=dict(commit, digest="0" * 64)
                ).status_code
                == 409
            )
            result = c.post(key + "/git/commit", json=commit)
            assert result.status_code == 200, result.text
            assert (
                c.delete(key + "/git/worktree?confirm_remove=true").status_code == 200
            )
            assert not Path(child["root"]).exists()
            assert git(
                "show", child["branch"] + ":" + filename(child["agents"][0])
            ) == "x=" + str(ord(child["agents"][0]))
        pair = {"left": trees[0]["workspace_id"], "right": trees[1]["workspace_id"]}
        result = c.post(url + "/merge-preview", json=pair)
        assert result.status_code == 200, result.text
        merge = result.json()
        assert merge["conflicts"] == (["lib.py"] if conflict else [])
        body = dict(
            pair,
            digest=merge.get("digest", "0" * 64),
            confirm_commit=True,
            message="combine",
        )
        r = c.post(url + "/integrate", json=body)
        if conflict:
            assert r.status_code == 409
        else:
            assert r.status_code == 201, r.text
            assert git("show", r.json()["branch"] + ":lib.py") == "x=97"
            assert git("show", r.json()["branch"] + ":other.py") == "x=98"
        assert git("rev-parse", "HEAD") == head and not git("status", "--porcelain")
        assert c.delete(url + "/worktree?confirm_remove=true").status_code == 403


@pytest.mark.skipif(os.getenv("HUB_TEST_DOCKER") != "1", reason="Docker")
def test_cross_container(tmp_path):
    root = tmp_path / "project"
    home = tmp_path / "home"
    (root / "node_modules" / "sample").mkdir(parents=True)
    (root / "node_modules" / "sample" / "index.js").write_text("module.exports=255")
    sources = {
        "package.json": "{}",
        "package-lock.json": "{}",
        "build.js": """require('fs').writeFileSync('out.bin',Buffer.from([0,require('sample'),1]))""",
        "consume.py": "d=open('out.bin','rb').read();assert d==bytes([0,255,1]);open('copy.bin','wb').write(d)",
    }
    for path, data in sources.items():
        (root / path).write_text(data)
    with TestClient(create_app(home)) as c:
        c.headers["Authorization"] = "Bearer " + (home / "token").read_text()
        p = c.post(
            "/api/projects",
            json={
                "name": "demo",
                "root": str(root),
                "files": list(sources),
                "commands": ["node.run", "python.run"],
                "scripts": ["build.js", "consume.py"],
                "confirm_local_access": True,
            },
        ).json()
        api = "/api/projects/" + p["workspace_id"] + "/caches"
        body = {"kind": "npm", "confirm_import": True}
        r = c.post(api, json=body)
        assert r.status_code == 200, r.text
        cache = r.json()["id"]
        assert c.post(api, json=body).json()["reused"]
        assert len(c.get(api).json()) == 1
        (root / "node_modules" / "sample" / "index.js").write_text("module.exports=1")
        plan = {
            "workspace_id": p["workspace_id"],
            "goal": "pass binary",
            "sources": p["sources"],
            "steps": [
                {
                    "id": "build",
                    "agent": "@sandbox",
                    "tool": "node.run",
                    "instruction": "build",
                    "script": "build.js",
                    "reads": ["package.json", "package-lock.json", "build.js"],
                    "artifacts": ["out.bin"],
                    "cache_id": cache,
                },
                {
                    "id": "check",
                    "agent": "@sandbox",
                    "tool": "python.run",
                    "instruction": "test",
                    "script": "consume.py",
                    "reads": ["consume.py"],
                    "needs": ["build"],
                    "artifact_inputs": {"out.bin": "build"},
                    "artifacts": ["copy.bin"],
                },
            ],
        }
        r = c.post("/api/tasks", json=plan)
        assert r.status_code == 201, r.text
        path = "/api/tasks/" + r.json()["id"]
        assert c.post(path + "/approve", json=YES).status_code == 200
        assert c.delete(api + "/" + cache + "?confirm_delete=true").status_code == 409
        wait(c, path)
        history = c.get(path + "/artifacts").json()
        assert len(history) == 2
        assert history[0]["sha256"] == history[1]["sha256"]
        download = path + "/artifacts/" + history[0]["file_id"] + "/download"
        assert c.get(download).content == bytes([0, 255, 1])
        with ZipFile(io.BytesIO(c.get(path + "/artifacts/export").content)) as z:
            assert z.read("check/copy.bin") == bytes([0, 255, 1])
        assert verify(home)["ok"]
        assert not (root / "out.bin").exists()
        saved = tmp_path / "build.hub"
        dest = tmp_path / "restored"
        backup(home, saved, "development-test")
        assert restore(saved, dest, "development-test")["ok"]
        with TestClient(create_app(dest)) as restored:
            restored.headers["Authorization"] = "Bearer " + (dest / "token").read_text()
            assert restored.get(download).content == bytes([0, 255, 1])
            assert restored.get(api).json()[0]["id"] == cache
        assert c.delete(api + "/" + cache + "?confirm_delete=true").status_code == 200
        assert c.post("/api/tasks", json=plan).status_code == 409


def test_cache_guards(tmp_path):
    db = Store(tmp_path)
    try:
        files = {"requirements.txt": "sample"}
        with db.db:
            db.db.execute(
                "INSERT INTO dependency_caches VALUES(?,?,?,?,?,?,?,?)",
                (
                    "id",
                    "owner",
                    "python",
                    snapshots.manifest("python", files),
                    "invalid",
                    "now",
                    3,
                    b"bad",
                ),
            )
        for space, runtime, inputs, reason in [
            ("other", "python", files, "CACHE_NOT_FOUND"),
            ("owner", "node", files, "CACHE_SCOPE"),
            (
                "owner",
                "python",
                {"requirements.txt": "other"},
                "CACHE_MANIFEST_CHANGED",
            ),
            ("owner", "python", files, "CACHE_INTEGRITY"),
        ]:
            with pytest.raises(HTTPException) as exc:
                snapshots.unpack(db, space, "id", runtime, inputs)
            assert exc.value.detail == reason
        assert not verify(tmp_path)["ok"]
    finally:
        db.db.close()


@pytest.mark.parametrize("outputs", [["../bad"], ["x", "X"], ["C:/bad"], ["NUL"]])
def test_invalid_outputs(outputs):
    with pytest.raises(ValueError):
        Step(
            id="run",
            agent="@sandbox",
            instruction="test",
            tool="python.run",
            script="run.py",
            reads=["run.py"],
            artifacts=outputs,
        )


@pytest.mark.skipif(os.getenv("HUB_TEST_DOCKER") != "1", reason="Docker")
def test_java_product_and_symlink():
    from hub.store import uid

    for tool, path, source, output in [
        ("java.compile", "Main.java", "class Main {}", "classes/Main.class"),
        ("python.run", "make.py", "import os;os.symlink('make.py','link')", "link"),
    ]:
        step = {
            "id": "build",
            "agent": "@sandbox",
            "instruction": "build",
            "tool": tool,
            "script": path if tool == "python.run" else None,
            "reads": [path],
            "artifacts": [output],
        }
        products = {}
        call = sandbox.run(
            step,
            {path: source},
            40,
            "agent-hub-test-" + uid()[:10],
            products=products,
        )
        if tool == "java.compile":
            code, log = asyncio.run(call)
            assert code == 0, log
            assert products[output].hex().startswith("cafebabe")
        else:
            with pytest.raises(sandbox.RunError, match="MISSING_OR_UNSAFE_ARTIFACT"):
                asyncio.run(call)
            assert not products
