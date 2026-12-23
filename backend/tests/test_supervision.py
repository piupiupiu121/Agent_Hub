import asyncio
import json
import time
from collections import Counter
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub.adapters import Adapter, RunError
from hub.api import create_app

OK = {"decision": "accept", "checks": [True], "reason": "matches"}
FIX = {"decision": "revise", "checks": [False], "target": "x", "reason": "missing"}
STEP = {"agent": "a", "id": "x", "instruction": "first"}
MORE = {
    "decision": "supplement",
    "checks": [False],
    "reason": "missing summary",
    "addition": {
        "id": "summary",
        "agent": "a",
        "instruction": "summarize",
        "needs": ["x"],
    },
}


@pytest.fixture
def sim(tmp_path):
    calls = []
    reviews = []

    async def run(agent, prompt, cwd, notify):
        body = json.loads(prompt.split("\n", 1)[1])
        step = cwd.parent.name
        calls.append((agent.label, step, body))
        if step == "@review":
            reply = reviews.pop(0)
            if reply == "pause":
                await asyncio.sleep(60)
            return json.dumps(reply)
        if agent.label == "a" and body["instruction"] == "fail":
            raise RunError("CLI_EXIT")
        if body["instruction"] == "timeout":
            raise TimeoutError
        return "version" + str(len(calls))

    adapters = {k: Adapter(k, Path(__file__), "result", k) for k in "abc"}
    with TestClient(create_app(tmp_path, adapters, run)) as c:
        c.headers["Authorization"] = "Bearer " + (tmp_path / "token").read_text()
        for name in adapters:
            c.post("/api/agents", json={"id": name, "adapter": name})
        yield c, calls, reviews


def approve(c, p, rev=1):
    return c.post(
        p + "/approve", json={"revision": rev, "allow_external_processing": True}
    )


def start(c, steps=None, **kwargs):
    r = c.post(
        "/api/tasks",
        json={
            "goal": "review",
            "steps": steps or [STEP],
            "supervision": {"reviewer": "b", "criteria": ["valid"], **kwargs},
        },
    )
    assert r.status_code == 201
    path = "/api/tasks/" + r.json()["id"]
    assert approve(c, path).status_code == 200
    return path


def done(c, p, status="COMPLETED"):
    for _ in range(150):
        t = c.get(p).json()
        if t["status"] == status:
            return t
        time.sleep(0.005)
    raise AssertionError(t)


def test_revise_only_affected(sim):
    c, calls, reviews = sim
    reviews.extend([FIX, OK])
    p = start(
        c,
        [
            STEP,
            {**STEP, "id": "independent", "agent": "c"},
            {**STEP, "id": "y", "needs": ["x"]},
        ],
        extra_calls=3,
    )
    t = done(c, p)
    assert Counter(s for _, s, _ in calls) == {
        "x": 2,
        "y": 2,
        "independent": 1,
        "@review": 2,
    }
    assert t["calls"] == t["call_limit"] == 7
    assert t["reviews"][-1]["decision"] == "accept"
    assert len(c.get(p + "/plans").json()) == 2
    assert "@prior" in [b for _, s, b in calls if s == "x"][-1]["inputs"]
    assert (
        c.post(p + "/acceptance", json={"accepted": False}).json()["acceptance"][
            "accepted"
        ]
        is False
    )
    assert c.post(p + "/acceptance", json={"accepted": True}).status_code == 409


def test_reassign_and_history(sim):
    c, calls, reviews = sim
    reviews.append(OK)
    p = start(
        c, [{**STEP, "instruction": "fail"}], fallback_agents=["c"], extra_calls=1
    )
    t = done(c, p)
    assert t["adjustments"][0]["to"] == "c"
    assert [a for a, _, _ in calls] == ["a", "c", "b"]
    rows = c.post("/api/routing/preview", json={"goal": "review"}).json()
    assert rows[0]["id"] == "c" and rows[-1]["successes"] == 0
    assert (
        c.put("/api/agents/b/profile", json={"skills": ["review"]}).status_code == 200
    )
    assert (
        c.post("/api/tasks/plan", json={"goal": "review"}).json()["plan"]["steps"][0][
            "agent"
        ]
        == "b"
    )


def test_supplement_requires_revision(sim):
    c, calls, reviews = sim
    reviews.extend([MORE, OK])
    p = start(c)
    t = done(c, p, "WAITING_APPROVAL")
    assert t["supplement_pending"] and len(calls) == 2
    assert approve(c, p).status_code == 409
    assert approve(c, p, 2).status_code == 200
    assert done(c, p)["calls"] == 4
    assert [step for _, step, _ in calls] == ["x", "@review", "summary", "@review"]


