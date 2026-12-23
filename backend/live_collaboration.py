"""Billable end-to-end check using a synthetic file and a separate SQLite DB."""

import io
import secrets
import time
from zipfile import ZipFile

from fastapi.testclient import TestClient

from hub.api import DATA, create_app
from hub.store import uid


def main():
    root = DATA / "checks" / uid()
    print(root, flush=True)
    with TestClient(create_app(root)) as c:
        c.headers["Authorization"] = "Bearer " + (root / "token").read_text()

        def call(method, path, **kwargs):
            r = c.request(method, "/api/" + path, **kwargs)
            r.raise_for_status()
            return r.json()

        for name in ["agy", "codex"]:
            call("POST", "agents", json={"id": name, "adapter": name})
        space = call("POST", "workspaces", json={"name": "Synthetic handoff"})["id"]
        ws = f"workspaces/{space}"
        marker = secrets.token_hex(4)
        call(
            "PUT",
            ws + "/files",
            json={"path": "brief.txt", "base_version": 0, "content": "REF " + marker},
        )
        plan = {
            "goal": "Relay a reference code and a note using the approved file and message fields. Keep answers short.",
            "workspace_id": space,
            "sources": {"brief.txt": 1},
            "steps": [
                {
                    "id": "write",
                    "agent": "agy",
                    "reads": ["brief.txt"],
                    "writes": ["report.md"],
                    "send_to": ["edit"],
                    "instruction": "Copy the exact brief.txt content into report.md. Send edit exactly the word LIME in messages. Set answer to Drafted only.",
                },
                {
                    "id": "edit",
                    "agent": "codex",
                    "needs": ["write"],
                    "reads": ["report.md"],
                    "writes": ["report.md"],
                    "send_to": ["confirm"],
                    "instruction": "Append a space and the received message body to the report.md content. Send confirm exactly OK. Set answer to Edited only.",
                },
                {
                    "id": "confirm",
                    "agent": "agy",
                    "needs": ["edit"],
                    "reads": ["report.md"],
                    "instruction": "Return only the content of report.md followed by a space and the received message body. No other text.",
                },
            ],
        }
        task = call("POST", "tasks", json=plan)
        url = "tasks/" + task["id"]
        call(
            "POST",
            url + "/approve",
            json={"revision": 1, "allow_external_processing": True},
        )
        last = None
        for _ in range(390):
            t = call("GET", url)
            if t["steps"] != last:
                print(t["status"], t["steps"], flush=True)
                last = t["steps"]
            if t["status"] not in ("RUNNING", "QUEUED"):
                break
            time.sleep(1)
        assert t["status"] == "COMPLETED", t.get("error")
        messages = call("GET", url + "/messages")
        assert [m["body"] for m in messages] == ["LIME", "OK"]
        assert all(m["deliveries"] for m in messages)
        versions = call("GET", ws + "/versions", params={"path": "report.md"})
        assert [v["version"] for v in versions] == [1, 2]
        final = t["steps"]["confirm"]["file_id"]
        answer = c.get(f"/api/files/{final}/download").text.strip()
        with ZipFile(io.BytesIO(c.get("/api/" + ws + "/export").content)) as bundle:
            assert bundle.read("report.md").decode().strip() == f"REF {marker} LIME"
        assert answer == f"REF {marker} LIME OK", answer
        print("Round trip verified:", answer)


if __name__ == "__main__":
    main()
