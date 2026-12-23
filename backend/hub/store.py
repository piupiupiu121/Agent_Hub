import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException


def now():
    return datetime.now(UTC).isoformat()


def uid():
    return uuid4().hex


SCHEMA_VERSION = 8
ACTIVE_FILTER = "json_extract(body,'$.status') IN ('QUEUED','RUNNING','VERIFYING')"


class Store:
    """Accessed only on the single event loop. No awaits inside transactions."""

    def __init__(self, root):
        self.pending_files = None
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / "hub.sqlite3")
        self.db.row_factory = sqlite3.Row
        if self.db.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
            self.db.close()
            raise RuntimeError("Database created by a newer Agent Hub version")
        self.db.executescript(f"""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS agents(id TEXT PRIMARY KEY,adapter TEXT,enabled INTEGER);
        CREATE TABLE IF NOT EXISTS extensions(id TEXT PRIMARY KEY,spec TEXT NOT NULL,enabled INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS agent_health(adapter TEXT PRIMARY KEY,report TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,body TEXT,updated TEXT);
        CREATE INDEX IF NOT EXISTS tasks_by_updated ON tasks(updated DESC);
        CREATE INDEX IF NOT EXISTS tasks_by_status ON tasks(json_extract(body,'$.status'));
        CREATE TABLE IF NOT EXISTS plans(task TEXT,revision INTEGER,body TEXT,PRIMARY KEY(task,revision));
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,task TEXT,at TEXT,kind TEXT,step TEXT,detail TEXT);
        CREATE INDEX IF NOT EXISTS task_events ON events(task,seq);
        CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,task TEXT,step TEXT,sha256 TEXT,size INTEGER);
        CREATE TABLE IF NOT EXISTS profiles(id TEXT PRIMARY KEY,skills TEXT);
        CREATE TABLE IF NOT EXISTS outcomes(agent TEXT,category TEXT,ok INTEGER);
        CREATE INDEX IF NOT EXISTS outcome_lookup ON outcomes(agent,category);
        CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY,name TEXT,created TEXT);
        CREATE TABLE IF NOT EXISTS versions(
            space TEXT,path TEXT,canonical TEXT,version INTEGER,file_id TEXT UNIQUE,
            agent TEXT,revision INTEGER,created TEXT,PRIMARY KEY(space,canonical,version));
        CREATE TABLE IF NOT EXISTS messages(
            seq INTEGER PRIMARY KEY AUTOINCREMENT,task TEXT,revision INTEGER,
            sender TEXT,agent TEXT,recipient TEXT,source TEXT,body TEXT,created TEXT);
        CREATE INDEX IF NOT EXISTS inbox ON messages(task,recipient,source);
        CREATE TABLE IF NOT EXISTS deliveries(
            message INTEGER,recipient_agent TEXT,output TEXT,created TEXT,
            PRIMARY KEY(message,output));
        CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,body TEXT,enabled INTEGER);
        CREATE TABLE IF NOT EXISTS tool_runs(id TEXT PRIMARY KEY,task TEXT,step TEXT,tool TEXT,
            started TEXT,finished TEXT,status TEXT,details TEXT);
        CREATE TABLE IF NOT EXISTS worktrees(parent TEXT,child TEXT PRIMARY KEY,agent TEXT,
            folder TEXT,branch TEXT,base TEXT,head TEXT,removed INTEGER);
        CREATE TABLE IF NOT EXISTS dependency_caches(
            id TEXT PRIMARY KEY,space TEXT,kind TEXT,manifest TEXT,digest TEXT,created TEXT,size INTEGER,
            payload BLOB,UNIQUE(space,kind,manifest,digest));
        CREATE TABLE IF NOT EXISTS artifacts(
            file_id TEXT PRIMARY KEY,task TEXT,step TEXT,run TEXT,path TEXT,revision INTEGER,created TEXT);
        CREATE INDEX IF NOT EXISTS artifact_task ON artifacts(task,step);
        CREATE TABLE IF NOT EXISTS submissions(
            key_hash TEXT PRIMARY KEY, request_hash TEXT NOT NULL, task TEXT NOT NULL);
        PRAGMA user_version={SCHEMA_VERSION};
        """)

    def rows(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def agent(self, key):
        rows = self.rows("SELECT * FROM agents WHERE id=?", key)
        if not rows:
            raise HTTPException(404, "UNKNOWN_AGENT")
        return rows[0]

    def log(self, task, kind, step=None, detail=None):
        self.db.execute(
            "INSERT INTO events(task,at,kind,step,detail) VALUES(?,?,?,?,?)",
            (task, now(), kind, step, detail),
        )

    def event(self, *args):
        with self.db:
            self.log(*args)

    def get(self, key):
        row = self.db.execute("SELECT body FROM tasks WHERE id=?", (key,)).fetchone()
        if not row:
            raise HTTPException(404, "UNKNOWN_TASK")
        return json.loads(row[0])

    def submit(self, key, operation, body, create):
        """Commit the draft, optional workspace and deduplication record together."""
        with self.publication():
            if key is None:
                return create(), False
            key_hash = hashlib.sha256(key.encode()).hexdigest()
            payload = json.dumps(
                [operation, body], sort_keys=True, separators=(",", ":")
            )
            request_hash = hashlib.sha256(payload.encode()).hexdigest()
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT request_hash, task FROM submissions WHERE key_hash=?",
                (key_hash,),
            ).fetchone()
            if row:
                if row["request_hash"] != request_hash:
                    raise HTTPException(409, "IDEMPOTENCY_KEY_CONFLICT")
                return self.get(row["task"]), True
            task = create()
            self.db.execute(
                "INSERT INTO submissions VALUES(?,?,?)",
                (key_hash, request_hash, task["id"]),
            )
            return task, False

    @contextmanager
    def publication(self, initial=None):
        # Single event loop, no awaits. Unlink only UUID blobs created in this transaction.
        # Inner draft/fork operations join the outer transaction. Errors propagate
        # to the outermost owner, which rolls back metadata and removes new blobs.
        if self.pending_files is not None:
            if initial:
                self.pending_files.append(initial[0])
            yield
            return
        created = [initial[0]] if initial else []
        self.pending_files = created
        try:
            with self.db:
                yield
        except Exception:
            for key in created:
                (self.root / "files" / key).unlink(missing_ok=True)
            raise
        finally:
            self.pending_files = None

    def save(
        self, t, kind, step=None, detail=None, file=None, outcome=None, publish=None
    ):
        with self.publication(file):
            if publish:
                publish()
            if outcome:
                self.db.execute("INSERT INTO outcomes VALUES(?,?,?)", outcome)
            if kind in (
                "PLAN_CREATED",
                "RESUMED",
                "STEP_REASSIGNED",
                "REWORK_SCHEDULED",
                "SUPPLEMENT_PROPOSED",
            ):
                self.db.execute(
                    "INSERT INTO plans VALUES(?,?,?)",
                    (t["id"], t["revision"], json.dumps(t["plan"], ensure_ascii=False)),
                )
            self.db.execute(
                "INSERT INTO tasks VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body,updated=excluded.updated",
                (t["id"], json.dumps(t, ensure_ascii=False), now()),
            )
            if file:
                self.db.execute("INSERT INTO files VALUES(?,?,?,?,?)", file)
            self.log(t["id"], kind, step, detail)
        return t

    def archive(self, task, step, text):
        folder = self.root / "files"
        folder.mkdir(exist_ok=True)
        key = uid()
        tmp = folder / (key + ".tmp")
        data = text if isinstance(text, bytes) else text.encode("utf8")
        digest = hashlib.sha256(data).hexdigest()
        try:
            tmp.write_bytes(data)
            if hashlib.sha256(tmp.read_bytes()).hexdigest() != digest:
                raise OSError("write failed")
            tmp.replace(folder / key)
            if self.pending_files is not None:
                self.pending_files.append(key)
        finally:
            tmp.unlink(missing_ok=True)
        return key, task, step, digest, len(data)

    def read(self, key):
        rows = self.rows("SELECT * FROM files WHERE id=?", key)
        if not rows:
            raise HTTPException(404, "UNKNOWN_FILE")
        try:
            data = (self.root / "files" / rows[0]["id"]).read_bytes()
        except OSError:
            raise HTTPException(409, "FILE_MISSING")
        if hashlib.sha256(data).hexdigest() != rows[0]["sha256"]:
            raise HTTPException(409, "CHECKSUM_FAILED")
        return data

    def active_count(self):
        return self.db.execute(
            f"SELECT count(*) FROM tasks WHERE {ACTIVE_FILTER}"
        ).fetchone()[0]

    def active(self):
        return [
            json.loads(r[0])
            for r in self.db.execute(
                f"SELECT body FROM tasks WHERE {ACTIVE_FILTER} ORDER BY rowid"
            )
        ]
