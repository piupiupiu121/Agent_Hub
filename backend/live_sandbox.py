"""Runs a billable Codex repair against a new, disposable Python fixture."""

import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

from hub.api import DATA, create_app
from hub.store import uid


def main():
    data = DATA / "checks" / uid()
    print(data, flush=True)
    with (
        tempfile.TemporaryDirectory(prefix="agenthub-demo-") as tmp,
        TestClient(create_app(data)) as c,
    ):
        root = Path(tmp)
        buggy = "def add(a, b):\n    return a - b\n"
        (root / "calc.py").write_text(buggy)
        (root / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\nclass TestAdd(unittest.TestCase):\n def test_add(self): self.assertEqual(add(3, 8),11)\n"
        )
        c.headers["Authorization"] = "Bearer " + (data / "token").read_text()

        def post(url, body):
            r = c.post("/api/" + url, json=body)
            r.raise_for_status()
            return r.json()

        post("agents", {"id": "codex", "adapter": "codex"})
        grant = post(
            "projects",
            {
                "name": "Agent Hub demo",
                "root": tmp,
                "files": ["calc.py", "test_calc.py"],
                "writable": ["calc.py"],
                "agents": ["codex"],
                "commands": ["python.check", "python.unittest"],
                "confirm_local_access": True,
            },
        )
        key = grant["workspace_id"]
        task = post(
            "tasks",
            {
                "goal": "Correct the addition implementation and test it.",
                "workspace_id": key,
                "sources": grant["sources"],
                "steps": [
                    {
                        "agent": "codex",
                        "id": "fix",
                        "instruction": "Return the corrected complete calc.py implementing addition. Change only the operator.",
                        "reads": ["calc.py"],
                        "writes": ["calc.py"],
                    },
                    {
                        "agent": "@sandbox",
                        "id": "check",
                        "tool": "python.check",
                        "instruction": "Compile",
                        "reads": ["calc.py"],
                        "needs": ["fix"],
                    },
                    {
                        "agent": "@sandbox",
                        "id": "tests",
                        "tool": "python.unittest",
                        "instruction": "Test addition",
                        "reads": ["calc.py", "test_calc.py"],
                        "needs": ["fix", "check"],
                    },
                ],
            },
        )
        url = "tasks/" + task["id"]
        post(
            url + "/approve",
            {"revision": 1, "allow_external_processing": True, "allow_tools": True},
        )
        for _ in range(260):
            t = c.get("/api/" + url).json()
            if t["status"] not in ["QUEUED", "RUNNING"]:
                break
            time.sleep(1)
        print(t["status"], t.get("error"), flush=True)
        runs = c.get("/api/" + url + "/tools").json()
        for r in runs:
            print(
                r["status"],
                r["details"]["container"],
                r["details"].get("output"),
                flush=True,
            )
        assert t["status"] == "COMPLETED" and len(runs) == 2
        args = {"task": task["id"], "path": "calc.py", "version": 2}
        assert (root / "calc.py").read_text() == buggy
        diff = c.get("/api/projects/" + key + "/diff", params=args).json()
        print(diff["diff"])
        assert diff["content"].split() == buggy.replace(" - ", " + ").split()
        post(
            "projects/" + key + "/apply",
            {**args, "digest": diff["digest"], "confirm_write": True},
        )
        assert (root / "calc.py").read_text().split() == diff["content"].split()
        post("projects/" + key + "/revoke", {})
        print("Verified approved write and revocation")


if __name__ == "__main__":
    main()
