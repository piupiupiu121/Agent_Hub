"""Explicitly imported offline dependency snapshots. No bind mounts or network installs."""

import asyncio
import hashlib
import io
import json
import os
import re
import stat
from pathlib import Path
from typing import Literal
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from fastapi import HTTPException
from pydantic import Field

from . import projects
from .models import Model, SpaceId
from .store import now, uid

# Only a fixed directory below the approved project may be imported.
KINDS = {
    "npm": ("node_modules", ("package.json", "package-lock.json"), {"node", "npm"}),
    "python": ("vendor", ("requirements.txt",), {"python"}),
    "maven": ("maven-repository", ("pom.xml",), {"maven"}),
}
MAX_BYTES = 16 * 1024 * 1024
MAX_FILES = 4096


class ImportCache(Model):
    kind: Literal["npm", "python", "maven"]
    confirm_import: bool = Field(strict=True)


def manifest(kind, files):
    names = KINDS[kind][1]
    if not all(name in files for name in names):
        raise HTTPException(409, "CACHE_MANIFEST_REQUIRED")
    values = [projects.digest(files[n].encode("utf8")) for n in names]
    return projects.digest(json.dumps(values).encode())


def allowed(name):
    return (
        len(name) <= 220
        and all(
            re.fullmatch(r"[a-zA-Z0-9_@+~-][a-zA-Z0-9_.@+~-]*", s)
            for s in name.split("/")
        )
        and not projects.SENSITIVE.search(name)
        and Path(name).name.lower() not in {"settings.xml", "toolchains.xml"}
    )


def collect(project, hub, kind):
    root = projects.local_root(project["root"], hub)
    folder, required, _ = KINDS[kind]
    contents = {}
    for filename in required:
        _, data = projects.checked(root, filename, hub)
        if data is None or project["base"].get(filename) != projects.digest(data):
            raise HTTPException(409, "CACHE_MANIFEST_CHANGED")
        contents[filename] = data.decode("utf8")
    source = root / folder
    projects.guard_path(source)
    if not source.is_dir() or source.is_relative_to(hub.resolve()):
        raise HTTPException(403, "INVALID_CACHE_ROOT")
    stream = io.BytesIO()
    size = 0
    count = 0

    def on_error(exc):
        raise exc

    with ZipFile(stream, "w", compression=ZIP_STORED) as archive:
        for parent, dirs, files in os.walk(source, onerror=on_error, followlinks=False):
            dirs[:] = sorted(
                d for d in dirs if not d.startswith(".") and d != "__pycache__"
            )
            for d in dirs:
                projects.guard_path(Path(parent) / d)
            for file in sorted(files):
                if file.startswith("."):
                    continue
                path = Path(parent) / file
                name = path.relative_to(root).as_posix()
                meta = projects.guard_path(path)
                if (
                    not allowed(name)
                    or not stat.S_ISREG(meta.st_mode)
                    or meta.st_nlink != 1
                ):
                    raise HTTPException(403, "UNSAFE_CACHE_ENTRY")
                count += 1
                size += meta.st_size
                if count > MAX_FILES or size > MAX_BYTES:
                    raise HTTPException(413, "CACHE_TOO_LARGE")
                with path.open("rb") as handle:
                    if not os.path.samestat(meta, os.fstat(handle.fileno())):
                        raise HTTPException(409, "CACHE_INPUT_CHANGED")
                    data = handle.read(meta.st_size + 1)
                    if len(data) != meta.st_size:
                        raise HTTPException(409, "CACHE_INPUT_CHANGED")
                archive.writestr(ZipInfo(name), data)
    if not count:
        raise HTTPException(422, "EMPTY_CACHE")
    return manifest(kind, contents), stream.getvalue()


def lookup(db, space, cache_id, runtime, paths):
    rows = db.rows(
        "SELECT kind,manifest,digest FROM dependency_caches WHERE space=? AND id=?",
        space,
        cache_id,
    )
    if not rows:
        raise HTTPException(409, "CACHE_NOT_FOUND")
    item = rows[0]
    directory, required, compatible = KINDS[item["kind"]]
    if runtime not in compatible or not set(required) <= set(paths):
        raise HTTPException(409, "CACHE_SCOPE")
    if any(p.split("/")[0].casefold() == directory for p in paths):
        raise HTTPException(409, "CACHE_PATH_CONFLICT")
    return item


