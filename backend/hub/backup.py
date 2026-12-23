"""Password-protected portable SQLite snapshots. Never replace live user data."""

import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .integrity import verify
from .store import now

MAGIC = b"AGENTHUB1"
LIMIT = 128 * 1024 * 1024


def cipher(password, salt):
    if len(password) < 12:
        raise ValueError("Use at least 12 characters for the backup password")
    kdf = Scrypt(salt=salt, length=32, n=2**16, r=8, p=1)
    return Fernet(base64.urlsafe_b64encode(kdf.derive(password.encode())))


def backup(root, output, password):
    if output.exists():
        raise FileExistsError("Backup destination exists")
    salt = os.urandom(16)
    crypto = cipher(password, salt)
    source = (root / "hub.sqlite3").resolve().as_uri() + "?mode=ro"
    stream = io.BytesIO()
    with (
        tempfile.TemporaryDirectory() as tmp,
        closing(sqlite3.connect(source, uri=True)) as live,
    ):
        snapshot = Path(tmp) / "hub.sqlite3"
        with (
            closing(sqlite3.connect(snapshot)) as db,
            ZipFile(stream, "w", ZIP_DEFLATED) as z,
        ):
            live.backup(db)
            db.execute("PRAGMA journal_mode=DELETE")
            total = snapshot.stat().st_size
            if total > LIMIT:
                raise ValueError("Backup size limit exceeded")
            z.write(snapshot, "hub.sqlite3")
            for key, size, expected in db.execute("SELECT id,size,sha256 FROM files"):
                if not re.fullmatch("[a-f0-9]{32}", key):
                    raise ValueError("Invalid file ID")
                folder = root / "files"
                blob = folder / key
                if (
                    folder.is_symlink()
                    or folder.is_junction()
                    or blob.is_symlink()
                    or not blob.is_file()
                ):
                    raise ValueError("Missing or linked file")
                total += blob.stat().st_size
                if total > LIMIT:
                    raise ValueError("Backup size limit exceeded")
                data = blob.read_bytes()
                if len(data) != size or hashlib.sha256(data).hexdigest() != expected:
                    raise ValueError("File checksum mismatch")
                z.writestr("files/" + key, data)
    payload = MAGIC + salt + crypto.encrypt(stream.getvalue())
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / "snapshot"
        staged.write_bytes(payload)
        os.link(staged, output)
    return {"backup": str(output), "bytes": len(payload)}


def restore(source, destination, password):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Restore requires a new directory")
    if source.stat().st_size > 2 * LIMIT:
        raise ValueError("Backup size limit exceeded")
    data = source.read_bytes()
    if not data.startswith(MAGIC):
        raise ValueError("Unknown backup format")
    offset = len(MAGIC)
    try:
        archive = cipher(password, data[offset : offset + 16]).decrypt(
            data[offset + 16 :]
        )
    except InvalidToken:
        raise ValueError("Wrong password or corrupted archive") from None
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp) / "data"
        (stage / "files").mkdir(parents=True)
        total = 0
        with ZipFile(io.BytesIO(archive)) as z:
            for item in z.infolist():
                total += item.file_size
                if total > LIMIT or not re.fullmatch(
                    r"hub\.sqlite3|files/[0-9a-f]{32}", item.filename
                ):
                    raise ValueError("Invalid archive entry")
                with (stage / item.filename).open("xb") as handle:
                    handle.write(z.read(item))
        result = verify(stage)
        if not result["ok"]:
            raise ValueError("Restored data failed verification")
        # Restoring a historical queue must never replay external calls automatically.
        with closing(sqlite3.connect(stage / "hub.sqlite3")) as db, db:
            for key, body in db.execute("SELECT id,body FROM tasks").fetchall():
                task = json.loads(body)
                if task["status"] not in ("RUNNING", "QUEUED", "VERIFYING"):
                    continue
                task.update(status="INTERRUPTED", error="BACKUP_RESTORED")
                for state in task["steps"].values():
                    if state["status"] == "RUNNING":
                        state["status"] = "INTERRUPTED"
                db.execute(
                    "UPDATE tasks SET body=?,updated=? WHERE id=?",
                    (json.dumps(task), now(), key),
                )
                db.execute(
                    "INSERT INTO events(task,at,kind) VALUES(?,?,?)",
                    (key, now(), "BACKUP_RESTORED"),
                )
            db.execute(
                "UPDATE tool_runs SET status='INTERRUPTED',finished=? WHERE status='RUNNING'",
                (now(),),
            )
        stage.rename(destination)
    return {"restored": str(destination), **result}
