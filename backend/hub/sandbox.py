"""Fixed Docker recipes. No bind mounts, arbitrary command arguments or host shell."""

import asyncio
import io
import json
import os
import re
import shutil
import tarfile
import time
from pathlib import Path

from fastapi import HTTPException

from . import artifacts, cache, extensions, mcp_client
from .adapters import NO_WINDOW, RunError
from .models import Step
from .store import now, uid
from .tool_registry import RUNTIMES, TOOLS

IMAGE = RUNTIMES["python"].image
DOCKER = shutil.which("docker.exe") if os.name == "nt" else shutil.which("docker")
ENDPOINT = (
    "npipe:////./pipe/dockerDesktopLinuxEngine"
    if os.name == "nt"
    else "unix:///var/run/docker.sock"
)
CLI = [DOCKER or "docker", "--host", ENDPOINT]
LIMIT = 16384
# Only this fixed program is passed on the command line. Data arrives on stdin.
BOOTSTRAP = """
import sys,pathlib,runpy,unittest
tool,script=sys.argv[1:3]
sys.path.insert(0,'/work')
if sys.argv[3]=="cached": sys.path.insert(1,'/work/vendor')
if tool=='python.check':
    paths=sys.argv[4:]
    if not paths: raise SystemExit(64)
    for p in paths: compile(pathlib.Path(p).read_text(encoding='utf8'),p,'exec')
    print('Compiled',len(paths),'Python files')
elif tool=='python.run':
    sys.argv=[script]
    runpy.run_path(script,run_name='__main__')
elif tool=='python.unittest':
    suite=unittest.defaultTestLoader.discover('/work',pattern='test*.py')
    result=unittest.TextTestRunner(stream=sys.stdout,verbosity=2).run(suite)
    if not result.testsRun or result.testsRun==len(result.skipped): raise SystemExit(65)
    if not result.wasSuccessful(): raise SystemExit(1)
    print('HUB_TESTS_OK',flush=True)
else: raise SystemExit(64)
"""


async def client(*args, **kwargs):
    if not DOCKER or not Path(DOCKER).is_file():
        raise RunError("SANDBOX_UNAVAILABLE")
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "PATH",
            "USERPROFILE",
            "HOME",
            "LOCALAPPDATA",
            "PROGRAMDATA",
            "APPDATA",
        }
    }
    env.update(
        {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "PATHEXT",
                "PROGRAMFILES",
                "PROGRAMFILES(X86)",
                "SYSTEMDRIVE",
                "COMSPEC",
                "PROGRAMW6432",
            }
        }
    )
    env["COMPOSE_DISABLE_ENV_FILE"] = "1"
    empty = COMPOSE.parent / "data" / "docker-config"
    empty.mkdir(parents=True, exist_ok=True)
    env["DOCKER_CONFIG"] = str(empty)
    return await asyncio.create_subprocess_exec(
        *CLI, *args, creationflags=NO_WINDOW, env=env, **kwargs
    )


