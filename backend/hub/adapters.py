"""Native Windows CLI transports. Never invoke cmd.exe with untrusted text."""

import asyncio
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

PHASE = Path(__file__).resolve().parents[2] / "phase0"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class RunError(Exception):
    pass


@dataclass(frozen=True)
class Adapter:
    label: str
    executable: Path
    final: str
    route: str

    @property
    def available(self):
        return self.executable.is_file()

    def command(self, prompt):
        raise NotImplementedError

    def parse(self, obj):
        kind = obj.get("type") or obj.get("event")
        if kind == "item.completed":
            item = obj.get("item", {})
            if item.get("type") == "agent_message":
                return "MESSAGE", item.get("text")
        if kind == self.final:
            answer = obj.get("result") or obj.get("text") or obj.get("answer")
            meta = answer if isinstance(answer, dict) else {}
            if (
                obj.get("is_error")
                or obj.get("reason") in ("aborted", "failed", "error")
                or meta.get("status") in ("failed", "error", "cancelled")
            ):
                raise RunError("AGENT_FAILED")
            return "FINAL", meta.get("response") if meta else answer
        if kind == "turn.failed":
            raise RunError("TURN_FAILED")
        if kind in ("init", "thread.started", "session", "system", "turn.started"):
            return "STARTED", None
        if kind in (
            "status",
            "step_update",
            "assistant",
            "text",
            "item.started",
            "tool_call",
            "tool_result",
        ):
            return "PROGRESS", None
        return None, None


class Codex(Adapter):
    def command(self, prompt):
        return (
            [
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--json",
                "--ignore-user-config",
                "-c",
                'model_reasoning_effort="low"',
                "-",
            ],
            prompt,
            {},
        )


class Claude(Adapter):
    def command(self, prompt):
        return (
            [
                "-p",
                "--no-session-persistence",
                "--tools",
                "",
                "--strict-mcp-config",
                "--output-format",
                "stream-json",
                "--verbose",
            ],
            prompt,
            {},
        )


class DeepSeek(Adapter):
    def command(self, prompt):
        # Use exactly the desktop launcher arguments, without its batch interpolation.
        entry = (
            self.executable.parent
            / "resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js"
        )
        return (
            [
                "--expose-internals",
                str(entry),
                "--profile",
                "headless",
                "--patch",
                str(PHASE / "account.yml"),
                "--json",
                "-",
            ],
            prompt,
            {"ELECTRON_RUN_AS_NODE": "1"},
        )


class Antigravity(Adapter):
    def command(self, prompt):
        return (
            [
                "--no-server",
                "--disable-slash-commands",
                "--output-format",
                "stream-json",
                "-p",
                prompt,
            ],
            None,
            {},
        )


def registry():
    root = Path(os.getenv("APPDATA", "")) / "npm/node_modules/@openai/codex"
    codex = next(
        root.rglob("bin/codex.exe"), Path(shutil.which("codex.exe") or "missing")
    )
    return {
        "codex": Codex("Codex", codex, "turn.completed", "OpenAI / Codex login"),
        "claude": Claude(
            "Claude Code",
            Path(shutil.which("claude.exe") or Path.home() / ".local/bin/claude.exe"),
            "result",
            "Claude Code settings (local Magpie / WorkBuddy at setup)",
        ),
        "deepseek": DeepSeek(
            "DeepSeek Harness",
            Path("D:/dsh/DeepSeek Harness.exe"),
            "final",
            "DeepSeek account / deepseek-v4-pro",
        ),
        "agy": Antigravity(
            "Antigravity", PHASE / "bin/agy.exe", "result", "Google Antigravity login"
        ),
    }


async def stop_process(proc):
    if proc.returncode is not None:
        return
    if os.name == "nt":
        await asyncio.to_thread(
            subprocess.run,
            ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
            creationflags=NO_WINDOW,
        )
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


async def invoke(adapter, prompt, cwd, notify):
    if not adapter.available:
        raise RunError("CLI_UNAVAILABLE")
    if len(prompt.encode("utf-16-le")) > 48000 or "\0" in prompt:
        raise RunError("CONTEXT_LIMIT")
    args, stdin, extra = adapter.command(prompt)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_", "HUB_"))}
    env.update(extra)
    proc = await asyncio.create_subprocess_exec(
        str(adapter.executable),
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        creationflags=NO_WINDOW,
        limit=2**20,
    )
    try:
        if stdin:
            proc.stdin.write(stdin.encode("utf8"))
            await proc.stdin.drain()
            proc.stdin.close()
        completed = False
        answer = None
        count = 0
        async for line in proc.stdout:
            try:
                obj = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(obj, dict):
                continue
            kind, value = adapter.parse(obj)
            if not kind:
                continue
            if kind == "FINAL":
                completed = True
            if isinstance(value, str) and value.strip():
                answer = value.strip()
            if count < 100 or kind == "FINAL":
                notify(kind)
            count += 1
        if await proc.wait() != 0:
            raise RunError("CLI_EXIT")
        if not completed or not answer:
            raise RunError("INCOMPLETE_RESPONSE")
        return answer
    finally:
        await stop_process(proc)
