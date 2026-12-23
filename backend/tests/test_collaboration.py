import asyncio
import io
import json
import time
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from hub.adapters import Adapter
from hub.api import create_app

WRITE = {
    "agent": "a",
    "id": "write",
    "instruction": "draft",
    "writes": ["doc.md"],
    "send_to": ["edit"],
}
EDIT = {
    "agent": "b",
    "id": "edit",
    "instruction": "refine",
    "needs": ["write"],
    "reads": ["doc.md"],
    "writes": ["doc.md"],
}
APPROVE = {"revision": 1, "allow_external_processing": True}


@pytest.fixture
def lab(tmp_path):
    seen = []

    async def worker(agent, prompt, cwd, notify):
        data = json.loads(prompt.split("\n", 1)[1])
        step = cwd.parent.name
        seen.append((step, data))
        if step == "write":
            if data["goal"] == "slow":
                await asyncio.sleep(0.15)
            n = sum(s == step for s, _ in seen)
            return json.dumps(
                {
                    "answer": "done",
                    "files": {"doc.md": f"v{n}"},
                    "messages": {"edit": f"note{n}"},
                }
            )
        if step == "edit":
            return json.dumps(
                {
                    "answer": "saved",
                    "files": {"doc.md": data["files"]["doc.md"]["content"] + " edited"},
                }
            )
        if step == "@review":
            assert "files" in data
            if data["files"]["doc.md"]["content"] == "v1 edited":
                return json.dumps(
                    {
                        "decision": "revise",
                        "reason": "fix",
                        "checks": [False],
                        "target": "write",
                    }
                )
            return json.dumps(
                {"decision": "accept", "reason": "good", "checks": [True]}
            )
        return "OK"

    runtimes = {a: Adapter(a, Path(__file__), "result", a) for a in "abc"}
    with TestClient(create_app(tmp_path, runtimes, worker)) as c:
        assert c.get("/api/workspaces").status_code == 401
        c.headers["Authorization"] = "Bearer " + (tmp_path / "token").read_text()
        for a in runtimes:
            c.post("/api/agents", json={"id": a, "adapter": a})
        yield c, seen


def space(c):
    return c.post("/api/workspaces", json={"name": "test"}).json()["id"]


def put(c, w, path="doc.md", text="hello", base=0):
    return c.put(
        f"/api/workspaces/{w}/files",
        json={"path": path, "content": text, "base_version": base},
    )


def draft(c, **extra):
    r = c.post("/api/tasks", json={"goal": "test", "steps": [WRITE, EDIT], **extra})
    assert r.status_code == 201, r.text
    return "/api/tasks/" + r.json()["id"]


def run(c, p, status="COMPLETED"):
    assert c.post(p + "/approve", json=APPROVE).status_code == 200
    return finish(c, p, status)


def finish(c, p, status):
    for _ in range(120):
        t = c.get(p).json()
        if t["status"] not in {"QUEUED", "RUNNING", "VERIFYING"}:
            break
        time.sleep(0.01)
    assert t["status"] == status, t
    return t


def test_round_trip_and_isolation(lab):
    c, seen = lab
    other = {
        "id": "other",
        "agent": "c",
        "instruction": "independent",
        "needs": ["write"],
    }
    p = draft(c, steps=[WRITE, EDIT, other])
    t = run(c, p)
    ws = "/api/workspaces/" + t["plan"]["workspace_id"]
    records = c.get(p + "/messages").json()
    assert records[0]["deliveries"][0]["recipient_agent"] == "b"
    assert records[0]["source"] == t["steps"]["write"]["file_id"]
    assert "messages" not in dict(seen)["other"] and "files" not in dict(seen)["other"]
    assert dict(seen)["edit"]["messages"][0]["body"] == "note1"
    assert c.get(p + "/messages?recipient=other").json() == []
    assert "note1" not in c.get(p + "/events").text
    assert c.get(ws + "/download?path=doc.md&number=1").text == "v1"
    assert c.get(ws + "/download?path=doc.md").text == "v1 edited"
    assert "\n+v1 edited" in c.get(ws + "/diff?path=doc.md&old=1&new=2").json()["diff"]
    assert "+v1 edited" in c.get(ws + "/diff?path=doc.md&old=1&new=2").json()["diff"]
    with ZipFile(io.BytesIO(c.get(ws + "/export").content)) as z:
        assert z.read("doc.md") == b"v1 edited"
    assert c.get(draft(c) + "/messages").json() == []
    restore = ws + "/restore?path=doc.md&number=1&base_version=2"
    assert c.post(restore).json()["version"] == 3
    assert c.post(restore).status_code == 409
    assert c.get(ws + "/download?path=doc.md").text == "v1"
    assert c.get(ws + "/download?path=doc.md&number=2").text == "v1 edited"


