import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from hub.adapters import Adapter, RunError
from hub.api import create_app

LIVE = {"allow_external_processing": True}
YES = dict(LIVE, revision=1)
RESUME = dict(YES, confirm_replay=True)
URL = "/api/agents/a/health-check"
PLAN = {
    "goal": "test",
    "steps": [
        {
            "id": "one",
            "agent": "a",
            "instruction": "first",
            "writes": ["doc.md"],
            "send_to": ["two"],
        },
        {
            "id": "two",
            "agent": "b",
            "instruction": "second",
            "needs": ["one"],
            "reads": ["doc.md"],
        },
    ],
}


@contextmanager
def app(root, run):
    runtimes = {n: Adapter(n, Path(__file__), "result", n) for n in "ab"}
    with TestClient(create_app(root, runtimes, run)) as c:
        c.headers["Authorization"] = "Bearer " + (root / "token").read_text()
        if not c.get("/api/agents").json():
            for n in "ab":
                c.post("/api/agents", json={"id": n, "adapter": n})
        yield c


def wait(c, path, status):
    for _ in range(200):
        t = c.get(path).json()
        if t["status"] == status:
            return t
        time.sleep(0.01)
    raise AssertionError(t)


def test_probe_and_recover(tmp_path):
    calls = []

    async def runner(agent, prompt, cwd, notify):
        assert not list(cwd.iterdir())
        calls.append(prompt)
        return "private model output" if len(calls) == 1 else prompt.splitlines()[-1]

    with app(tmp_path, runner) as c:
        assert c.post(URL).json()["health"] == "unknown"
        assert c.post(URL, json={"allow_external_processing": False}).status_code == 403
        assert not calls
        res = c.post(URL, json=LIVE).json()
        assert res["available"] and not res["routable"] and res["health"] == "unhealthy"
        assert res["last_probe"]["error"] == "UNEXPECTED_RESPONSE"
        assert "private model output" not in str(res) + c.get("/api/audit").text
        assert c.post("/api/tasks", json=PLAN).status_code == 409
    with app(tmp_path, runner) as c:
        ranks = c.post("/api/routing/preview", json={"goal": "test"}).json()
        assert [row["id"] for row in ranks] == ["b"]
        result = c.post(URL, json=LIVE).json()
        assert result["health"] == "healthy" and result["last_probe"]["ok"]
        assert result["routable"] and len(set(calls)) == 2
        assert c.post("/api/tasks", json=PLAN).status_code == 201
        c.post("/api/agents/a/disable")
        assert c.post(URL, json=LIVE).status_code == 409
        assert len(calls) == 2


def test_probe_timeout_and_busy(tmp_path):
    started = Event()

    async def runner(*args):
        started.set()
        await asyncio.sleep(10)

    with app(tmp_path, runner) as c, ThreadPoolExecutor(1) as pool:
        job = pool.submit(c.post, URL, json=dict(LIVE, timeout=1))
        assert started.wait(2)
        assert c.get("/api/agents/a").json()["health"] == "checking"
        assert c.post(URL, json=LIVE).json()["error"] == "AGENT_BUSY"
        assert c.get("/api/service/status").json()["active_probes"] == 1
        assert job.result().json()["last_probe"]["error"] == "TIMEOUT"
        assert c.get("/api/service/status").json()["active_probes"] == 0


def worker(calls):
    async def runner(agent, prompt, cwd, notify):
        calls.append(agent.label)
        if agent.label == "a":
            return json.dumps(
                {
                    "answer": "saved",
                    "files": {"doc.md": "draft"},
                    "messages": {"two": "hello"},
                }
            )
        if calls.count("b") == 1:
            raise RunError("CLI_EXIT")
        data = json.loads(prompt.split("\n", 1)[1])
        assert data["files"]["doc.md"]["content"] == "draft"
        assert data["messages"][0]["body"] == "hello" and data["inputs"] == {
            "one": "saved"
        }
        return "ok"

    return runner


