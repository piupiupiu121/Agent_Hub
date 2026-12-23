import asyncio
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub.adapters import Adapter, RunError
from hub.api import create_app
from hub.store import Store

YES = {"revision": 1, "allow_external_processing": True}
STEP = {"id": "x", "instruction": "compute", "agent": "a"}
PLAN = {"goal": "g", "steps": [STEP]}


async def demo(adapter, prompt, cwd, notify):
    payload = json.loads(prompt.split("\n", 1)[1])
    notify("STARTED")
    if payload["instruction"].startswith("Create a task plan"):
        return json.dumps({"steps": [STEP]})
    if payload["instruction"].startswith("Evaluate the supplied"):
        return json.dumps(
            {"decision": "accept", "checks": [True], "reason": "verified"}
        )
    if payload["goal"] == "wait":
        await asyncio.sleep(60)
    if payload["goal"] == "fail":
        raise RunError("CLI_EXIT")
    await asyncio.sleep(0.02)
    return json.dumps(payload["inputs"]) if payload["inputs"] else "42"


def setup(path):
    adapters = {k: Adapter(k, Path(__file__), "result", "local") for k in "ab"}
    return create_app(path, adapters, demo)


@pytest.fixture
def client(tmp_path):
    with TestClient(setup(tmp_path)) as c:
        assert c.get("/api/tasks").status_code == 401
        c.headers["Authorization"] = "Bearer " + (tmp_path / "token").read_text()
        for k in "ab":
            assert (
                c.post("/api/agents", json={"id": k, "adapter": k}).status_code == 201
            )
        yield c


def draft(c, plan=PLAN):
    x = c.post("/api/tasks", json=plan)
    assert x.status_code == 201
    return "/api/tasks/" + x.json()["id"]


def wait(c, url, status):
    for _ in range(100):
        t = c.get(url).json()
        if t["status"] == status:
            return t
        time.sleep(0.01)
    raise AssertionError(t)


def test_approval(client):
    p = draft(client)
    assert client.get(p).json()["status"] == "WAITING_APPROVAL"
    assert (
        client.post(
            p + "/approve", json={**YES, "allow_external_processing": False}
        ).status_code
        == 403
    )
    assert client.put(p + "/plan?revision=1", json=PLAN).json()["revision"] == 2
    assert client.post(p + "/approve", json=YES).status_code == 409
    assert client.post(p + "/approve", json={**YES, "revision": 2}).status_code == 200
    wait(client, p, "COMPLETED")
    assert client.post(p + "/approve", json={**YES, "revision": 2}).status_code == 409


def test_dag_files_stream(client, tmp_path):
    p = draft(
        client,
        {
            "goal": "g",
            "steps": [
                STEP,
                {**STEP, "id": "y", "agent": "b"},
                {**STEP, "id": "z", "needs": ["x", "y"]},
            ],
        },
    )
    client.post(p + "/approve", json=YES)
    t = wait(client, p, "COMPLETED")
    events = client.get(p + "/events").json()
    starts = [e["step"] for e in events if e["kind"] == "STEP_STARTED"]
    assert starts == ["x", "y", "z"]
    assert "COMPLETED" in client.get(p + "/stream").text
    assert client.get(p + "/events?after=" + str(events[-1]["seq"])).json() == []
    f = t["steps"]["z"]["file_id"]
    assert client.get("/api/files/" + f + "/download").json() == {"x": "42", "y": "42"}
    (tmp_path / "files" / f).write_text("changed")
    assert client.get("/api/files/" + f + "/download").status_code == 409


def test_planner(client):
    t = client.post(
        "/api/tasks/plan", json={"master": "b", "agents": ["a"], "goal": "task"}
    ).json()
    p = "/api/tasks/" + t["id"]
    client.post(p + "/approve", json=YES)
    t = wait(client, p, "WAITING_APPROVAL")
    assert t["revision"] == 2 and "planning_record" in t
    assert client.post(p + "/approve", json=YES).status_code == 409
    client.post(p + "/approve", json={**YES, "revision": 2})
    wait(client, p, "COMPLETED")


def test_cancel_and_queue(client):
    p = draft(client, {**PLAN, "goal": "wait"})
    client.post(p + "/approve", json=YES)
    q = draft(client)
    assert client.post(q + "/approve", json=YES).json()["status"] == "QUEUED"
    assert client.post(p + "/cancel").json()["status"] == "CANCELLED"
    wait(client, q, "COMPLETED")