@pytest.mark.parametrize(
    "path", ["../a", "C:/data", "a\\b", "NUL.txt", "sub/..", "a:secret", "/etc", "a."]
)
def test_bad_name(lab, path):
    c, _ = lab
    assert put(c, space(c), path).status_code == 422


def test_unknown_or_stale(lab):
    c, seen = lab
    w = space(c)
    assert put(c, w).status_code == 200
    assert put(c, w).status_code == 409
    assert put(c, w, "DOC.md").status_code == 409
    job = {
        "goal": "read",
        "workspace_id": space(c),
        "sources": {"doc.md": 1},
        "steps": [
            {"agent": "a", "instruction": "read", "id": "read", "reads": ["doc.md"]}
        ],
    }
    assert c.post("/api/tasks", json=job).status_code == 404
    job["workspace_id"] = w
    p = draft(c, **job)
    assert put(c, w, text="later", base=1).status_code == 200
    run(c, p)
    assert seen[0][1]["files"]["doc.md"]["content"] == "hello"
    assert put(c, w, "资料/说明.txt", "你好").status_code == 200
    assert (
        c.get(f"/api/workspaces/{w}/download", params={"path": "资料/说明.txt"}).text
        == "你好"
    )


@pytest.mark.parametrize(
    "bad",
    [
        [{**WRITE, "send_to": ["unknown"]}, EDIT],
        [WRITE, {**EDIT, "needs": []}],
        [{**WRITE, "send_to": []}, {**EDIT, "reads": [], "needs": []}],
        [{**WRITE, "send_to": [], "reads": ["missing"]}],
    ],
)
def test_invalid_graph(lab, bad):
    c, _ = lab
    assert c.post("/api/tasks", json={"goal": "x", "steps": bad}).status_code == 422


def test_rework(lab):
    c, seen = lab
    p = draft(c, supervision={"reviewer": "c", "extra_calls": 3})
    t = run(c, p)
    assert t["steps"]["edit"]["consumed"] == {"doc.md": 3}
    assert t["steps"]["edit"]["published"] == {"doc.md": 4}
    assert [d["messages"][0]["body"] for k, d in seen if k == "edit"] == [
        "note1",
        "note2",
    ]
    assert [d.get("previous_draft") for k, d in seen if k == "write"] == [
        None,
        {"doc.md": "v1"},
    ]
    assert [m["current"] for m in c.get(p + "/messages").json()] == [False, True]


def test_unapproved_output(lab):
    c, _ = lab
    p = draft(c, steps=[{**WRITE, "send_to": []}])
    t = run(c, p, "FAILED")
    assert t["error"] == "INVALID_HANDOFF"
    assert c.get("/api/workspaces/" + t["plan"]["workspace_id"] + "/files").json() == []
    assert not c.get(p + "/messages").json()


def test_concurrent_changes(lab):
    c, _ = lab
    w = space(c)
    p = draft(c, workspace_id=w, goal="slow")
    q = draft(c, workspace_id=w)
    assert c.post(p + "/approve", json=APPROVE).status_code == 200
    put(c, w, text="user update")
    assert c.post(q + "/approve", json=APPROVE).status_code == 409
    assert finish(c, p, "FAILED")["error"] == "VERSION_CONFLICT"
    assert c.get(f"/api/workspaces/{w}/download?path=doc.md").text == "user update"
    assert c.get(p + "/messages").json() == []
    new = c.post(p + "/retry").json()
    assert new["plan"]["workspace_id"] != w
    run(c, "/api/tasks/" + new["id"])
    assert c.get(f"/api/workspaces/{w}/download?path=doc.md").text == "user update"


def test_filename_hierarchy(lab):
    c, _ = lab
    w = space(c)
    assert put(c, w, "doc/first").status_code == 200
    assert put(c, w, "doc").status_code == 409
    assert put(c, w, "doc/first/second").status_code == 409


def test_rollback_after_partial_publish(tmp_path):
    from hub.store import Store
    from hub.workspace import create, listing, put

    db = Store(tmp_path)
    space_id = create(db, "rollback")["id"]
    with pytest.raises(OSError), db.publication():
        put(db, space_id, "one.md", 0, "test", "a")
        raise OSError("failed second write")
    assert not listing(db, space_id)
    assert not list((tmp_path / "files").iterdir())
    db.db.close()
