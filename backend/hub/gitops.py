"""Project-scoped Git operations. Only Hub-created worktrees can be committed or removed."""

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi import HTTPException
from pydantic import Field

from . import projects
from .adapters import NO_WINDOW
from .models import Model, Name, Project, SpaceId, Text
from .store import uid


class Worktree(Model):
    agent: Name
    head: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    confirm_create: bool = Field(strict=True)


class Commit(Model):
    message: Text
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirm_commit: bool = Field(strict=True)


class Integration(Model):
    left: SpaceId
    right: SpaceId


class ConfirmIntegration(Integration, Commit):
    pass


def git(root, *args, allow_conflicts=False):
    exe = shutil.which("git")
    if not exe:
        raise HTTPException(503, "GIT_UNAVAILABLE")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_", "HUB_", "CODEX_"))
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_LITERAL_PATHSPECS="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    try:
        proc = subprocess.run(
            [
                exe,
                "--no-pager",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "core.fsmonitor=false",
                "-c",
                "protocol.allow=never",
                "-c",
                "core.quotePath=false",
                "-c",
                "submodule.recurse=false",
                "-c",
                "commit.gpgSign=false",
                *args,
            ],
            cwd=root,
            env=env,
            creationflags=NO_WINDOW,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "GIT_TIMEOUT") from None
    except OSError:
        raise HTTPException(409, "GIT_IO_ERROR") from None
    if proc.returncode and not (allow_conflicts and proc.returncode == 1):
        raise HTTPException(409, "GIT_" + args[0].upper().replace("-", "_") + "_FAILED")
    if len(proc.stdout) > 2**20:
        raise HTTPException(413, "GIT_OUTPUT_LIMIT")
    return proc.stdout.decode("utf8", "replace").rstrip("\r\n")


def project_root(db, key):
    project = projects.policy(db, key)
    if not project:
        raise HTTPException(404, "UNKNOWN_PROJECT")
    root = projects.filesystem(projects.local_root, project["root"], db.root)
    if not (root / ".git").exists():
        raise HTTPException(409, "GIT_ROOT_REQUIRED")
    projects.filesystem(projects.guard_path, root / ".git")
    names = (
        git(root, "config", "--name-only", "--list", "--includes").lower().splitlines()
    )
    if any(
        name.startswith("filter.")
        or (name.startswith("merge.") and name.endswith(".driver"))
        or name in {"core.worktree", "diff.external"}
        for name in names
    ):
        raise HTTPException(403, "UNSUPPORTED_GIT_CONFIG")
    return project, root


