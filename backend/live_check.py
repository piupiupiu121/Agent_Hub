"""Explicit, billable CLI integration test. Uses isolated DB, synthetic data only."""

import sys
import time

from fastapi.testclient import TestClient

from hub.api import DATA, create_app
from hub.store import uid


def check(names):
    root = DATA / "checks" / uid()
    print(root, flush=True)
    with TestClient(create_app(root)) as client:
        client.headers["Authorization"] = "Bearer " + (root / "token").read_text()

        def post(path, body):
            r = client.post("/api/" + path, json=body)
            r.raise_for_status()
            return r.json()

        jobs = {}
        for name in names:
            post("agents", {"id": name, "adapter": name})
            t = post(
                "tasks/plan",
                {
                    "goal": "Compute 345 plus 212. Return only the decimal number.",
                    "agents": [name],
                },
            )
            jobs[name] = "tasks/" + t["id"]
            post(
                jobs[name] + "/approve",
                {"revision": 1, "allow_external_processing": True},
            )
        failed = []
        for _ in range(150):
            for name, path in list(jobs.items()):
                t = client.get("/api/" + path).json()
                if t["status"] in ("QUEUED", "RUNNING"):
                    continue
                ok = False
                if t["status"] == "COMPLETED":
                    key = t["steps"]["step1"]["file_id"]
                    ok = (
                        client.get("/api/files/" + key + "/download").text.strip()
                        == "557"
                    )
                print(
                    name,
                    t["status"],
                    t.get("error"),
                    "verified" if ok else "unverified",
                    flush=True,
                )
                if not ok:
                    failed.append(name)
                del jobs[name]
            if not jobs:
                break
            time.sleep(1)
        return int(bool(failed or jobs))


if __name__ == "__main__":
    sys.exit(check(sys.argv[1:] or ["deepseek", "agy", "claude", "codex"]))
