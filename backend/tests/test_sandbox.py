import asyncio
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub import sandbox
from hub.adapters import Adapter, RunError
from hub.api import create_app
from hub.store import uid

CMD = {
    "id": "tests",
    "agent": "@sandbox",
    "instruction": "tests",
    "tool": "python.unittest",
    "reads": ["calc.py", "test_calc.py"],
}
EDIT = {
    "id": "fix",
    "agent": "a",
    "instruction": "fix",
    "reads": ["calc.py"],
    "writes": ["calc.py"],
}
YES = {"revision": 1, "allow_external_processing": True, "allow_tools": True}


@pytest.fixture
def lab(tmp_path, monkeypatch):
    home = tmp_path / "data"
    code = tmp_path / "code"
    code.mkdir()
    (code / "calc.py").write_text("a=1")
    (code / "test_calc.py").write_text("import unittest")

    async def answer(agent, prompt, cwd, notify):
        assert str(code) not in prompt
        if "Create a task plan only" in prompt:
            return json.dumps({"steps": [EDIT, {**CMD, "needs": ["fix"]}]})
        if "Evaluate the supplied" in prompt:
            return json.dumps(
                {"decision": "accept", "checks": [True], "reason": "test passed"}
            )
        return json.dumps({"answer": "changed", "files": {"calc.py": "a=2"}})

    async def fake(step, files, timeout, name):
        assert "agent-hub-" in name and "test_calc.py" in files
        return 0, "test output\nHUB_TESTS_OK"

    monkeypatch.setattr(sandbox, "run", fake)
    with TestClient(
        create_app(
            home, {n: Adapter(n, Path(__file__), "result", n) for n in "ab"}, answer
        )
    ) as c:
        c.headers["Authorization"] = "Bearer " + (home / "token").read_text()
        for n in "ab":
            c.post("/api/agents", json={"id": n, "adapter": n})
        grant = {
            "name": "demo",
            "root": str(code),
            "files": ["calc.py", "test_calc.py"],
            "writable": ["calc.py"],
            "commands": ["python.unittest"],
            "agents": ["a"],
            "confirm_local_access": True,
        }
        r = c.post("/api/projects", json=grant)
        assert r.status_code == 201, r.text
        project = r.json()
        yield (
            c,
            code,
            grant,
            {
                "workspace_id": project["workspace_id"],
                "sources": project["sources"],
                "goal": "fix",
                "steps": [EDIT, {**CMD, "needs": ["fix"]}],
            },
        )


def create(c, plan):
    r = c.post("/api/tasks", json=plan)
    assert r.status_code == 201, r.text
    return "/api/tasks/" + r.json()["id"]


def run(c, plan, expected="COMPLETED"):
    path = create(c, plan)
    assert c.post(path + "/approve", json=YES).status_code == 200
    for _ in range(100):
        t = c.get(path).json()
        if t["status"] == expected:
            return t
        time.sleep(0.01)
    raise AssertionError(t)


def test_apply(lab):
    c, root, _, plan = lab
    t = run(c, plan)
    k = plan["workspace_id"]
    project = "/api/projects/" + k
    assert (root / "calc.py").read_text() == "a=1"
    args = {"task": t["id"], "path": "calc.py", "version": 2}
    r = c.get(project + "/diff", params=args).json()
    body = {**args, "digest": r["digest"], "confirm_write": True}
    assert (
        c.post(project + "/apply", json={**body, "confirm_write": False}).status_code
        == 403
    )
    assert (
        c.post(project + "/apply", json={**body, "digest": "0" * 64}).status_code == 409
    )
    (root / "test_calc.py").write_text("modified")
    assert c.post(project + "/apply", json=body).status_code == 409
    (root / "test_calc.py").write_text("import unittest")
    assert c.post(project + "/apply", json=body).status_code == 200
    assert (root / "calc.py").read_text() == "a=2"
    assert c.post(project + "/apply", json=body).status_code == 409
    assert "test output" not in c.get("/api/audit").text


def test_revoke_after_diff_prevents_apply(lab):
    c, root, _, plan = lab
    task = run(c, plan)
    project = "/api/projects/" + plan["workspace_id"]
    args = {"task": task["id"], "path": "calc.py", "version": 2}
    diff = c.get(project + "/diff", params=args).json()
    body = {**args, "digest": diff["digest"], "confirm_write": True}
    assert c.post(project + "/revoke").status_code == 200
    assert c.post(project + "/apply", json=body).status_code == 403
    assert (root / "calc.py").read_text() == "a=1"