@pytest.mark.parametrize(
    "reply,reason",
    [
        (FIX, "REVIEW_BUDGET_EXHAUSTED"),
        ({**OK, "checks": [False]}, "INVALID_VERDICT"),
        ({**OK, "checks": [True, True]}, "INVALID_VERDICT"),
        ({**FIX, "target": "bogus"}, "INVALID_VERDICT"),
        ({**MORE, "addition": {**MORE["addition"], "agent": "c"}}, "INVALID_VERDICT"),
        (
            {"decision": "reject", "checks": [False], "reason": "incorrect"},
            "REVIEW_REJECTED",
        ),
    ],
)
def test_fail_closed(sim, reply, reason):
    c, calls, reviews = sim
    reviews.append(reply)
    p = start(c, extra_calls=0)
    assert done(c, p, "FAILED")["error"] == reason
    assert len(calls) == 2


def test_cancel_verification(sim):
    c, _, reviews = sim
    reviews.append("pause")
    p = start(c)
    done(c, p, "VERIFYING")
    assert c.post(p + "/cancel").json()["status"] == "CANCELLED"
    reviews.append(OK)
    assert done(c, start(c))["status"] == "COMPLETED"


def test_timeout_not_replayed(sim):
    c, calls, _ = sim
    p = start(c, [{**STEP, "instruction": "timeout"}], fallback_agents=["c"])
    assert done(c, p, "FAILED")["error"] == "TIMEOUT"
    assert len(calls) == 1


def test_budget_must_cover_all_descendants(sim):
    c, calls, reviews = sim
    reviews.append(FIX)
    p = start(c, [STEP, {**STEP, "id": "child", "needs": ["x"]}], extra_calls=2)
    t = done(c, p, "FAILED")
    assert t["error"] == "REVIEW_BUDGET_EXHAUSTED"
    assert len(calls) == 3 and not t["adjustments"]


def test_preserve_criteria_when_editing(sim):
    c, _, reviews = sim
    reviews.append(OK)
    body = {"goal": "review", "steps": [STEP]}
    t = c.post(
        "/api/tasks", json={**body, "supervision": {"reviewer": "b", "extra_calls": 0}}
    ).json()
    p = "/api/tasks/" + t["id"]
    edit = c.put(p + "/plan?revision=1", json=body).json()
    assert edit["plan"]["supervision"]["reviewer"] == "b"
    assert approve(c, p, 2).status_code == 200
    assert done(c, p)["reviews"][0]["decision"] == "accept"


def test_retry_without_granting_other_runtime(sim):
    c, calls, _ = sim
    p = start(c, [{**STEP, "instruction": "fail"}], extra_calls=5)
    t = done(c, p, "FAILED")
    assert [a for a, _, _ in calls] == ["a", "a"]
    assert t["calls"] == 2 and t["error"] == "CLI_EXIT"


def test_recover_review_without_replay(tmp_path):
    from hub.store import Store

    store = Store(tmp_path)
    store.save(
        {
            "id": "review",
            "status": "VERIFYING",
            "steps": {"work": {"status": "COMPLETED"}},
        },
        "TEST",
    )
    store.db.close()
    with TestClient(create_app(tmp_path)) as c:
        c.headers["Authorization"] = "Bearer " + (tmp_path / "token").read_text()
        assert c.get("/api/tasks/review").json()["status"] == "INTERRUPTED"


def test_resume_just_review(sim):
    c, calls, reviews = sim
    reviews.append("pause")
    p = start(c, extra_calls=0)
    done(c, p, "VERIFYING")
    assert c.post(p + "/cancel").status_code == 200
    preview = c.get(p + "/resume-preview").json()
    assert preview["reuse"] == ["x"] and preview["pending"] == []
    assert preview["check_external_state"] == ["@review"]
    reviews.append(OK)
    r = c.post(
        p + "/resume",
        json={"revision": 1, "confirm_replay": True, "allow_external_processing": True},
    )
    assert r.status_code == 200, r.text
    t = done(c, p)
    assert t["calls"] == 3 and t["call_limit"] == 3
    assert [step for _, step, _ in calls] == ["x", "@review", "@review"]


def test_cannot_resume_rejection(sim):
    c, _, reviews = sim
    reviews.append({"decision": "reject", "checks": [False], "reason": "invalid"})
    p = start(c)
    done(c, p, "FAILED")
    assert c.get(p + "/resume-preview").json()["error"] == "REVIEW_DECISION_FINAL"
