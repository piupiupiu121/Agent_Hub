"""Persistent, immutable tool names. Disabling takes effect before dispatch."""

import json
from typing import Annotated

from fastapi import HTTPException
from pydantic import StringConstraints, model_validator

from . import mcp_client
from .models import Model, Name
from .tool_registry import TOOLS, Tool


class Registration(Model):
    id: Annotated[
        str, StringConstraints(pattern=r"^(custom|mcp)\.[a-z][a-z0-9_-]{0,39}$")
    ]
    npm_script: (
        Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9:_-]{0,63}$")]
        | None
    ) = None
    server: Name | None = None
    method: mcp_client.Method | None = None

    @model_validator(mode="after")
    def check(self):
        if self.id.startswith("mcp."):
            if not self.server or not self.method or self.npm_script:
                raise ValueError("Expected server and method")
        elif not self.npm_script or self.server or self.method:
            raise ValueError("Expected npm_script")
        return self


def register(db, body):
    if db.rows("SELECT 1 FROM extensions WHERE id=?", body.id):
        raise HTTPException(409, "TOOL_EXISTS")
    spec = body.model_dump(exclude_none=True)
    if body.server:
        server = mcp_client.config(db, body.server)
        if body.method not in server.allow:
            raise HTTPException(403, "MCP_METHOD_DENIED")
        spec["fingerprint"] = server.digest()
    with db.db:
        db.db.execute(
            "INSERT INTO extensions VALUES(?,?,1)", (body.id, json.dumps(spec))
        )
        db.log(None, "TOOL_REGISTERED", detail=body.id)
    return spec


def registered(db, key):
    rows = db.rows("SELECT * FROM extensions WHERE id=?", key)
    if not rows or not rows[0]["enabled"]:
        raise HTTPException(403, "TOOL_UNAVAILABLE")
    return json.loads(rows[0]["spec"])


def mcp_target(db, key):
    spec = registered(db, key)
    server = mcp_client.config(db, spec["server"])
    if server.digest() != spec["fingerprint"] or spec["method"] not in server.allow:
        raise HTTPException(409, "MCP_CONFIGURATION_CHANGED")
    return spec, server


def resolve(db, key):
    if key in TOOLS:
        return TOOLS[key]
    if key.startswith("custom."):
        spec = registered(db, key)
        script = spec["npm_script"]
        return Tool(
            "npm",
            "Offline npm script " + script,
            ("npm", "--offline", "run", script),
            manifest="package.json",
        )
    spec, _ = mcp_target(db, key)
    return Tool(
        "mcp",
        "MCP " + spec["server"] + " / " + spec["method"],
        (spec["server"], spec["method"]),
    )


def descriptions(db, commands):
    items = {}
    for key in commands:
        try:
            tool = resolve(db, key)
        except HTTPException:
            continue
        items[key] = tool.description + (
            " requires " + tool.manifest if tool.manifest else ""
        )
    return items


def routes(api, store):
    @api.post("/tools", status_code=201)
    async def add(body: Registration):
        return register(store(), body)

    @api.put("/tools/{key}/enabled")
    async def change(key: str, enabled: bool):
        db = store()
        with db.db:
            if not db.db.execute(
                "UPDATE extensions SET enabled=? WHERE id=?", (int(enabled), key)
            ).rowcount:
                raise HTTPException(404, "UNKNOWN_CUSTOM_TOOL")
            db.log(None, "TOOL_ENABLED" if enabled else "TOOL_DISABLED", detail=key)
        return {"id": key, "enabled": enabled}

    @api.post("/mcp/{server}/discover")
    async def discover(server: Name, confirm_start: bool = False):
        if not confirm_start:
            raise HTTPException(403, "MCP_APPROVAL_REQUIRED")
        db = store()
        settings = mcp_client.config(db, server)
        db.event(None, "MCP_DISCOVERY", None, server)
        try:
            return await mcp_client.exchange(settings)
        except TimeoutError:
            raise HTTPException(504, "MCP_TIMEOUT") from None