def test_explicit_tool_approval(lab):
    c, _, _, p = lab
    path = create(c, {**p, "steps": [CMD]})
    assert (
        c.post(path + "/approve", json={**YES, "allow_tools": False}).status_code == 403
    )
    assert c.get(path + "/tools").json() == []
    assert (
        c.post(
            path + "/approve", json={**YES, "allow_external_processing": False}
        ).status_code
        == 200
    )


def test_planner_tool_approval(lab):
    c, _, _, plan = lab
    payload = {k: v for k, v in plan.items() if k != "steps"}
    t = c.post(
        "/api/tasks/plan", json={**payload, "master": "a", "agents": ["a"]}
    ).json()
    p = "/api/tasks/" + t["id"]
    assert c.post(p + "/approve", json={**YES, "allow_tools": False}).status_code == 200
    for _ in range(100):
        t = c.get(p).json()
        if t["status"] == "WAITING_APPROVAL":
            break
        time.sleep(0.01)
    assert t["revision"] == 2 and t["plan"]["steps"][1]["agent"] == "@sandbox"
    assert (
        c.post(
            p + "/approve", json={**YES, "revision": 2, "allow_tools": False}
        ).status_code
        == 403
    )
    assert c.get(p + "/tools").json() == []
    assert c.post(p + "/approve", json={**YES, "revision": 2}).status_code == 200
    for _ in range(100):
        t = c.get(p).json()
        if t["status"] == "COMPLETED":
            break
        time.sleep(0.01)
    assert t["status"] == "COMPLETED" and t["reviews"][0]["decision"] == "accept"


def test_no_tests_no_apply(lab):
    c, _, _, p = lab
    t = run(c, {**p, "steps": [EDIT]})
    r = c.get(
        "/api/projects/" + p["workspace_id"] + "/diff",
        params={"task": t["id"], "path": "calc.py", "version": 2},
    )
    assert r.status_code == 409 and r.json()["error"] == "TEST_REQUIRED_FOR_VERSION"


@pytest.mark.parametrize(
    "step,status",
    [
        ({**EDIT, "agent": "b"}, 403),
        ({**EDIT, "reads": ["test_calc.py"], "writes": ["test_calc.py"]}, 403),
        ({**CMD, "tool": "python.check"}, 403),
        ({**CMD, "tool": "python.run", "script": "calc.py"}, 403),
        ({**CMD, "tool": "powershell"}, 422),
        ({**CMD, "writes": ["calc.py"]}, 422),
        ({**CMD, "args": ["--help"]}, 422),
        ({**CMD, "agent": "a"}, 422),
    ],
)
def test_scope(lab, step, status):
    c, _, _, plan = lab
    assert c.post("/api/tasks", json={**plan, "steps": [step]}).status_code == status


def test_revoke(lab):
    c, _, _, p = lab
    task = create(c, p)
    assert c.post("/api/projects/" + p["workspace_id"] + "/revoke").status_code == 200
    assert c.post(task + "/approve", json=YES).status_code == 403


def test_links(lab):
    c, root, grant, _ = lab
    os.link(root / "calc.py", root / "alias.py")
    assert c.post("/api/projects", json=grant).status_code == 403


def test_failed_command(lab, monkeypatch):
    async def fail(*args):
        return 1, "failed test"

    monkeypatch.setattr(sandbox, "run", fail)
    c, root, _, p = lab
    t = run(c, p, "FAILED")
    assert t["error"] == "TOOL_FAILED"
    assert (root / "calc.py").read_text() == "a=1"


@pytest.mark.skipif(os.getenv("HUB_TEST_DOCKER") != "1", reason="requires local Docker")
@pytest.mark.parametrize(
    "source,expected",
    [
        (
            "import os;assert os.getuid()==65534;assert os.listdir('/sys/class/net')==['lo'];assert 'HUB_TEST_DOCKER' not in os.environ;assert not os.path.exists('/var/run/docker.sock');open('scratch','w').close()",
            0,
        ),
        ("open('/etc/demo','w')", 1),
        ("while True: pass", 137),
        ("print('a'*50000)", "OUTPUT_LIMIT"),
    ],
)
def test_real_docker(source, expected):
    step = {**CMD, "tool": "python.run", "script": "job.py", "reads": ["job.py"]}
    try:
        code, _ = asyncio.run(
            sandbox.run(step, {"job.py": source}, 2, "agent-hub-test-" + uid()[:10])
        )
    except RunError as e:
        code = str(e)
    assert code == expected