def test_failed_retry(client):
    p = draft(client, {**PLAN, "goal": "fail"})
    client.post(p + "/approve", json=YES)
    assert wait(client, p, "FAILED")["error"] == "CLI_EXIT"
    assert client.post(p + "/retry").json()["status"] == "WAITING_APPROVAL"


def test_registry(client):
    p = draft(client)
    assert client.delete("/api/agents/a").status_code == 409
    client.post("/api/agents/a/disable")
    assert client.post(p + "/approve", json=YES).status_code == 409
    assert (
        client.post("/api/agents", json={"adapter": "evil", "id": "exec"}).status_code
        == 422
    )
    assert client.delete("/api/agents/b").status_code == 200


@pytest.mark.parametrize(
    "steps",
    [
        [STEP, STEP],
        [{**STEP, "needs": ["x"]}],
        [{**STEP, "id": "../foo"}],
        [{**STEP, "command": "cmd"}],
        [],
    ],
)
def test_bad_input(client, steps):
    assert (
        client.post("/api/tasks", json={"goal": "g", "steps": steps}).status_code == 422
    )


def test_restart(tmp_path):
    db = Store(tmp_path)
    db.save(
        {"id": "crash", "status": "RUNNING", "steps": {"x": {"status": "RUNNING"}}},
        "TEST",
    )
    db.db.close()
    with TestClient(setup(tmp_path)) as c:
        c.headers["Authorization"] = "Bearer " + (tmp_path / "token").read_text()
        assert c.get("/api/tasks/crash").json()["status"] == "INTERRUPTED"


def test_submission_replay(client):
    headers = {"Idempotency-Key": "job-42"}
    url = "/api/tasks"
    first = client.post(url, json=PLAN, headers=headers)
    assert first.status_code == 201
    path = url + "/" + first.json()["id"]
    assert client.post(path + "/approve", json=YES).status_code == 200
    wait(client, path, "COMPLETED")
    replay = client.post(url, json=dict(PLAN, timeout=120), headers=headers)
    assert (
        replay.status_code == 200 and replay.headers["Idempotency-Replayed"] == "true"
    )
    assert replay.json() == client.get(path).json()
    assert (
        client.post(url, json=dict(PLAN, goal="different"), headers=headers).status_code
        == 409
    )
    assert (
        client.post(url + "/plan", json={"goal": "g"}, headers=headers).status_code
        == 409
    )
    assert len(client.get(url).json()) == 1
    assert (
        client.post(url, json=PLAN, headers={"Idempotency-Key": "bad key"}).status_code
        == 422
    )
    assert client.post(url, json=PLAN).json()["id"] != first.json()["id"]


def test_planning_replay_after_restart(tmp_path):
    headers = {"Idempotency-Key": "plan.unique"}

    def submit(c):
        return c.post(
            "/api/tasks/plan", json={"goal": "review", "agents": ["a"]}, headers=headers
        )

    with TestClient(setup(tmp_path)) as c:
        c.headers["Authorization"] = "Bearer " + (tmp_path / "token").read_text()
        missing = submit(c)
        assert missing.status_code == 404 and missing.json()["error"] == "UNKNOWN_AGENT"
        c.post("/api/agents", json={"id": "a", "adapter": "a"})
        task = submit(c)
        assert task.status_code == 201
    with TestClient(setup(tmp_path)) as c:
        c.headers["Authorization"] = "Bearer " + (tmp_path / "token").read_text()
        assert submit(c).json() == task.json()
        assert len(c.get("/api/tasks").json()) == 1


def test_retry_preview_and_dedup(client):
    path = draft(client, dict(PLAN, goal="fail"))
    assert client.get(path + "/retry-preview").status_code == 409
    client.post(path + "/approve", json=YES)
    wait(client, path, "FAILED")
    summary = client.get(path + "/retry-preview").json()
    assert summary["external_attempts"] == [{"step": "x", "agent": "a"}]
    assert len(client.get("/api/tasks").json()) == 1
    headers = {"Idempotency-Key": "retry-1"}
    new = client.post(path + "/retry", headers=headers).json()
    assert new["retry_summary"] == summary and new["status"] == "WAITING_APPROVAL"
    assert client.post(path + "/retry", headers=headers).json() == new
    assert len(client.get("/api/tasks").json()) == 2


def test_concurrent_submission(client):
    from concurrent.futures import ThreadPoolExecutor

    def submit(_):
        return client.post(
            "/api/tasks", json=PLAN, headers={"Idempotency-Key": "double-click"}
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(8)))
    assert len({r.json()["id"] for r in results}) == 1
    assert sorted(r.status_code for r in results) == [200] * 7 + [201]
