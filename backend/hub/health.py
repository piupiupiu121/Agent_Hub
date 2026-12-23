"""On-demand end-to-end probes, shared by aliases of the same CLI runtime."""

import asyncio
import json
import secrets
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import HTTPException

from .adapters import RunError

TTL = 300
SAFE_ERRORS = {
    "CLI_EXIT",
    "CLI_UNAVAILABLE",
    "AGENT_FAILED",
    "TURN_FAILED",
    "INCOMPLETE_RESPONSE",
}


class Health:
    def __init__(self, engine):
        self.engine = engine
        self.busy = set()
        self.last = {
            r["adapter"]: json.loads(r["report"])
            for r in engine.store.rows("SELECT * FROM agent_health")
        }

    def blocked(self, adapter):
        last = self.last.get(adapter)
        return bool(
            last
            and not last["ok"]
            and last["expires_at"] > datetime.now(UTC).isoformat()
        )

    def describe(self, row):
        adapter = row["adapter"]
        runtime = self.engine.registry.get(adapter)
        installed = bool(runtime and runtime.available)
        report = self.last.get(adapter)
        fresh = bool(report and report["expires_at"] > datetime.now(UTC).isoformat())
        status = "unknown"
        if not row["enabled"]:
            status = "disabled"
        elif not installed:
            status = "missing"
        elif adapter in self.busy:
            status = "checking"
        elif fresh:
            status = "healthy" if report["ok"] else "unhealthy"
        elif report:
            status = "stale"
        return dict(
            row,
            available=installed,
            route=runtime.route if runtime else None,
            check="executable_only",
            health=status,
            last_probe=report,
            routable=bool(row["enabled"] and installed and not self.blocked(adapter)),
        )

    async def probe(self, key, timeout):
        engine = self.engine
        row = engine.store.agent(key)
        adapter = row["adapter"]
        runtime = engine.registry.get(adapter)
        if engine.closing or not row["enabled"]:
            raise HTTPException(409, "PROBE_DISABLED")
        if (
            adapter in self.busy
            or any(a == adapter for _, a in engine.running.values())
            or len(engine.running) + len(self.busy) >= engine.limit
        ):
            raise HTTPException(409, "AGENT_BUSY")
        self.busy.add(adapter)
        try:
            started = time.monotonic()
            error = None
            engine.store.event(None, "HEALTH_STARTED", None, key)
            try:
                if not runtime or not runtime.available:
                    raise RunError("CLI_UNAVAILABLE")
                challenge = "HUB_" + secrets.token_hex(12)
                prompt = (
                    "Reply with exactly this text, with no other output. Do not use tools, files or commands.\n"
                    + challenge
                )
                with tempfile.TemporaryDirectory(prefix="hub-probe-") as directory:
                    async with asyncio.timeout(timeout):
                        answer = await engine.invoke(
                            runtime, prompt, Path(directory), lambda _: None
                        )
                    if answer.strip() != challenge:
                        error = "UNEXPECTED_RESPONSE"
            except TimeoutError:
                error = "TIMEOUT"
            except RunError as exc:
                error = str(exc) if str(exc) in SAFE_ERRORS else "AGENT_FAILED"
            except OSError:
                error = "CLI_IO_ERROR"
            except Exception:  # noqa: BLE001 - never expose arbitrary CLI diagnostics
                error = "PROBE_FAILED"
            checked = datetime.now(UTC)
            report = {
                "ok": error is None,
                "error": error,
                "checked_at": checked.isoformat(),
                "expires_at": (checked + timedelta(seconds=TTL)).isoformat(),
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
            with engine.store.db:
                engine.store.db.execute(
                    "INSERT OR REPLACE INTO agent_health VALUES(?,?)",
                    (adapter, json.dumps(report)),
                )
                engine.store.log(None, "HEALTH_" + (error or "PASSED"), detail=key)
            self.last[adapter] = report
        finally:
            self.busy.discard(adapter)
            engine.pump()
        return {**self.describe(engine.store.agent(key)), "check": "live"}