def unpack(db, space, cache_id, runtime, files):
    item = lookup(db, space, cache_id, runtime, files)
    if item["manifest"] != manifest(item["kind"], files):
        raise HTTPException(409, "CACHE_MANIFEST_CHANGED")
    payload = db.db.execute(
        "SELECT payload FROM dependency_caches WHERE id=?", (cache_id,)
    ).fetchone()[0]
    if projects.digest(payload) != item["digest"]:
        raise HTTPException(409, "CACHE_INTEGRITY")
    directory = KINDS[item["kind"]][0]
    with ZipFile(io.BytesIO(payload)) as z:
        entries = z.infolist()
        if len(entries) > MAX_FILES or sum(f.file_size for f in entries) > MAX_BYTES:
            raise HTTPException(409, "CACHE_INTEGRITY")
        if any(
            not f.filename.startswith(directory + "/") or not allowed(f.filename)
            for f in entries
        ):
            raise HTTPException(409, "CACHE_INTEGRITY")
        return {f.filename: z.read(f) for f in entries}


def routes(api, store):
    @api.get("/projects/{key}/caches")
    async def listing(key: SpaceId):
        db = store()
        if not projects.policy(db, key):
            raise HTTPException(404, "UNKNOWN_PROJECT")
        return db.rows(
            "SELECT id,kind,manifest,digest,created,size FROM dependency_caches WHERE space=? ORDER BY created DESC",
            key,
        )

    @api.post("/projects/{key}/caches")
    async def create(key: SpaceId, body: ImportCache):
        db = store()
        project = projects.policy(db, key)
        if not project or not body.confirm_import:
            raise HTTPException(403, "CACHE_IMPORT_NOT_AUTHORIZED")
        pin, data = await asyncio.to_thread(
            projects.filesystem, collect, project, db.root, body.kind
        )
        if projects.policy(db, key) != project:
            raise HTTPException(409, "PROJECT_CHANGED")
        return save(db, key, body.kind, pin, data)

    @api.post("/projects/{key}/caches/{cache_id}/copy")
    async def copy_cache(key: SpaceId, cache_id: SpaceId, confirm_copy: bool = False):
        db = store()
        project = projects.policy(db, key)
        if not project or not confirm_copy:
            raise HTTPException(403, "CACHE_COPY_NOT_AUTHORIZED")
        row = db.db.execute(
            """SELECT c.* FROM dependency_caches c JOIN worktrees w ON c.space=w.parent
            WHERE w.child=? AND w.removed=0 AND c.id=?""",
            (key, cache_id),
        ).fetchone()
        if not row or not projects.policy(db, row["space"]):
            raise HTTPException(409, "CACHE_NOT_FOUND")
        kind = row["kind"]
        hashes = [project["base"].get(n) for n in KINDS[kind][1]]
        pin = projects.digest(json.dumps(hashes).encode())
        if pin != row["manifest"]:
            raise HTTPException(409, "CACHE_MANIFEST_CHANGED")
        if projects.digest(row["payload"]) != row["digest"]:
            raise HTTPException(409, "CACHE_INTEGRITY")
        return save(db, key, kind, pin, row["payload"])

    def save(db, key, kind, pin, data):
        digest = hashlib.sha256(data).hexdigest()
        rows = db.rows(
            "SELECT id FROM dependency_caches WHERE space=? AND kind=? AND manifest=? AND digest=?",
            key,
            kind,
            pin,
            digest,
        )
        if rows:
            return {"id": rows[0]["id"], "reused": True, "digest": digest}
        cache_id = uid()
        with db.db:
            db.db.execute(
                "INSERT INTO dependency_caches VALUES(?,?,?,?,?,?,?,?)",
                (cache_id, key, kind, pin, digest, now(), len(data), data),
            )
            db.log(None, "CACHE_IMPORTED", detail=cache_id)
        return {"id": cache_id, "reused": False, "digest": digest}

    @api.delete("/projects/{key}/caches/{cache_id}")
    async def remove(key: SpaceId, cache_id: SpaceId, confirm_delete: bool = False):
        db = store()
        if not confirm_delete:
            raise HTTPException(403, "CONFIRM_DELETE_REQUIRED")
        if any(
            any(s.get("cache_id") == cache_id for s in t["plan"]["steps"])
            for t in db.active()
        ):
            raise HTTPException(409, "CACHE_BUSY")
        with db.db:
            if not db.db.execute(
                "DELETE FROM dependency_caches WHERE space=? AND id=?", (key, cache_id)
            ).rowcount:
                raise HTTPException(404, "CACHE_NOT_FOUND")
            db.log(None, "CACHE_DELETED", detail=cache_id)
        return {"deleted": True}