def fail(c):
    path = "/api/tasks/" + c.post("/api/tasks", json=PLAN).json()["id"]
    c.post(path + "/approve", json=YES)
    return path, wait(c, path, "FAILED")


def test_resume_after_restart(tmp_path):
    calls = []
    with app(tmp_path, worker(calls)) as c:
        path, old = fail(c)
    with app(tmp_path, worker(calls)) as c:
        info = c.get(path + "/resume-preview").json()
        assert info["reuse"] == ["one"] and info["pending"] == ["two"]
        assert info["additional_calls"] == 1 and info["check_external_state"] == ["two"]
        url = path + "/resume"
        assert c.post(url, json=dict(RESUME, confirm_replay=False)).status_code == 403
        assert (
            c.post(url, json=dict(RESUME, allow_external_processing=False)).status_code
            == 403
        )
        assert c.post(url, json=dict(RESUME, revision=2)).status_code == 409
        assert c.post(url, json=RESUME).status_code == 200
        assert c.post(url, json=RESUME).status_code == 409
        new = wait(c, path, "COMPLETED")
        assert calls == ["a", "b", "b"] and new["steps"]["one"] == old["steps"]["one"]
        assert new["revision"] == 2 and new["call_limit"] == new["calls"] == 3
        assert len(c.get(path + "/plans").json()) == 2
        assert len(c.get(path + "/messages").json()) == 1


@pytest.mark.parametrize("change", ["checksum", "version"])
def test_recheck_before_resume(tmp_path, change):
    calls = []
    with app(tmp_path, worker(calls)) as c:
        path, task = fail(c)
        assert c.get(path + "/resume-preview").status_code == 200
        if change == "checksum":
            (tmp_path / "files" / task["steps"]["one"]["file_id"]).write_text("changed")
        else:
            ws = task["plan"]["workspace_id"]
            assert (
                c.put(
                    f"/api/workspaces/{ws}/files",
                    json={"path": "doc.md", "base_version": 1, "content": "changed"},
                ).status_code
                == 200
            )
        assert c.post(path + "/resume", json=RESUME).status_code == 409
        assert c.get(path).json()["revision"] == 1 and calls == ["a", "b"]


def test_interrupted_does_not_auto_replay(tmp_path):
    calls = []
    started = Event()

    async def run(agent, prompt, cwd, notify):
        if agent.label == "b" and not started.is_set():
            started.set()
            calls.append("b")
            await asyncio.sleep(60)
        return await worker(calls)(agent, prompt, cwd, notify)

    with app(tmp_path, run) as c:
        path = "/api/tasks/" + c.post("/api/tasks", json=PLAN).json()["id"]
        c.post(path + "/approve", json=YES)
        assert started.wait(3)
    with app(tmp_path, run) as c:
        assert c.get(path).json()["status"] == "INTERRUPTED"
        assert calls == ["a", "b"]
        assert c.post(path + "/resume", json=RESUME).status_code == 200
        wait(c, path, "COMPLETED")
        assert calls == ["a", "b", "b"]


def test_expired_probe(tmp_path, monkeypatch):
    from hub import health

    async def wrong(*args):
        return "wrong"

    monkeypatch.setattr(health, "TTL", 0)
    with app(tmp_path, wrong) as c:
        result = c.post(URL, json=LIVE).json()
        assert result["health"] == "stale" and result["routable"]
        assert c.post("/api/tasks", json=PLAN).status_code == 201


def test_resume_rejects_rebound_agent(tmp_path):
    calls = []
    with app(tmp_path, worker(calls)) as c:
        path, _ = fail(c)
        assert c.delete("/api/agents/b").status_code == 200
        assert (
            c.post("/api/agents", json={"id": "b", "adapter": "a"}).status_code == 201
        )
        assert (
            c.post(path + "/resume", json=RESUME).json()["error"]
            == "AGENT_ROUTE_CHANGED"
        )
        assert calls == ["a", "b"]
