"""Owner-managed local snapshots. CLI workers receive no root or host paths."""

import difflib
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path

from fastapi import HTTPException

from . import cache, extensions, sandbox, workspace
from .models import (
    PROJECT_FILES,
    ApplyChange,
    Plan,
    Project,
    ProjectRun,
    Scan,
    Step,
    safe_path,
)
from .store import now, uid
from .tool_registry import SCRIPT_EXTENSIONS, TOOLS

EXTENSIONS = {
    ".py",
    ".txt",
    ".md",
    ".json",
    ".csv",
    ".toml",
    ".js",
    ".cjs",
    ".mjs",
    ".java",
    ".xml",
    ".ts",
    ".tsx",
    ".jsx",
    ".vue",
    ".scss",
    ".properties",
    ".sql",
    ".gradle",
    ".kt",
    ".css",
    ".html",
    ".yaml",
    ".yml",
}
SENSITIVE = re.compile(
    r"(?i)(^|[./_-])(secret[s]?|password[s]?|token[s]?|credentials?|private|id_rsa|env|auth|keys?)([./_-]|$)"
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def guard_path(path):
    for part in (*reversed(path.parents), path):
        s = part.lstat()
        if (
            stat.S_ISLNK(s.st_mode)
            or getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise HTTPException(403, "LINK_DENIED")
    return s


def local_root(raw, hub):
    root = Path(raw)
    if (
        not root.is_absolute()
        or raw.startswith(("\\\\", "//"))
        or ".." in root.parts
        or root == root.parent
    ):
        raise HTTPException(403, "INVALID_ROOT")
    if os.name == "nt":
        import ctypes

        if (
            not re.fullmatch("[a-zA-Z]:", root.drive)
            or ctypes.windll.kernel32.GetDriveTypeW(root.anchor) != 3
        ):
            raise HTTPException(403, "LOCAL_DRIVE_REQUIRED")
    guard_path(root)
    canonical = root.resolve(strict=True)
    if (
        not canonical.is_dir()
        or canonical == Path.home()
        or canonical.is_relative_to(hub.resolve())
    ):
        raise HTTPException(403, "PROTECTED_ROOT")
    return canonical


def checked(root, name, hub):
    p = root / name
    if (
        p.suffix.lower() not in EXTENSIONS
        or SENSITIVE.search(name)
        or p.is_relative_to(hub.resolve())
        or p.is_relative_to(Path(__file__).resolve().parents[1])
    ):
        raise HTTPException(403, "PROTECTED_FILE")
    guard_path(p.parent)
    if not p.parent.resolve(strict=True).is_relative_to(root):
        raise HTTPException(403, "OUTSIDE_ROOT")
    try:
        info = guard_path(p)
    except FileNotFoundError:
        return p, None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not p.resolve(strict=True).is_relative_to(root)
    ):
        raise HTTPException(403, "UNSAFE_FILE")
    with p.open("rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise HTTPException(409, "LOCAL_FILE_CHANGED")
        data = handle.read(262145)
    if len(data) > 262144 or b"\x00" in data:
        raise HTTPException(422, "TEXT_ONLY")
    try:
        data.decode("utf8")
    except UnicodeError:
        raise HTTPException(422, "UTF8_REQUIRED") from None

    return p, data


def register(db, body):
    if not body.confirm_local_access:
        raise HTTPException(403, "LOCAL_ACCESS_NOT_CONFIRMED")
    root = local_root(body.root, db.root)
    if len(set(body.files)) != len(body.files):
        raise HTTPException(422, "DUPLICATE_FILE")
    for command in body.commands:
        extensions.resolve(db, command)
    paths = set(body.files) | set(body.writable)
    total = 0
    if (
        len({p.casefold() for p in paths}) != len(paths)
        or not set(body.scripts) <= paths
        or any(not p.endswith(SCRIPT_EXTENSIONS) for p in body.scripts)
    ):
        raise HTTPException(422, "INVALID_PATH_SCOPE")
    for agent in body.agents:
        db.agent(agent)
    base = {}
    snapshots = {}
    for path in sorted(paths):
        _, data = checked(root, path, db.root)
        if (path in body.files) != (data is not None):
            raise HTTPException(409, "EXPECTED_EXISTING_INPUT_OR_NEW_OUTPUT")
        base[path] = digest(data) if data is not None else None
        if data is not None:
            total += len(data)
            if total > 4 * 1024 * 1024:
                raise HTTPException(413, "PROJECT_TOO_LARGE")
            snapshots[path] = data.decode("utf8")
    key = uid()
    policy = {**body.model_dump(), "root": str(root), "base": base, "workspace_id": key}
    with db.publication():
        db.db.execute("INSERT INTO workspaces VALUES(?,?,?)", (key, body.name, now()))
        db.db.execute("INSERT INTO projects VALUES(?,?,1)", (key, json.dumps(policy)))
        for path, text in snapshots.items():
            workspace.put(db, key, path, 0, text, "@project")
        db.log(None, "PROJECT_AUTHORIZED", detail=key)
    return {**policy, "sources": dict.fromkeys(snapshots, 1)}


def policy(db, space):
    rows = db.rows("SELECT * FROM projects WHERE id=?", space)
    if not rows:
        return None
    if not rows[0]["enabled"]:
        raise HTTPException(403, "PROJECT_REVOKED")
    return json.loads(rows[0]["body"])


def validate(db, plan):
    project = policy(db, plan.workspace_id)
    if not project:
        if any(s.tool for s in plan.steps):
            raise HTTPException(403, "PROJECT_REQUIRED")
        return
    allowed = set(project["agents"])
    if (
        plan.supervision
        and not {plan.supervision.reviewer, *plan.supervision.fallback_agents}
        <= allowed
    ):
        raise HTTPException(403, "AGENT_NOT_AUTHORIZED")
    for step in plan.steps:
        if step.tool:
            if step.tool not in project["commands"] or (
                step.script and step.script not in project["scripts"]
            ):
                raise HTTPException(403, "COMMAND_DENIED")
            tool = extensions.resolve(db, step.tool)
            if step.cache_id:
                cache.lookup(
                    db,
                    plan.workspace_id,
                    step.cache_id,
                    tool.runtime,
                    [*step.reads, *step.artifact_inputs],
                )
            if any(SENSITIVE.search(p) for p in step.artifacts):
                raise HTTPException(403, "PROTECTED_ARTIFACT")
            if step.agent == "@mcp" and (
                step.reads[0] not in project["files"]
                or step.reads[0] in project["writable"]
                or plan.sources.get(step.reads[0]) != 1
            ):
                raise HTTPException(403, "MCP_INPUT_MUST_BE_PINNED")
        elif step.agent not in allowed:
            raise HTTPException(403, "AGENT_NOT_AUTHORIZED")
        if not set(step.writes) <= set(project["writable"]) or not set(
            step.reads
        ) <= set(project["base"]):
            raise HTTPException(403, "FILE_DENIED")


def proposal(db, key, task, path, number):
    project = policy(db, key)
    if not project or path not in project["writable"]:
        raise HTTPException(403, "WRITE_DENIED")
    t = db.get(task)
    if (
        t["status"] != "COMPLETED"
        or t["plan"].get("workspace_id") != key
        or t.get("acceptance", {}).get("accepted") is False
    ):
        raise HTTPException(409, "TASK_NOT_ELIGIBLE")
    item = workspace.version(db, key, path, number)
    if (
        item["task"] != task
        or item["agent"].startswith("@")
        or workspace.head(db, key, path) != number
    ):
        raise HTTPException(409, "INVALID_WRITE_SOURCE")
    tested = any(
        s.get("tool") in TOOLS
        and TOOLS[s["tool"]].test_report
        and t["steps"][s["id"]]["status"] == "COMPLETED"
        and t["steps"][s["id"]].get("consumed", {}).get(path) == number
        for s in t["plan"]["steps"]
    )
    if not tested:
        raise HTTPException(409, "TEST_REQUIRED_FOR_VERSION")
    root = local_root(project["root"], db.root)
    dest, original = checked(root, path, db.root)
    for p, base in project["base"].items():
        data = checked(root, p, db.root)[1]
        if (digest(data) if data is not None else None) != base:
            raise HTTPException(409, "LOCAL_FILE_CHANGED")
    candidate = db.read(item["file_id"])
    if original == candidate:
        raise HTTPException(409, "NO_CHANGE")
    info = {
        "task": task,
        "version": number,
        "path": path,
        "before": project["base"][path],
        "after": digest(candidate),
        "workspace_id": key,
    }
    info["digest"] = digest(json.dumps(info, sort_keys=True).encode())
    return info, project, dest, original, candidate


def apply(db, key, body):
    if not body.confirm_write:
        raise HTTPException(403, "EXPLICIT_WRITE_REQUIRED")
    info, project, path, old, data = proposal(
        db, key, body.task, body.path, body.version
    )
    if not secrets.compare_digest(info["digest"], body.digest):
        raise HTTPException(409, "STALE_PROPOSAL")
    db.event(body.task, "WRITE_APPROVED", None, body.digest)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, prefix="hub-", suffix=".tmp"
    ) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        fresh, current = checked(Path(project["root"]), body.path, db.root)
        if fresh != path or current != old:
            raise HTTPException(409, "LOCAL_FILE_CHANGED")
        if old is None:
            os.link(tmp.name, path)
        else:
            os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    project["base"][body.path] = info["after"]
    with db.db:
        db.db.execute(
            "UPDATE projects SET body=? WHERE id=?", (json.dumps(project), key)
        )
        db.log(body.task, "FILE_APPLIED", detail=body.digest)
    return info


def filesystem(fn, *args):
    try:
        return fn(*args)
    except OSError:
        raise HTTPException(409, "LOCAL_IO_ERROR") from None


EXCLUDED = {
    "node_modules",
    "target",
    "build",
    "dist",
    "venv",
    "vendor",
    "maven-repository",
    "coverage",
    "__pycache__",
}


def scan(db, body):
    if not body.confirm_local_access:
        raise HTTPException(403, "LOCAL_ACCESS_NOT_CONFIRMED")
    root = local_root(body.root, db.root)
    names = []
    total = 0
    seen = 0
    backend = Path(__file__).resolve().parents[1]
    if root.is_relative_to(backend):
        raise HTTPException(403, "PROTECTED_ROOT")
    for directory, dirs, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        guard_path(parent)
        seen += len(dirs) + len(files)
        if seen > 10000:
            raise HTTPException(413, "SCAN_TOO_LARGE")
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".")
            and d.lower() not in EXCLUDED
            and not (parent / d).is_symlink()
            and not (parent / d).is_junction()
            and not (parent / d).is_relative_to(db.root.resolve())
            and not (parent / d).is_relative_to(Path(__file__).resolve().parents[1])
        ]
        for name in files:
            path = (parent / name).relative_to(root).as_posix()
            if (
                len(path) > 160
                or Path(name).suffix.lower() not in EXTENSIONS
                or SENSITIVE.search(path)
            ):
                continue
            try:
                safe_path(path)
                info = guard_path(parent / name)
            except (HTTPException, ValueError):
                continue
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > 262144
            ):
                continue
            names.append(path)
            total += info.st_size
            if len(names) > PROJECT_FILES or total > 4 * 1024 * 1024:
                raise HTTPException(413, "SELECT_SMALLER_PROJECT")
    return {"files": sorted(names), "bytes": total}


