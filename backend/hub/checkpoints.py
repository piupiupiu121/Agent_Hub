"""Validate a durable DAG checkpoint without executing or modifying the task."""

import json

from fastapi import HTTPException
from pydantic import ValidationError

from . import artifacts, collaboration, projects, workspace
from .models import Plan


def require(condition):
    if not condition:
        raise HTTPException(409, "INVALID_CHECKPOINT")


def preview(engine, task):
    if task["status"] not in {"FAILED", "INTERRUPTED", "CANCELLED"} or not task.get(
        "approval"
    ):
        raise HTTPException(409, "NOT_RESUMABLE")
    if any(tid == task["id"] for tid, _ in engine.running):
        raise HTTPException(409, "TASK_CLEANUP_PENDING")
    if task.get("error") in ("REVIEW_REJECTED", "REVIEW_BUDGET_EXHAUSTED"):
        raise HTTPException(409, "REVIEW_DECISION_FINAL")
    db = engine.store
    try:
        plan = Plan.model_validate(task["plan"])
    except (ValidationError, KeyError):
        raise HTTPException(409, "INVALID_CHECKPOINT") from None
    # Agent IDs can be deleted and registered against a different CLI after failure.
    for agent, route in task["routes"].items():
        if agent in ("@sandbox", "@mcp"):
            continue
        rows = db.rows("SELECT adapter FROM agents WHERE id=?", agent)
        if rows:
            adapter = rows[0]["adapter"]
            runtime = engine.registry.get(adapter)
            original = task.get("route_adapters", {}).get(agent)
            if (original and original != adapter) or (
                runtime and runtime.route != route
            ):
                raise HTTPException(409, "AGENT_ROUTE_CHANGED")
    projects.validate(db, plan)
    collaboration.preflight(db, task)
    space = plan.workspace_id
    for path, n in plan.sources.items():
        workspace.read(db, space, path, n)
    done = []
    pending = []
    uncertain = []
    states = task["steps"]
    require(set(states) == {s.id for s in plan.steps})
    for step in plan.steps:
        state = states[step.id]
        if state["status"] != "COMPLETED":
            require(state["status"] in ("FAILED", "INTERRUPTED", "SKIPPED", "PENDING"))
            pending.append(step.id)
            if state["status"] in ("FAILED", "INTERRUPTED"):
                uncertain.append(step.id)
            if correction := state.get("correction"):
                db.read(correction["file"])
                for path, n in correction.get("prior_versions", {}).items():
                    workspace.read(db, space, path, n)
            continue

        require(set(step.needs) <= set(done))
        file_id = state.get("file_id")
        require(
            db.rows(
                "SELECT 1 FROM files WHERE id=? AND task=? AND step=?",
                file_id,
                task["id"],
                step.id,
            )
        )
        result = db.read(file_id)
        if step.tool:
            require(set(step.artifacts) == set(state.get("artifacts", {})))
            for path in step.artifacts:
                artifacts.read(db, task, step.id, path)
            try:
                report = json.loads(result)
            except ValueError:
                raise HTTPException(409, "INVALID_CHECKPOINT") from None
            require(
                isinstance(report, dict)
                and report.get("tool") == step.tool
                and report.get("exit_code") == 0
            )
            runs = db.rows(
                "SELECT status,details FROM tool_runs WHERE task=? AND step=? AND tool=? ORDER BY rowid DESC LIMIT 1",
                task["id"],
                step.id,
                step.tool,
            )
            require(runs and runs[0]["status"] == "PASSED")
            require(
                json.loads(runs[0]["details"])["versions"] == state.get("consumed", {})
            )
        published = state.get("published", {})
        require(set(published) == set(step.writes))
        for path, n in published.items():
            item = workspace.version(db, space, path, n)
            require(item["task"] == task["id"] and item["step"] == step.id)
            db.read(item["file_id"])

        inputs = {path: plan.sources.get(path) for path in step.reads}
        for parent in plan.steps:
            if parent.id in step.needs:
                for path, n in states[parent.id].get("published", {}).items():
                    if path in inputs:
                        inputs[path] = n
        require(state.get("consumed", {}) == inputs)
        recipients = db.rows(
            "SELECT recipient FROM messages WHERE task=? AND source=?",
            task["id"],
            file_id,
        )
        require(sorted(m["recipient"] for m in recipients) == sorted(step.send_to))
        done.append(step.id)

    if not pending and task.get("planning"):
        raise HTTPException(409, "PLANNING_RETRY_REQUIRED")
    if plan.supervision:
        reviews = task.get("reviews", [])
        if reviews and reviews[-1]["revision"] == task["revision"]:
            # A crash between recording a verdict and applying it is ambiguous.
            raise HTTPException(409, "REVIEW_ALREADY_RECORDED")
        if not pending:
            uncertain.append("@review")
    required = len(pending) + int(bool(plan.supervision))
    limit = max(task["call_limit"], task["calls"] + required)
    return {
        "task": task["id"],
        "revision": task["revision"],
        "status": task["status"],
        "error": task.get("error"),
        "reuse": done,
        "pending": pending,
        "review_required": bool(plan.supervision),
        "check_external_state": uncertain,
        "requires_external_processing": any(k != "@sandbox" for k in task["routes"]),
        "requires_mcp": any(s.agent == "@mcp" for s in plan.steps),
        "requires_tools": any(s.tool for s in plan.steps),
        "calls_used": task["calls"],
        "call_limit": limit,
        "additional_calls": limit - task["call_limit"],
    }
