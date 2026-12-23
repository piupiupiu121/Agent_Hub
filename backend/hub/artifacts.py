"""Explicit Docker outputs, stored as opaque versioned blobs. Never extract a container archive."""

import base64
import io
from urllib.parse import quote
from zipfile import ZipFile

from fastapi import HTTPException, Response

from .adapters import RunError
from .store import now

MAX_BYTES = 8 * 1024 * 1024
MARKER = b"\nHUB_ARTIFACTS_V1\n"


def wrapper(command, paths):
    # Only indexes are generated. All user-selected paths remain positional arguments.
    if not paths:
        return ("sh", "-ec", 'exec 2>&1; tar -xf - && exec "$@"', "runner", *command)
    save = "".join(f'p{i}="$1"; shift; ' for i in range(len(paths)))
    names = " ".join(f'"$p{i}"' for i in range(len(paths)))
    script = (
        save
        + 'exec 2>&1; tar -xf -; "$@"; set -- '
        + names
        + r"""
for f do
  [ -f "$f" ] && [ ! -L "$f" ] && [ "$(realpath "./$f")" = "/work/$f" ] && [ "$(stat -c %h "./$f")" = 1 ] || exit 73
done
printf '\nHUB_ARTIFACTS_V1\n'
for f do
  /bin/busybox base64 -w 0 < "$f"
  printf '\n'
done
"""
    )
    return ("sh", "-ec", script, "runner", *paths, *command)


def decode(output, paths, products):
    log, separator, encoded = output.rpartition(MARKER)
    lines = encoded.splitlines()
    if not separator or len(lines) != len(paths):
        raise RunError("INVALID_ARTIFACT_REPORT")
    total = 0
    for path, line in zip(paths, lines, strict=True):
        try:
            data = base64.b64decode(line, validate=True)
        except ValueError:
            raise RunError("INVALID_ARTIFACT_REPORT") from None
        total += len(data)
        if total > MAX_BYTES:
            raise RunError("ARTIFACT_LIMIT")
        products[path] = data
    return log


def publish(db, t, key, run_id, products):
    if not products:
        return
    ids = {}
    for path, data in products.items():
        row = db.archive(t["id"], key, data)
        db.db.execute("INSERT INTO files VALUES(?,?,?,?,?)", row)
        db.db.execute(
            "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?)",
            (row[0], t["id"], key, run_id, path, t["revision"], now()),
        )
        ids[path] = row[0]
        db.log(t["id"], "ARTIFACT_CREATED", key, row[0])
    t["steps"][key]["artifacts"] = ids


def read(db, task, step, path):
    key = task["steps"][step].get("artifacts", {}).get(path)
    if not key or not db.rows(
        "SELECT 1 FROM artifacts WHERE file_id=? AND task=? AND step=? AND path=?",
        key,
        task["id"],
        step,
        path,
    ):
        raise HTTPException(409, "MISSING_ARTIFACT")
    return db.read(key)


def download(db, key, path):
    return Response(
        db.read(key),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''"
            + quote(path.split("/")[-1], safe=""),
            "X-Content-Type-Options": "nosniff",
        },
    )


def routes(api, store):
    def listing(task):
        db = store()
        t = db.get(task)
        rows = db.rows(
            """SELECT a.*,f.size,f.sha256 FROM artifacts a JOIN files f ON f.id=a.file_id
                WHERE a.task=? ORDER BY a.created""",
            task,
        )
        for row in rows:
            row["current"] = (
                t["steps"].get(row["step"], {}).get("artifacts", {}).get(row["path"])
                == row["file_id"]
            )
        return rows

    @api.get("/tasks/{task}/artifacts")
    async def history(task: str):
        return listing(task)

    @api.get("/tasks/{task}/artifacts/{file_id}/download")
    async def single(task: str, file_id: str):
        for row in listing(task):
            if row["file_id"] == file_id:
                return download(store(), file_id, row["path"])
        raise HTTPException(404, "UNKNOWN_ARTIFACT")

    @api.get("/tasks/{task}/artifacts/export")
    async def export(task: str):
        rows = [row for row in listing(task) if row["current"]]
        if not rows:
            raise HTTPException(404, "NO_ARTIFACTS")
        output = io.BytesIO()
        with ZipFile(output, "w") as z:
            for row in rows:
                z.writestr(
                    row["step"] + "/" + row["path"], store().read(row["file_id"])
                )
        return Response(
            output.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="artifacts.zip"'},
        )
