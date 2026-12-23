"""Manage this checkout's local Agent Hub without sending signals to arbitrary PIDs."""

import argparse
import asyncio
import getpass
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import deque
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from hub import sandbox
from hub.adapters import NO_WINDOW
from hub.api import DATA, VERSION
from hub.integrity import verify
from main import HOST, PORT, exclusive

BASE = Path(__file__).resolve().parent


class ServiceError(Exception):
    pass


def request(conn, method, path, token=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    conn.request(method, path, headers=headers)
    response = conn.getresponse()
    content = response.read(65537)
    if len(content) > 65536:
        raise ServiceError("Unexpected service response")
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ServiceError("Unexpected service response")
    if response.status == 409 and value.get("error") == "TASKS_ACTIVE":
        raise ServiceError("TASKS_ACTIVE: wait for running or queued tasks to finish")
    if response.status not in (200, 202):
        raise ServiceError(f"Service returned HTTP {response.status}")
    return value


def inspect_service(stop=False, *, report_unmanaged=False):
    conn = HTTPConnection(HOST, PORT, timeout=3)
    try:
        try:
            conn.connect()
        except ConnectionRefusedError:
            return {"status": "stopped"}
        # Never send the bearer token to a foreign listener or follow redirects.
        health = request(conn, "GET", "/health")
        instance = health.get("instance")
        marker = DATA / "service.instance"
        if (
            not isinstance(instance, str)
            or len(instance) != 32
            or not marker.is_file()
            or marker.read_text() != instance
        ):
            if report_unmanaged and not stop:
                version = health.get("version")
                return {
                    "status": "unmanaged",
                    "managed": False,
                    "port": PORT,
                    "reported_version": version[:40]
                    if isinstance(version, str)
                    else None,
                    "local_version": VERSION,
                    "message": "Check the listener before starting Agent Hub. Older releases require Ctrl+C in their original console.",
                }
            raise ServiceError(
                f"Port {PORT} occupied by an unmanaged or older service. "
                "Close its original console with Ctrl+C before starting Agent Hub."
            )
        if conn.sock is None:
            raise ServiceError("Service disconnected during identity check")
        token = (DATA / "token").read_text(encoding="ascii").strip()
        if stop:
            return request(
                conn, "POST", "/api/service/stop?instance_id=" + instance, token
            )
        return request(conn, "GET", "/api/service/status", token)
    finally:
        conn.close()


def launch():
    return subprocess.Popen(
        [sys.executable, str(BASE / "main.py")],
        cwd=BASE,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
        start_new_session=sys.platform != "win32",
    )


def start():
    current = inspect_service()
    if current["status"] == "ok":
        return current
    if current["status"] != "stopped":
        raise ServiceError("Shutdown still in progress")
    with exclusive(DATA):
        # A crash may leave a marker behind. Never trust it for a new launch.
        (DATA / "service.instance").unlink(missing_ok=True)
    proc = launch()
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise ServiceError(
                f"Startup failed (exit {proc.returncode}). See data/service.log"
            )
        if (DATA / "service.instance").exists():
            status = inspect_service()
            if status.get("status") == "ok":
                return status
        time.sleep(0.15)
    raise ServiceError("Startup timed out. Check status and logs before retrying")


def stop():
    result = inspect_service(stop=True)
    if result["status"] == "stopped":
        return result
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if not (DATA / "service.instance").exists():
            try:
                with exclusive(DATA):
                    return {"status": "stopped"}
            except OSError:
                pass
        time.sleep(0.15)
    raise ServiceError("Shutdown timed out. No process was forcibly terminated")


async def doctor():
    async def check(*args):
        try:
            return await sandbox.quiet(*args)
        except (sandbox.RunError, OSError):
            return False

    docker, compose, catalog = await asyncio.gather(
        check("info"),
        check("compose", "--file", str(sandbox.COMPOSE), "config", "--quiet"),
        sandbox.catalog(),
    )
    return {
        "version": VERSION,
        "git": shutil.which("git") is not None,
        "docker": docker,
        "compose": compose,
        "tools": len(catalog["commands"]),
        "images": {k: v["available"] for k, v in catalog["runtimes"].items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "start",
            "stop",
            "restart",
            "status",
            "logs",
            "doctor",
            "verify",
            "backup",
            "restore",
        ],
    )
    parser.add_argument("--lines", type=int, default=50)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    try:
        if args.action in ("backup", "restore"):
            from hub.backup import backup, restore

            if not args.archive or (args.action == "restore" and not args.destination):
                parser.error("Specify --archive, and --destination for restore")
            if not sys.stdin.isatty():
                raise ServiceError("Run backup and restore in an interactive terminal")
            password = getpass.getpass("Backup password: ")
            if args.action == "backup":
                if password != getpass.getpass("Confirm password: "):
                    raise ServiceError("Passwords do not match")
                result = backup(DATA, args.archive, password)
            else:
                result = restore(args.archive, args.destination, password)
            print(json.dumps(result, indent=2))
            return 0
        if args.action == "logs":
            log = DATA / "service.log"
            if not log.exists():
                print("No service log yet")
                return 0
            with log.open(encoding="utf8", errors="replace") as stream:
                print(
                    "".join(deque(stream, maxlen=min(1000, max(1, args.lines)))), end=""
                )
            return 0
        if args.action == "verify":
            report = verify(DATA)
            print(json.dumps(report, indent=2))
            return int(not report["ok"])
        if args.action == "doctor":
            report = asyncio.run(doctor())
            print(json.dumps(report, indent=2))
            return int(
                not (
                    report["docker"]
                    and report["compose"]
                    and all(report["images"].values())
                )
            )
        if args.action in ("stop", "restart"):
            result = stop()
        if args.action in ("start", "restart"):
            result = start()
        if args.action == "status":
            result = inspect_service(report_unmanaged=True)
        print(json.dumps(result, indent=2))
        if result["status"] == "unmanaged":
            return 2
        return int(args.action == "status" and result["status"] != "ok")
    except (ServiceError, OSError, HTTPException, ValueError, sqlite3.Error) as exc:
        print(f"Service error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