def routes(api, store, engine):
    @api.get("/tools")
    async def tools():
        return await sandbox.catalog(store())

    @api.post("/projects/scan")
    async def scan_files(body: Scan):
        return filesystem(scan, store(), body)

    @api.post("/projects/{key}/run-plan", status_code=201)
    async def run_plan(key: str, body: ProjectRun):
        db = store()
        project = policy(db, key)
        if not project:
            raise HTTPException(404, "UNKNOWN_PROJECT")
        if body.tool.startswith("mcp."):
            raise HTTPException(422, "MCP_REQUIRES_SINGLE_INPUT")
        sources = {item["path"]: item["version"] for item in workspace.listing(db, key)}
        try:
            step = Step(
                id="run",
                agent="@sandbox",
                instruction=body.tool,
                tool=body.tool,
                reads=list(sources),
                script=body.script,
                artifacts=body.artifacts,
                cache_id=body.cache_id,
            )
            plan = Plan(
                workspace_id=key,
                goal=body.tool,
                sources=sources,
                steps=[step],
                timeout=body.timeout,
            )
        except ValueError:
            raise HTTPException(422, "INVALID_PROJECT_INPUT") from None
        return engine().draft(plan)

    @api.post("/projects", status_code=201)
    async def create(body: Project):
        return filesystem(register, store(), body)

    @api.get("/projects")
    async def projects():
        return [
            {**json.loads(row["body"]), "enabled": bool(row["enabled"])}
            for row in store().rows("SELECT * FROM projects")
        ]

    @api.post("/projects/{key}/revoke")
    async def revoke(key: str):
        db = store()
        if not policy(db, key):
            raise HTTPException(404, "UNKNOWN_PROJECT")
        affected = {
            key,
            *(
                r["child"]
                for r in db.rows(
                    "SELECT child FROM worktrees WHERE parent=? AND removed=0", key
                )
            ),
        }
        with db.db:
            db.db.executemany(
                "UPDATE projects SET enabled=0 WHERE id=?", [(k,) for k in affected]
            )
            db.log(None, "PROJECT_REVOKED", detail=key)
        for t in db.active():
            if t["plan"].get("workspace_id") in affected:
                engine().abort(t, "CANCELLED", "PROJECT_REVOKED")
        return {"revoked": True}

    @api.get("/projects/{key}/diff")
    async def diff(key: str, task: str, path: str, version: int):
        info, _, _, old, data = filesystem(proposal, store(), key, task, path, version)
        info["diff"] = "\n".join(
            difflib.unified_diff(
                (old or b"").decode().splitlines(),
                data.decode().splitlines(),
                path,
                path,
                lineterm="",
            )
        )
        info["content"] = data.decode()
        return info

    @api.post("/projects/{key}/apply")
    async def commit(key: str, body: ApplyChange):
        return filesystem(apply, store(), key, body)

    @api.get("/tasks/{task}/tools")
    async def history(task: str):
        db = store()
        db.get(task)
        return [
            {**r, "details": json.loads(r["details"])}
            for r in db.rows(
                "SELECT * FROM tool_runs WHERE task=? ORDER BY rowid", task
            )
        ]