@pytest.mark.skipif(os.getenv("HUB_TEST_DOCKER") != "1", reason="requires local Docker")
@pytest.mark.parametrize("revoke", [False, True])
def test_stop_running_container(tmp_path, revoke):
    import subprocess

    home = tmp_path / "data"
    root = tmp_path / "project"
    root.mkdir()
    (root / "job.py").write_text("import time; time.sleep(40)")
    with TestClient(create_app(home)) as c:
        c.headers["Authorization"] = "Bearer " + (home / "token").read_text()
        response = c.post(
            "/api/projects",
            json={
                "name": "stop demo",
                "root": str(root),
                "files": ["job.py"],
                "commands": ["python.run"],
                "scripts": ["job.py"],
                "confirm_local_access": True,
            },
        )
        assert response.status_code == 201, response.text
        project = response.json()
        key = project["workspace_id"]
        plan = {
            "workspace_id": key,
            "goal": "stop demo",
            "sources": project["sources"],
            "steps": [
                {**CMD, "tool": "python.run", "script": "job.py", "reads": ["job.py"]}
            ],
        }
        path = create(c, plan)
        approval = {**YES, "allow_external_processing": False}
        assert c.post(path + "/approve", json=approval).status_code == 200
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            runs = c.get(path + "/tools").json()
            if runs:
                name = runs[0]["details"]["container"]
                state = subprocess.run(
                    [*sandbox.CLI, "inspect", "--format", "{{.State.Running}}", name],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if state.stdout.strip() == "true":
                    break
            time.sleep(0.15)
        else:
            pytest.fail(f"container did not start: {runs}")
        stop = f"/api/projects/{key}/revoke" if revoke else path + "/cancel"
        assert c.post(stop).status_code == 200
        assert c.get(path).json()["status"] == "CANCELLED"
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if c.get(path + "/tools").json()[0]["status"] == "CANCELLED":
                break
            time.sleep(0.1)
        else:
            pytest.fail("tool cancellation not recorded")
        assert not subprocess.check_output(
            [*sandbox.CLI, "ps", "-aq", "--filter", "name=" + name], timeout=5
        ).strip()
        if revoke:
            assert c.post("/api/tasks", json=plan).status_code == 403


def test_resume_tool_after_writer(lab, monkeypatch):
    c, _, _, plan = lab
    original = sandbox.run

    async def fail(*args):
        return 1, "failed"

    monkeypatch.setattr(sandbox, "run", fail)
    t = run(c, plan, "FAILED")
    p = "/api/tasks/" + t["id"]
    assert c.get(p + "/resume-preview").json()["reuse"] == ["fix"]
    grant = {**YES, "confirm_replay": True}
    assert (
        c.post(p + "/resume", json={**grant, "allow_tools": False}).status_code == 403
    )
    monkeypatch.setattr(sandbox, "run", original)
    assert c.post(p + "/resume", json=grant).status_code == 200
    for _ in range(100):
        final = c.get(p).json()
        if final["status"] == "COMPLETED":
            break
        time.sleep(0.01)
    assert final["status"] == "COMPLETED"
    assert final["steps"]["fix"] == t["steps"]["fix"]
    assert final["steps"]["tests"]["consumed"]["calc.py"] == 2
    assert len(c.get(p + "/tools").json()) == 2


def test_no_resume_after_revocation(lab, monkeypatch):
    c, _, _, plan = lab

    async def fail(*args):
        return 1, "failed"

    monkeypatch.setattr(sandbox, "run", fail)
    t = run(c, plan, "FAILED")
    c.post("/api/projects/" + plan["workspace_id"] + "/revoke")
    r = c.post(
        "/api/tasks/" + t["id"] + "/resume", json={**YES, "confirm_replay": True}
    )
    assert r.status_code == 403 and r.json()["error"] == "PROJECT_REVOKED"


def test_completed_sandbox_not_repeated(lab, monkeypatch):
    c, _, _, plan = lab
    count = 0

    async def run_tool(*args):
        nonlocal count
        count += 1
        if count == 2:
            return 1, "test failed"
        return 0, "ok\nHUB_TESTS_OK"

    monkeypatch.setattr(sandbox, "run", run_tool)
    plan["steps"].append({**CMD, "id": "last", "needs": ["fix", "tests"]})
    t = run(c, plan, "FAILED")
    p = "/api/tasks/" + t["id"]
    assert c.get(p + "/resume-preview").json()["reuse"] == ["fix", "tests"]
    assert (
        c.post(p + "/resume", json={**YES, "confirm_replay": True}).status_code == 200
    )
    for _ in range(100):
        if c.get(p).json()["status"] == "COMPLETED":
            break
        time.sleep(0.01)
    assert c.get(p).json()["status"] == "COMPLETED" and count == 3
    assert [r["step"] for r in c.get(p + "/tools").json()] == ["tests", "last", "last"]
