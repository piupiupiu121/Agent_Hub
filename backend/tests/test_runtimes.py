import asyncio
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from hub import sandbox
from hub.models import Step
from hub.store import uid
from hub.tool_registry import TOOLS

BASE = {"id": "verify", "agent": "@sandbox", "instruction": "verify"}
JS = {"dir/a b.mjs": "console.log('hello')"}
JAVA = {
    "Main.java": 'class Main { public static void main(String[] args){System.out.println("hello");} }'
}
NPM = {
    "package.json": '{"scripts":{"test":"node app.js","build":"node app.js"}}',
    "app.js": "console.log('hello')",
}
MVN = {
    "pom.xml": (Path(__file__).parents[1] / "maven-sandbox/pom.xml").read_text(),
    "src/main/java/Example.java": "public class Example {}",
    "src/test/java/ExampleTest.java": "class ExampleTest { @org.junit.jupiter.api.Test void ok(){new Example();} }",
}


@pytest.mark.skipif(os.getenv("HUB_TEST_DOCKER") != "1", reason="requires local Docker")
@pytest.mark.parametrize(
    "tool,files,expected",
    [
        ("node.check", JS, ""),
        ("node.run", JS, "hello"),
        (
            "node.test",
            {"app.test.js": "require('node:test')('works',()=>{})"},
            "# pass 1",
        ),
        ("npm.build", NPM, "hello"),
        ("npm.test", NPM, "hello"),
        ("java.compile", JAVA, ""),
        ("java.run", JAVA, "hello"),
        ("maven.validate", MVN, "BUILD SUCCESS"),
        ("maven.compile", MVN, "BUILD SUCCESS"),
        ("maven.test", MVN, "Tests run: 1"),
        ("maven.package", MVN, "BUILD SUCCESS"),
    ],
)
def test_docker_recipe(tool, files, expected):
    step = dict(
        BASE,
        tool=tool,
        reads=list(files),
        script=next(iter(files)) if TOOLS[tool].script else None,
    )
    code, out = asyncio.run(
        sandbox.run(step, files, 35, "agent-hub-test-" + uid()[:10])
    )
    assert code == 0, out
    assert expected in out
    if TOOLS[tool].test_report:
        sandbox.check_report(TOOLS[tool].test_report, out)


@pytest.mark.parametrize(
    "tool,script",
    [
        ("node.run", None),
        ("java.run", "app.js"),
        ("node.run", "missing.js"),
        ("npm.test", None),
        ("maven.test", None),
        ("node.check", "app.js"),
        ("shell", None),
    ],
)
def test_invalid_recipe(tool, script):
    with pytest.raises(ValidationError):
        Step(**BASE, tool=tool, reads=["app.js"], script=script)


@pytest.mark.parametrize(
    "report,output,error",
    [
        ("tap", "# pass 0\n# fail 0", "NO_TESTS"),
        ("tap", "# pass 1", "INCOMPLETE_TEST_REPORT"),
        ("surefire", "BUILD SUCCESS", "INCOMPLETE_TEST_REPORT"),
        ("surefire", "Tests run: 2, Failures: 0, Errors: 0, Skipped: 2", "NO_TESTS"),
    ],
)
def test_no_test_evidence(report, output, error):
    with pytest.raises(sandbox.RunError, match=error):
        sandbox.check_report(report, output)


@pytest.mark.skipif(os.getenv("HUB_TEST_DOCKER") != "1", reason="requires local Docker")
def test_mixed_task(tmp_path):
    import time

    from fastapi.testclient import TestClient

    from hub.api import create_app

    root = tmp_path / "project"
    home = tmp_path / "data"
    root.mkdir()
    files = {
        **JAVA,
        **NPM,
        "first.js": """
const fs = require('node:fs');
if (process.getuid() !== 65534 || fs.existsSync('app.js') ||
    fs.readdirSync('/sys/class/net').join() !== 'lo') process.exit(1);
fs.writeFileSync('scratch', 'private');
""",
        "app.js": "if(require('fs').existsSync('scratch')) process.exit(1)",
    }
    for name, content in files.items():
        (root / name).write_text(content)
    with TestClient(create_app(home, {})) as client:
        client.headers["Authorization"] = "Bearer " + (home / "token").read_text()
        info = client.get("/api/tools").json()
        assert set(info["commands"]) == set(TOOLS)
        assert all(t["available"] for t in info["tools"].values())
        grant = client.post(
            "/api/projects",
            json={
                "name": "mixed",
                "root": str(root),
                "files": list(files),
                "scripts": ["first.js", "Main.java"],
                "commands": list(TOOLS),
                "confirm_local_access": True,
            },
        )
        assert grant.status_code == 201, grant.text
        project = grant.json()
        steps = [
            dict(
                BASE, id="start", tool="node.run", script="first.js", reads=["first.js"]
            ),
            dict(
                BASE,
                id="other",
                tool="java.run",
                script="Main.java",
                reads=["Main.java"],
            ),
            dict(
                BASE,
                id="finish",
                tool="npm.test",
                reads=["app.js", "package.json"],
                needs=["start"],
            ),
        ]
        plan = {
            "workspace_id": project["workspace_id"],
            "goal": "verify",
            "sources": project["sources"],
            "steps": steps,
        }
        denied = dict(BASE, tool="node.run", script="app.js", reads=["app.js"])
        assert (
            client.post("/api/tasks", json=dict(plan, steps=[denied])).status_code
            == 403
        )
        task = client.post("/api/tasks", json=plan)
        assert task.status_code == 201, task.text
        url = "/api/tasks/" + task.json()["id"]
        assert (
            client.post(
                url + "/approve",
                json={
                    "revision": 1,
                    "allow_tools": True,
                    "allow_external_processing": False,
                },
            ).status_code
            == 200
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = client.get(url).json()["status"]
            if status in ("FAILED", "COMPLETED"):
                break
            time.sleep(0.2)
        history = client.get(url + "/tools").json()
        assert status == "COMPLETED", history
        details = [r["details"] for r in history]
        assert len({d["container"] for d in details}) == 3
        assert {d["service"] for d in details} == {
            "sandbox-node",
            "sandbox-java",
            "sandbox-npm",
        }
        assert not (root / "scratch").exists()
