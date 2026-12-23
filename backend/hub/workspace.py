"""Immutable text revisions. No logical path ever becomes a host filesystem path."""

import difflib
import io
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import HTTPException, Query, Response

from .models import FileName, Upload, Workspace
from .store import now, uid

SELECT = """SELECT v.space,v.path,v.version,v.file_id,v.agent,v.revision,v.created,
 f.task,f.step,f.sha256,f.size FROM versions v JOIN files f ON f.id=v.file_id """


def create(db, name):
    row = {"id": uid(), "name": name, "created": now()}
    with db.publication():
        db.db.execute("INSERT INTO workspaces VALUES(:id,:name,:created)", row)
        db.log(None, "WORKSPACE_CREATED", detail=row["id"])
    return row


def require(db, space):
    if not db.rows("SELECT id FROM workspaces WHERE id=?", space):
        raise HTTPException(404, "UNKNOWN_WORKSPACE")


def head(db, space, path):
    result = db.rows(
        "SELECT path,version FROM versions WHERE space=? AND canonical=? ORDER BY version DESC LIMIT 1",
        space,
        path.casefold(),
    )
    if not result:
        return 0
    if result[0]["path"] != path:
        raise HTTPException(409, "AMBIGUOUS_FILE_NAME")
    return result[0]["version"]


def version(db, space, path, number):
    rows = db.rows(
        SELECT + " WHERE v.space=? AND v.path=? AND v.version=?", space, path, number
    )
    if not rows:
        raise HTTPException(404, "UNKNOWN_WORKSPACE_VERSION")
    return rows[0]


def read(db, space, path, number):
    return db.read(version(db, space, path, number)["file_id"]).decode("utf8")


def listing(db, space):
    require(db, space)
    return db.rows(
        SELECT
        + """ WHERE v.space=? AND v.version=(
       SELECT MAX(x.version) FROM versions x WHERE x.space=v.space AND x.canonical=v.canonical)
       ORDER BY v.path""",
        space,
    )


def check(db, space, path, base):
    if head(db, space, path) != base:
        raise HTTPException(409, "VERSION_CONFLICT")
    if base == 0 and db.rows(
        """SELECT 1 FROM versions WHERE space=? AND
       (instr(canonical,? || '/')=1 OR instr(?,canonical || '/')=1) LIMIT 1""",
        space,
        path.casefold(),
        path.casefold(),
    ):
        raise HTTPException(409, "FOLDER_CONFLICT")


def put(db, space, path, base, content, agent, task=None, step=None, revision=None):
    """Caller holds the transaction. Stale edits must never replace a newer version."""
    check(db, space, path, base)
    file = db.archive(task, step, content)
    db.db.execute("INSERT INTO files VALUES(?,?,?,?,?)", file)
    db.db.execute(
        "INSERT INTO versions VALUES(?,?,?,?,?,?,?,?)",
        (space, path, path.casefold(), base + 1, file[0], agent, revision, now()),
    )
    db.log(task, "FILE_VERSION_CREATED", step, file[0])
    return base + 1


def fork(db, plan, original):
    snapshots = {p: read(db, plan.workspace_id, p, n) for p, n in plan.sources.items()}
    new = uid()
    with db.publication():
        db.db.execute(
            "INSERT INTO workspaces VALUES(?,?,?)", (new, "Retry " + original, now())
        )
        db.log(original, "WORKSPACE_FORKED", detail=new)
        for path, content in snapshots.items():
            put(db, new, path, 0, content, "@snapshot")
    plan.workspace_id = new
    plan.sources = dict.fromkeys(snapshots, 1)


def routes(api, store):
    @api.post("/workspaces", status_code=201)
    async def new_space(body: Workspace):
        return create(store(), body.name)

    @api.get("/workspaces")
    async def spaces():
        return store().rows("SELECT * FROM workspaces ORDER BY created DESC")

    @api.get("/workspaces/{space}/files")
    async def files(space: str):
        return listing(store(), space)

    @api.put("/workspaces/{space}/files")
    async def upload(space: str, body: Upload):
        db = store()
        if db.rows("SELECT id FROM projects WHERE id=?", space):
            raise HTTPException(403, "PROJECT_SNAPSHOT_LOCKED")
        require(db, space)
        with db.publication():
            n = put(db, space, body.path, body.base_version, body.content, "@user")
        return version(db, space, body.path, n)

    @api.get("/workspaces/{space}/versions")
    async def history(space: str, path: FileName):
        require(store(), space)
        return store().rows(
            SELECT + " WHERE v.space=? AND v.path=? ORDER BY v.version", space, path
        )

    @api.post("/workspaces/{space}/restore")
    async def restore(
        space: str,
        path: FileName,
        number: int = Query(ge=1),
        base_version: int = Query(ge=1),
    ):
        db = store()
        if db.rows("SELECT id FROM projects WHERE id=?", space):
            raise HTTPException(403, "PROJECT_SNAPSHOT_LOCKED")
        content = read(db, space, path, number)
        with db.publication():
            n = put(db, space, path, base_version, content, "@user")
            db.log(
                None,
                "FILE_RESTORED",
                detail=version(db, space, path, number)["file_id"],
            )
        return version(db, space, path, n)

    @api.get("/workspaces/{space}/download")
    async def download(
        space: str, path: FileName, number: int | None = Query(None, ge=1)
    ):
        db = store()
        n = number or head(db, space, path)
        data = read(db, space, path, n)
        filename = quote(path.split("/")[-1], safe="")
        return Response(
            data,
            media_type="text/plain",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''" + filename,
                "X-Content-Type-Options": "nosniff",
            },
        )

    @api.get("/workspaces/{space}/diff")
    async def diff(space: str, path: FileName, old: int, new: int):
        a, b = (read(store(), space, path, n).splitlines(True) for n in (old, new))
        if len(a) + len(b) > 4000:
            raise HTTPException(413, "DIFF_TOO_LARGE")
        lines = difflib.unified_diff(a, b, f"{path}@{old}", f"{path}@{new}")
        return {
            "diff": "".join(
                line
                if line.endswith("\n")
                else line + "\n\\ No newline at end of file\n"
                for line in lines
            )
        }

    @api.get("/workspaces/{space}/export")
    async def export(space: str):
        db = store()
        entries = listing(db, space)
        if len(entries) > 500 or sum(r["size"] for r in entries) > 8_000_000:
            raise HTTPException(413, "EXPORT_TOO_LARGE")
        buf = io.BytesIO()
        with ZipFile(buf, "w", ZIP_DEFLATED) as z:
            for row in entries:
                z.writestr(row["path"], db.read(row["file_id"]))
        return Response(
            buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="workspace.zip"'},
        )

    @api.get("/tasks/{task}/messages")
    async def messages(task: str, after: int = 0, recipient: str | None = None):
        db = store()
        t = db.get(task)
        rows = db.rows(
            """SELECT * FROM messages WHERE task=? AND seq>? AND
            (? IS NULL OR recipient=?) ORDER BY seq LIMIT 500""",
            task,
            after,
            recipient,
            recipient,
        )
        for row in rows:
            row["current"] = (
                t["steps"].get(row["sender"], {}).get("file_id") == row["source"]
            )
            row["deliveries"] = db.rows(
                "SELECT * FROM deliveries WHERE message=?", row["seq"]
            )
        return rows