async def quiet(*args):
    proc = await client(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await asyncio.wait_for(proc.wait(), 8) == 0
    except TimeoutError:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        return False


async def available(image=IMAGE):
    try:
        return await quiet("image", "inspect", image)
    except (RunError, OSError):
        return False


COMPOSE = Path(__file__).resolve().parents[1] / "compose.yaml"


async def catalog(db=None):
    images = list(dict.fromkeys(r.image for r in RUNTIMES.values()))
    ready = dict(zip(images, await asyncio.gather(*(available(i) for i in images))))
    result = {
        "available": ready[IMAGE],
        "image": IMAGE,
        "commands": list(TOOLS),
        "network": False,
        "max_seconds": 60,
        "runtimes": {
            k: {"service": r.service, "image": r.image, "available": ready[r.image]}
            for k, r in RUNTIMES.items()
        },
        "tools": {
            k: {
                "runtime": t.runtime,
                "description": t.description,
                "extensions": t.extensions,
                "requires_script": t.script,
                "manifest": t.manifest,
                "test_report": t.test_report,
                "available": ready[RUNTIMES[t.runtime].image],
            }
            for k, t in TOOLS.items()
        },
    }

    if db:
        for row in db.rows("SELECT * FROM extensions ORDER BY id"):
            key = row["id"]
            try:
                extensions.resolve(db, key)
                configured = True
            except HTTPException:
                configured = False
            runtime = "npm" if key.startswith("custom.") else "mcp"
            result["tools"][key] = {
                **json.loads(row["spec"]),
                "runtime": runtime,
                "enabled": bool(row["enabled"]),
                "available": configured
                and (runtime == "mcp" or ready[RUNTIMES[runtime].image]),
                "network": None if runtime == "mcp" else False,
            }
            if configured:
                result["commands"].append(key)
    return result


def archive(files):
    # Only validated relative names and regular files. Never accept a client archive.
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            data = content if isinstance(content, bytes) else content.encode("utf8")
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return stream.getvalue()


def arguments(name, timeout, spec, tool=None):
    tool = tool or TOOLS[spec.tool]
    if tool.runtime == "python":
        command = (
            "/usr/local/bin/python",
            "-I",
            "-S",
            "-B",
            "-c",
            BOOTSTRAP,
            spec.tool,
            spec.script or "-",
            "cached" if spec.cache_id else "plain",
            *(path for path in spec.reads if path.endswith(".py")),
        )
    else:
        command = tool.command(spec.reads, spec.script)
        if spec.cache_id and tool.runtime == "maven":
            command = tuple(
                "-Dmaven.repo.local=/work/maven-repository"
                if a.startswith("-Dmaven.repo.local=")
                else a
                for a in command
            )
            command = (*command, "-Dmaven.repo.local.tail=/opt/repository")
    command = artifacts.wrapper(command, spec.artifacts)
    return [
        "compose",
        "--ansi",
        "never",
        "--progress",
        "quiet",
        "--project-name",
        "agent-hub",
        "--file",
        str(COMPOSE),
        "run",
        "--pull",
        "never",
        "--rm",
        "-T",
        "--no-deps",
        "--name",
        name,
        RUNTIMES[tool.runtime].service,
        "/bin/busybox",
        "timeout",
        "-s",
        "KILL",
        str(timeout),
        *command,
    ]


async def exchange(proc, payload, paths, products):
    async def send():
        try:
            proc.stdin.write(payload)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    writer = asyncio.create_task(send())
    try:
        output = bytearray()
        while chunk := await proc.stdout.read(4096):
            output.extend(chunk)
            if paths:
                if len(output) > LIMIT + artifacts.MAX_BYTES * 4 // 3 + 256:
                    raise RunError("ARTIFACT_LIMIT")
                if (
                    len(output) > LIMIT + len(artifacts.MARKER)
                    and artifacts.MARKER not in output[: LIMIT + len(artifacts.MARKER)]
                ):
                    raise RunError("OUTPUT_LIMIT")
            elif len(output) > LIMIT:
                raise RunError("OUTPUT_LIMIT")
        await writer
        code = await proc.wait()
        if paths and code == 73:
            raise RunError("MISSING_OR_UNSAFE_ARTIFACT")
        if paths and not code:
            output = artifacts.decode(output, paths, products)
        if len(output) > LIMIT:
            raise RunError("OUTPUT_LIMIT")
        return code, output.decode("utf8", "replace")
    finally:
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


async def run(step, files, timeout, name, tool=None, *, extras=None, products=None):
    spec = Step.model_validate(step)
    if not spec.tool or set(files) != set(spec.reads):
        raise RunError("TOOL_SCOPE")
    tool = tool or TOOLS[spec.tool]
    if spec.artifacts and products is None:
        raise RunError("ARTIFACT_STORAGE_REQUIRED")
    payload = archive({**files, **(extras or {})})
    timeout = min(60, max(1, timeout))
    proc = None
    try:
        async with asyncio.timeout(timeout + 5):
            proc = await client(
                *arguments(name, timeout, spec, tool),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            return await exchange(proc, payload, spec.artifacts, products)
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await quiet("rm", "-f", name)
            try:
                await asyncio.wait_for(proc.communicate(), 3)
            except TimeoutError:
                pass


def check_report(report, text):
    if report == "unittest" and text.rstrip().endswith("HUB_TESTS_OK"):
        return text.rstrip().removesuffix("HUB_TESTS_OK").rstrip()
    if report == "tap":
        passed = re.search(r"^# pass (\d+)\s*$", text, re.MULTILINE)
        if passed and re.search(r"^# fail 0\s*$", text, re.MULTILINE):
            if int(passed[1]) == 0:
                raise RunError("NO_TESTS")
            return text
    if report == "surefire":
        counts = re.findall(
            r"Tests run: (\d+), Failures: 0, Errors: 0, Skipped: (\d+)", text
        )
        if counts:
            if not any(int(total) > int(skipped) for total, skipped in counts):
                raise RunError("NO_TESTS")
            return text
    raise RunError("INCOMPLETE_TEST_REPORT")


async def execute(db, t, step, shared, versions):
    run_id = uid()
    name = "agent-hub-" + t["id"][:8] + "-" + step["id"] + "-" + run_id[:10]
    tid, key = t["id"], step["id"]
    tool = extensions.resolve(db, step["tool"])
    runtime = RUNTIMES.get(tool.runtime)
    details = {
        "container": name if runtime else None,
        "versions": versions,
        "revision": t["revision"],
        "image": runtime.image if runtime else None,
        "runtime": tool.runtime,
        "service": runtime.service if runtime else tool.argv[0],
        "script": step.get("script"),
    }
    with db.db:
        db.db.execute(
            "INSERT INTO tool_runs VALUES(?,?,?,?,?,NULL,'RUNNING',?)",
            (run_id, tid, key, step["tool"], now(), json.dumps(details)),
        )
        db.log(tid, "TOOL_STARTED", key, run_id)
    start = time.monotonic()
    status = "SANDBOX_UNAVAILABLE"
    try:
        files = {p: v["content"] for p, v in shared["files"].items()}
        if sum(len(data.encode()) for data in files.values()) > 4 * 1024 * 1024:
            raise RunError("PROJECT_TOO_LARGE")
        timeout = t["plan"]["timeout"]
        products = {}
        extras = {
            path: artifacts.read(db, t, parent, path)
            for path, parent in step.get("artifact_inputs", {}).items()
        }
        if step.get("cache_id"):
            try:
                extras.update(
                    cache.unpack(
                        db,
                        t["plan"]["workspace_id"],
                        step["cache_id"],
                        tool.runtime,
                        files,
                    )
                )
            except HTTPException as exc:
                raise RunError(exc.detail) from None
            details["cache_id"] = step["cache_id"]
        if sum(map(len, extras.values())) > 24 * 1024 * 1024:
            raise RunError("BUILD_INPUT_LIMIT")
        if tool.runtime == "mcp":
            try:
                args = json.loads(next(iter(files.values())))
                if not isinstance(args, dict):
                    raise RunError("MCP_INVALID_ARGUMENTS")
                spec, server = extensions.mcp_target(db, step["tool"])
                text = await mcp_client.exchange(
                    server, spec["method"], args, min(timeout, 60)
                )
            except (ValueError, RecursionError):
                raise RunError("MCP_INVALID_ARGUMENTS") from None
            except HTTPException as exc:
                raise RunError(exc.detail) from None
            if len(text.encode()) > LIMIT:
                raise RunError("OUTPUT_LIMIT")
            code = 0
        elif step.get("artifacts") or extras:
            code, text = await run(
                step, files, timeout, name, tool, extras=extras, products=products
            )
        elif step["tool"] in TOOLS:
            code, text = await run(step, files, timeout, name)
        else:
            code, text = await run(step, files, timeout, name, tool)
        details["exit_code"] = code
        if code in (125, 126, 127):
            raise RunError("SANDBOX_UNAVAILABLE")
        details["output"] = text
        if tool.test_report and not code:
            text = check_report(tool.test_report, text)
            details["output"] = text
        if code:
            raise RunError(
                {137: "TOOL_KILLED", 65: "NO_TESTS"}.get(code, "TOOL_FAILED")
            )
        status = "PASSED"
        details["artifacts"] = {p: len(v) for p, v in products.items()}
        return (
            json.dumps(
                {"tool": step["tool"], "exit_code": code, "output": text},
                ensure_ascii=False,
            ),
            run_id,
            products,
        )
    except HTTPException as exc:
        status = exc.detail
        raise RunError(status) from None
    except RunError as exc:
        status = str(exc)
        raise
    except TimeoutError:
        status = "TIMEOUT"
        raise
    except asyncio.CancelledError:
        status = "CANCELLED"
        raise
    except OSError:
        raise RunError("SANDBOX_UNAVAILABLE") from None
    finally:
        details["duration_ms"] = round((time.monotonic() - start) * 1000)
        with db.db:
            db.db.execute(
                "UPDATE tool_runs SET finished=?,status=?,details=? WHERE id=?",
                (now(), status, json.dumps(details), run_id),
            )
            db.log(tid, "TOOL_" + status, key, run_id)