def inspect_repo(root):
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise HTTPException(409, "GIT_ROOT_REQUIRED")
    head = git(root, "rev-parse", "--verify", "HEAD")
    branch = git(root, "branch", "--show-current")
    changes = git(
        root,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignore-submodules=none",
    )
    return {
        "head": head,
        "branch": branch,
        "clean": not changes,
        "changes": changes.splitlines(),
        "branches": git(
            root, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines(),
        "history": git(root, "log", "-20", "--format=%H %s").splitlines(),
    }


def owned(db, key):
    rows = db.rows("SELECT * FROM worktrees WHERE child=? AND removed=0", key)
    if not rows:
        raise HTTPException(403, "MANAGED_WORKTREE_REQUIRED")
    info = rows[0]
    _, parent = project_root(db, info["parent"])
    project, root = project_root(db, key)
    if root != parent.parent / info["folder"] or not (root / ".git").is_file():
        raise HTTPException(409, "WORKTREE_CHANGED")
    return project, root, parent, info


def review(project, root, parent, info, hub):
    state = inspect_repo(root)
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if (
        common.resolve() != (parent / ".git").resolve()
        or state["branch"] != info["branch"]
        or state["head"] != info["head"]
    ):
        raise HTTPException(409, "WORKTREE_CHANGED")
    if git(root, "diff", "--cached", "--name-only"):
        raise HTTPException(409, "STAGED_CHANGES")
    paths = git(
        root, "ls-files", "--modified", "--others", "--exclude-standard", "-z"
    ).split("\0")
    paths = sorted(set(filter(None, paths)))
    if not set(paths) <= set(project["writable"]):
        raise HTTPException(403, "UNAUTHORIZED_GIT_CHANGE")
    hashes = {}
    additions = {}
    for path in paths:
        _, data = projects.checked(root, path, hub)
        if data is None or projects.digest(data) != project["base"][path]:
            raise HTTPException(409, "UNAPPROVED_LOCAL_CHANGE")
        hashes[path] = projects.digest(data)
        if not git(root, "ls-files", "--", path):
            additions[path] = data.decode("utf8")
    diff = (
        git(root, "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--", *paths)
        if paths
        else ""
    )
    payload = {
        "head": state["head"],
        "branch": info["branch"],
        "paths": hashes,
        "diff": diff,
        "new_files": additions,
    }
    payload["digest"] = projects.digest(json.dumps(payload, sort_keys=True).encode())
    return payload


def integration(root, branches, expected):
    refs = ["refs/heads/" + b for b in branches]
    heads = [git(root, "rev-parse", "--verify", ref) for ref in refs]
    if heads != expected:
        raise HTTPException(409, "BRANCH_CHANGED")
    if heads[0] == heads[1]:
        raise HTTPException(409, "IDENTICAL_HEADS")
    tree, *conflicts = git(
        root,
        "merge-tree",
        "--write-tree",
        "--name-only",
        "--no-messages",
        *heads,
        allow_conflicts=True,
    ).splitlines()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
        raise HTTPException(409, "INVALID_MERGE_TREE")
    result = {
        "branches": branches,
        "heads": heads,
        "conflicts": conflicts,
        "tree": tree,
        "changes": git(
            root, "diff", "--no-ext-diff", "--no-textconv", "--stat", heads[0], tree
        ),
    }
    if not conflicts:
        result["digest"] = projects.digest(json.dumps(result, sort_keys=True).encode())
    return result


def integrate_inputs(db, key, body):
    _, root = project_root(db, key)
    branches = []
    expected = []
    for child in (body.left, body.right):
        rows = db.rows(
            "SELECT branch,head FROM worktrees WHERE parent=? AND child=?", key, child
        )
        if not rows or not re.fullmatch(
            r"hub/[a-z][a-z0-9_-]*-[a-f0-9]{12}", rows[0]["branch"]
        ):
            raise HTTPException(403, "FOREIGN_WORKTREE")
        branches.append(rows[0]["branch"])
        expected.append(rows[0]["head"])
    return root, branches, expected


def routes(api, store):
    lock = asyncio.Lock()

    @api.get("/projects/{key}/git")
    async def status(key: str):
        db = store()
        _, root = project_root(db, key)
        state = await asyncio.to_thread(inspect_repo, root)
        state["worktrees"] = db.rows(
            "SELECT * FROM worktrees WHERE parent=? AND removed=0", key
        )
        return state

    @api.post("/projects/{key}/git/worktrees", status_code=201)
    async def create(key: str, body: Worktree):
        async with lock:
            db = store()
            project, root = project_root(db, key)
            if not body.confirm_create or body.agent not in project["agents"]:
                raise HTTPException(403, "WORKTREE_NOT_AUTHORIZED")
            if not (root / ".git").is_dir():
                raise HTTPException(409, "PRIMARY_REPOSITORY_REQUIRED")
            state = await asyncio.to_thread(inspect_repo, root)
            if state["head"] != body.head or not state["clean"]:
                raise HTTPException(409, "DIRTY_OR_STALE_HEAD")
            token = uid()[:12]
            folder = "agent-hub-wt-" + token
            dest = root.parent / folder
            branch = "hub/" + body.agent + "-" + token
            if dest.exists() or dest.is_symlink():
                raise HTTPException(409, "WORKTREE_EXISTS")
            await asyncio.to_thread(
                git, root, "worktree", "add", "-b", branch, str(dest), body.head
            )
            try:
                current = projects.policy(db, key)
                if current != project:
                    raise HTTPException(409, "PROJECT_CHANGED")
                with db.publication():
                    grant = Project(
                        name="Worktree " + body.agent,
                        root=str(dest),
                        files=[
                            path
                            for path, digest in project["base"].items()
                            if digest is not None
                        ],
                        writable=project["writable"],
                        scripts=project["scripts"],
                        commands=project["commands"],
                        agents=[body.agent],
                        confirm_local_access=True,
                    )
                    child = projects.filesystem(projects.register, db, grant)
                    if child["base"] != project["base"]:
                        raise HTTPException(409, "WORKTREE_SNAPSHOT_MISMATCH")
                    db.db.execute(
                        "INSERT INTO worktrees VALUES(?,?,?,?,?,?,?,0)",
                        (
                            key,
                            child["workspace_id"],
                            body.agent,
                            folder,
                            branch,
                            body.head,
                            body.head,
                        ),
                    )
                    db.log(None, "WORKTREE_CREATED", detail=child["workspace_id"])
            except Exception:
                await asyncio.to_thread(git, root, "worktree", "remove", str(dest))
                raise
            return {**child, "branch": branch, "parent": key, "head": body.head}

    @api.post("/projects/{key}/git/merge-preview")
    async def merge_preview(key: str, body: Integration):
        return await asyncio.to_thread(
            integration, *integrate_inputs(store(), key, body)
        )

    @api.post("/projects/{key}/git/integrate", status_code=201)
    async def integrate(key: str, body: ConfirmIntegration):
        if not body.confirm_commit:
            raise HTTPException(403, "CONFIRM_COMMIT_REQUIRED")
        async with lock:
            db = store()
            root, branches, expected = integrate_inputs(db, key, body)
            result = await asyncio.to_thread(integration, root, branches, expected)
            if result["conflicts"] or result.get("digest") != body.digest:
                raise HTTPException(409, "CONFLICT_OR_STALE_REVIEW")
            projects.policy(db, key)
            a, b = result["heads"]
            head = git(
                root,
                "commit-tree",
                result["tree"],
                "-p",
                a,
                "-p",
                b,
                "-m",
                body.message,
            )
            branch = "hub/integration-" + uid()[:12]
            git(root, "update-ref", "refs/heads/" + branch, head, "0" * len(head))
            db.event(None, "GIT_INTEGRATED", None, head)
            return {"head": head, "branch": branch}

    @api.get("/projects/{key}/git/review")
    async def preview(key: str):
        db = store()
        return await asyncio.to_thread(
            projects.filesystem, review, *owned(db, key), db.root
        )

    @api.post("/projects/{key}/git/commit")
    async def commit(key: str, body: Commit):
        if not body.confirm_commit:
            raise HTTPException(403, "CONFIRM_COMMIT_REQUIRED")
        async with lock:
            db = store()
            project, root, parent, info = owned(db, key)
            result = await asyncio.to_thread(
                projects.filesystem, review, project, root, parent, info, db.root
            )
            if (
                not result["paths"]
                or result["digest"] != body.digest
                or project != projects.policy(db, key)
            ):
                raise HTTPException(409, "STALE_GIT_REVIEW")
            db.event(None, "GIT_COMMIT_APPROVED", None, body.digest)
            paths = list(result["paths"])
            git(root, "var", "GIT_AUTHOR_IDENT")
            git(root, "var", "GIT_COMMITTER_IDENT")
            if result["new_files"]:
                git(root, "add", "--intent-to-add", "--", *result["new_files"])
            git(root, "commit", "--only", "-m", body.message, "--", *paths)
            head = git(root, "rev-parse", "HEAD")
            with db.db:
                db.db.execute("UPDATE worktrees SET head=? WHERE child=?", (head, key))
                db.log(None, "GIT_COMMITTED", key, head)
            return {"branch": info["branch"], "head": head}

    @api.delete("/projects/{key}/git/worktree")
    async def remove(key: str, confirm_remove: bool = False):
        if not confirm_remove:
            raise HTTPException(403, "CONFIRM_REMOVE_REQUIRED")
        async with lock:
            db = store()
            project, root, parent, info = owned(db, key)
            if any(t["plan"].get("workspace_id") == key for t in db.active()):
                raise HTTPException(409, "WORKTREE_BUSY")
            projects.filesystem(review, project, root, parent, info, db.root)
            if git(root, "status", "--porcelain", "--ignored", "--untracked-files=all"):
                raise HTTPException(409, "WORKTREE_DIRTY")
            git(parent, "worktree", "remove", str(root))
            with db.db:
                db.db.execute("UPDATE worktrees SET removed=1 WHERE child=?", (key,))
                db.db.execute("UPDATE projects SET enabled=0 WHERE id=?", (key,))
                db.log(None, "WORKTREE_REMOVED", detail=key)
            return {"removed": True, "retained_branch": info["branch"]}
