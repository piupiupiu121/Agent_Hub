"""Owner-configured MCP stdio servers. HTTP requests never specify executables."""

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import HTTPException
from pydantic import Field, StringConstraints

from .models import Model

Method = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,96}$")]


class Server(Model):
    command: str
    args: list[str] = Field(default_factory=list, max_length=32)
    allow: list[Method] = Field(min_length=1, max_length=64)

    def digest(self):
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


def config(db, name):
    try:
        settings = json.loads(
            (db.root / "mcp-servers.json").read_text(encoding="utf-8-sig")
        )
        server = Server.model_validate(settings[name])
        path = Path(server.command)
        if (
            not path.is_absolute()
            or not path.is_file()
            or (os.name == "nt" and path.suffix.lower() != ".exe")
        ):
            raise ValueError
        return server
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(409, "MCP_SERVER_NOT_CONFIGURED") from None


async def exchange(server, method=None, arguments=None, timeout=30):
    from jsonschema import ValidationError, validate
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from referencing import Registry

    async def communicate(session):
        await session.initialize()
        tools = {}
        cursor = None
        for _ in range(10):
            page = await session.list_tools(cursor=cursor)
            for tool in page.tools:
                if tool.name in server.allow:
                    tools[tool.name] = tool.inputSchema
            cursor = page.nextCursor
            if not cursor:
                break
        if method is None:
            return tools
        if method not in tools:
            return HTTPException(409, "MCP_TOOL_UNAVAILABLE")
        try:
            validate(arguments, tools[method], registry=Registry())
        except ValidationError:
            return HTTPException(422, "MCP_INVALID_ARGUMENTS")
        result = await session.call_tool(method, arguments)
        if result.isError:
            return HTTPException(409, "MCP_TOOL_FAILED")
        if result.structuredContent is not None:
            return json.dumps(result.structuredContent, ensure_ascii=False)
        if not result.content or any(item.type != "text" for item in result.content):
            return HTTPException(409, "MCP_UNSUPPORTED_RESULT")
        return "\n".join(item.text for item in result.content)

    try:
        async with asyncio.timeout(timeout):
            with (
                tempfile.TemporaryDirectory(prefix="hub-mcp-") as cwd,
                open(os.devnull, "w") as log,  # noqa: ASYNC230 - OS null device
            ):
                params = StdioServerParameters(
                    command=server.command, args=server.args, cwd=cwd
                )
                async with (
                    stdio_client(params, errlog=log) as (reader, writer),
                    ClientSession(reader, writer) as session,
                ):
                    result = await communicate(session)
    except TimeoutError:
        raise
    except Exception:  # noqa: BLE001 - server exceptions may contain credentials
        raise HTTPException(502, "MCP_TRANSPORT_ERROR") from None
    if isinstance(result, HTTPException):
        raise result
    return result
