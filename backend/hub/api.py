import asyncio
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import artifacts, cache, checkpoints, extensions, gitops, projects
from .adapters import invoke, registry
from .engine import TERMINAL, Engine
from .models import Acceptance, Approval, Plan, Probe, Profile, Registration, Resume
from .models import Request as Goal
from .store import Store, now, uid
from .tool_registry import TOOLS
from .workspace import fork, routes

DATA = Path(__file__).resolve().parents[1] / "data"
VERSION = "0.8.0"
SUBMISSION_KEY = Header(
    default=None, alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9_.:-]{1,128}$"
)


def create_app(root=DATA, runtimes=None, runner=invoke, *, shutdown=None):
    instance = uid()
    started = now()
    clock = time.monotonic()
    adapters = runtimes or registry()

    @asynccontextmanager
    async def lifespan(app):
        nonlocal db, engine, token
        db = Store(root)
        auth = root / "token"
        if not auth.exists():
            auth.write_text(secrets.token_hex(32), encoding="ascii")
        token = auth.read_text(encoding="ascii").strip()
        if len(token) < 32:
            raise RuntimeError("Invalid local token")
        engine = Engine(db, adapters, runner)
        engine.recover()
        try:
            yield
        finally:
            await engine.close()
            db.db.close()

    db = engine = token = None

    bearer = Depends(HTTPBearer(auto_error=False))

    async def authorize(auth=bearer):
        if not auth or not secrets.compare_digest(
            auth.credentials.encode(), token.encode()
        ):
            raise HTTPException(401, "UNAUTHORIZED")

    app = FastAPI(title="Agent Hub Local", version=VERSION, lifespan=lifespan)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"]
    )

    app.state.instance = instance

    @app.middleware("http")
    async def trace(request: Request, call_next):
        request.state.trace = uid()
        res = await call_next(request)
        res.headers["X-Request-ID"] = request.state.trace
        res.headers["Cache-Control"] = "no-store"
        return res

    @app.exception_handler(StarletteHTTPException)
    async def error(request, exc):
        return JSONResponse(
            {"error": exc.detail, "trace_id": request.state.trace},
            status_code=exc.status_code,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse(
            {
                "error": "INVALID_INPUT",
                "fields": [e["loc"] for e in exc.errors()],
                "trace_id": request.state.trace,
            },
            422,
        )

    @app.get("/health")
    async def health():
        return {
            "status": "stopping" if engine.closing else "ok",
            "version": VERSION,
            "instance": instance,
        }

    api = APIRouter(prefix="/api", dependencies=[Depends(authorize)])

    @api.get("/service/status")
    async def service_status():
        return {
            **await health(),
            "pid": os.getpid(),
            "started": started,
            "uptime_seconds": int(time.monotonic() - clock),
            "active_tasks": db.active_count(),
            "running_steps": len(engine.running),
            "tools": len(TOOLS)
            + db.db.execute(
                "SELECT count(*) FROM extensions WHERE enabled=1"
            ).fetchone()[0],
            "active_probes": len(engine.health.busy),
            "managed": shutdown is not None,
        }

    @api.post("/service/stop", status_code=202)
    async def service_stop(instance_id: str):
        if shutdown is None or instance_id != instance or engine.closing:
            raise HTTPException(409, "INSTANCE_MISMATCH")
        # No await between the idle check and closing the approval gate.
        if db.active_count() or engine.running or engine.health.busy:
            raise HTTPException(409, "TASKS_ACTIVE")
        db.event(None, "SERVICE_STOP_REQUESTED")
        engine.closing = True
        shutdown()
        return {"status": "stopping"}

    @api.get("/agents")
    async def agents():
        return [engine.health.describe(a) for a in db.rows("SELECT * FROM agents")]

    @api.post("/agents/discover")
    async def discover():
        return [
            {
                "adapter": k,
                "name": v.label,
                "installed": v.available,
                "route": v.route,
                "capabilities": [
                    "text",
                    "events",
                    "local_process_stop",
                    "live_health_check",
                ],
            }
            for k, v in adapters.items()
        ]

    @api.post("/agents", status_code=201)
    async def register(body: Registration):
        if body.adapter not in adapters or not adapters[body.adapter].available:
            raise HTTPException(422, "INVALID_ADAPTER")
        if db.rows("SELECT id FROM agents WHERE id=?", body.id):
            raise HTTPException(409, "DUPLICATE_AGENT")
        with db.db:
            db.db.execute("INSERT INTO agents VALUES(?,?,1)", (body.id, body.adapter))
            db.log(None, "REGISTERED", detail=body.id)
        return db.agent(body.id)

    @api.get("/agents/{key}")
    async def agent(key: str):
        return engine.health.describe(db.agent(key))

    @api.post("/agents/{key}/health-check")
    async def health_check(key: str, body: Probe | None = None):
        if body is None:
            return await agent(key)
        if not body.allow_external_processing:
            raise HTTPException(403, "PROBE_APPROVAL_REQUIRED")
        return await engine.health.probe(key, body.timeout)

    @api.put("/agents/{key}/profile")
    async def profile(key: str, body: Profile):
        db.agent(key)
        with db.db:
            db.db.execute(
                "INSERT OR REPLACE INTO profiles VALUES(?,?)",
                (key, json.dumps(body.skills)),
            )
            db.log(None, "PROFILE_CHANGED", detail=key)
        return body

    @api.post("/routing/preview")
    async def preview(body: Goal):
        return engine.rank(body.goal, body.agents or None)

    @api.post("/agents/{key}/enable")
    @api.post("/agents/{key}/disable")
    @api.delete("/agents/{key}")
    async def change(key: str, request: Request):
        if db.agent(key)["adapter"] in engine.health.busy:
            raise HTTPException(409, "AGENT_BUSY")
        action = (
            "delete" if request.method == "DELETE" else request.url.path.split("/")[-1]
        )
        with db.db:
            if action == "delete":
                if db.rows(
                    """SELECT 1 FROM tasks,json_each(json_extract(body,'$.routes')) AS s
                WHERE json_extract(body,'$.status') IN ('RUNNING','QUEUED','WAITING_APPROVAL','VERIFYING')
                AND s.key=?""",
                    key,
                ):
                    raise HTTPException(409, "AGENT_IN_USE")
                if db.rows(
                    "SELECT 1 FROM projects,json_each(projects.body,'$.agents') AS a WHERE enabled=1 AND a.value=?",
                    key,
                ):
                    raise HTTPException(409, "AGENT_IN_PROJECT")
                db.db.execute("DELETE FROM agents WHERE id=?", (key,))
                db.db.execute("DELETE FROM profiles WHERE id=?", (key,))
                db.db.execute("DELETE FROM outcomes WHERE agent=?", (key,))
            else:
                db.db.execute(
                    "UPDATE agents SET enabled=? WHERE id=?",
                    (int(action == "enable"), key),
                )
            db.log(None, action.upper(), detail=key)
        return {"id": key, "action": action}

    def submit(response, key, operation, body, create):
        task, replay = db.submit(key, operation, body, create)
        if replay:
            response.status_code = 200
            response.headers["Idempotency-Replayed"] = "true"
        return task

    @api.post("/tasks/plan", status_code=201)
    async def plan(body: Goal, response: Response, key: str | None = SUBMISSION_KEY):
        return submit(
            response, key, "plan", body.model_dump(), lambda: engine.plan(body)
        )

    @api.post("/tasks", status_code=201)
    async def create(body: Plan, response: Response, key: str | None = SUBMISSION_KEY):
        return submit(
            response, key, "create", body.model_dump(), lambda: engine.draft(body)
        )

    @api.get("/tasks")
    async def listing(limit: int = 50):
        return [
            json.loads(r["body"])
            for r in db.rows(
                "SELECT body FROM tasks ORDER BY updated DESC LIMIT ?",
                min(100, max(1, limit)),
            )
        ]

    @api.get("/tasks/{key}")
    async def detail(key: str):
        return db.get(key)

    @api.get("/tasks/{key}/plans")
    async def history(key: str):
        db.get(key)
        return [
            {"revision": row["revision"], "plan": json.loads(row["body"])}
            for row in db.rows(
                "SELECT revision,body FROM plans WHERE task=? ORDER BY revision", key
            )
        ]

    @api.put("/tasks/{key}/plan")
    async def edit(key: str, body: Plan, revision: int):
        t = db.get(key)
        if (
            t["status"] != "WAITING_APPROVAL"
            or t["revision"] != revision
            or t.get("supplement_pending")
        ):
            raise HTTPException(409, "STALE_OR_RUNNING")
        t["revision"] += 1
        if "supervision" not in body.model_fields_set and t["plan"].get("supervision"):
            body = Plan.model_validate(
                {**body.model_dump(), "supervision": t["plan"]["supervision"]}
            )
        return engine.draft(body, t)

    @api.post("/tasks/{key}/approve")
    async def approve(key: str, body: Approval):
        return engine.approve(db.get(key), body)

    @api.post("/tasks/{key}/cancel")
    async def cancel(key: str):
        t = db.get(key)
        if t["status"] in TERMINAL:
            raise HTTPException(409, "TERMINAL_TASK")
        return engine.abort(t, "CANCELLED", "USER_CANCELLED")

    @api.post("/tasks/{key}/acceptance")
    async def acceptance(key: str, body: Acceptance):
        t = db.get(key)
        if t["status"] != "COMPLETED" or t.get("acceptance"):
            raise HTTPException(409, "NOT_AWAITING_ACCEPTANCE")
        t["acceptance"] = body.model_dump()
        return db.save(t, "USER_ACCEPTED" if body.accepted else "USER_REJECTED")

    @api.get("/tasks/{key}/resume-preview")
    async def resume_preview(key: str):
        return checkpoints.preview(engine, db.get(key))

    @api.post("/tasks/{key}/resume")
    async def resume(key: str, body: Resume):
        return engine.resume(db.get(key), body)

    def retry_summary(t):
        attempts = db.rows(
            "SELECT step,detail AS agent FROM events WHERE task=? AND kind='STEP_STARTED' ORDER BY seq",
            t["id"],
        )
        return {
            "original_status": t["status"],
            "original_error": t.get("error"),
            "completed_steps": [
                k for k, s in t["steps"].items() if s["status"] == "COMPLETED"
            ],
            "external_attempts": [a for a in attempts if a["agent"] != "@sandbox"],
            "sandbox_attempts": sum(a["agent"] == "@sandbox" for a in attempts),
            "restart_from_beginning": True,
            "requires_approval": True,
        }

    @api.get("/tasks/{key}/retry-preview")
    async def preview_retry(key: str):
        t = db.get(key)
        if t["status"] not in ("FAILED", "CANCELLED", "INTERRUPTED"):
            raise HTTPException(409, "NOT_RETRYABLE")
        return retry_summary(t)

    @api.post("/tasks/{key}/retry", status_code=201)
    async def retry(
        key: str, response: Response, request_key: str | None = SUBMISSION_KEY
    ):
        return submit(response, request_key, "retry", key, lambda: retry_draft(key))

    def retry_draft(key):
        t = db.get(key)
        if t["status"] not in ("FAILED", "CANCELLED", "INTERRUPTED"):
            raise HTTPException(409, "NOT_RETRYABLE")
        retry_plan = Plan.model_validate(t["plan"])
        # A partial execution may already have published a version. Never overwrite it.
        # Give the retry its own snapshot of just the originally authorized inputs.
        if any(s.writes for s in retry_plan.steps) and not projects.policy(
            db, retry_plan.workspace_id
        ):
            engine.validate(retry_plan)
            fork(db, retry_plan, key)
        new = engine.draft(
            retry_plan,
            planning=t["planning"],
            policy=t.get("requested_policy"),
        )
        new["retry_of"] = key
        new["retry_summary"] = retry_summary(t)
        return db.save(new, "RETRY_REQUESTED", detail=key)

    @api.get("/tasks/{key}/events")
    async def events(key: str, after: int = 0):
        db.get(key)
        return db.rows(
            "SELECT * FROM events WHERE task=? AND seq>? ORDER BY seq LIMIT 500",
            key,
            after,
        )

    @api.get("/tasks/{key}/stream")
    async def stream(key: str, request: Request, after: int = 0):
        db.get(key)

        async def generate(cursor):
            while not await request.is_disconnected():
                batch = await events(key, cursor)
                for row in batch:
                    cursor = row["seq"]
                    yield f"id: {cursor}\ndata: {json.dumps(row)}\n\n"
                if len(batch) == 500:
                    continue
                if db.get(key)["status"] in TERMINAL | {"WAITING_APPROVAL"}:
                    return
                await asyncio.sleep(0.25)

        last = request.headers.get("last-event-id", "")
        if last.isdecimal() and len(last) < 19:
            after = max(after, int(last))
        return StreamingResponse(generate(after), media_type="text/event-stream")

    @api.get("/files")
    async def files(task: str):
        return db.rows("SELECT * FROM files WHERE task=?", task)

    @api.get("/files/{key}/download")
    async def download(key: str):
        if rows := db.rows("SELECT path FROM artifacts WHERE file_id=?", key):
            return artifacts.download(db, key, rows[0]["path"])
        return Response(
            db.read(key),
            media_type="text/plain",
            headers={
                "Content-Disposition": f'attachment; filename="{key}.txt"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @api.get("/audit")
    async def audit():
        return db.rows("SELECT * FROM events ORDER BY seq DESC LIMIT 200")

    routes(api, lambda: db)
    projects.routes(api, lambda: db, lambda: engine)
    extensions.routes(api, lambda: db)
    gitops.routes(api, lambda: db)
    cache.routes(api, lambda: db)
    artifacts.routes(api, lambda: db)
    app.include_router(api)
    return app
