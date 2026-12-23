"""Closed tool catalog shared by planning, authorization and Docker execution."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Runtime:
    service: str
    image: str


NODE_IMAGE = (
    "node@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400"
)
RUNTIMES = {
    "python": Runtime(
        "sandbox",
        "python@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e",
    ),
    "node": Runtime("sandbox-node", NODE_IMAGE),
    "npm": Runtime("sandbox-npm", NODE_IMAGE),
    "java": Runtime(
        "sandbox-java",
        "eclipse-temurin@sha256:c07bb82e004a166b5d3d63b84ad70e2e822f228505e2e0c0b8dfdc2890d22f13",
    ),
    "maven": Runtime("sandbox-maven", "agent-hub-maven:3.9-jdk21-v1"),
}


@dataclass(frozen=True)
class Tool:
    runtime: str
    description: str
    argv: tuple[str, ...] = ()
    extensions: tuple[str, ...] = ()
    script: bool = False
    manifest: str | None = None
    test_report: str | None = None

    def validate(self, reads, script):
        if self.manifest and self.manifest not in reads:
            raise ValueError(f"Missing {self.manifest} in reads")
        if self.extensions and not any(p.endswith(self.extensions) for p in reads):
            raise ValueError(f"Expected input matching {self.extensions}")
        if self.script != bool(script) or (
            script and (script not in reads or not script.endswith(self.extensions))
        ):
            raise ValueError("Invalid script")

    def command(self, reads, script):
        if script:
            return (*self.argv, "./" + script)
        if self.test_report or self.manifest:
            return self.argv
        return (*self.argv, *("./" + p for p in reads if p.endswith(self.extensions)))


JS = (".js", ".mjs", ".cjs")
MVN = ("mvn", "-o", "-B", "-ntp", "-Dmaven.repo.local=/opt/repository")
TOOLS = {
    "python.check": Tool("python", "Compile Python sources", extensions=(".py",)),
    "python.run": Tool(
        "python", "Run a Python script", extensions=(".py",), script=True
    ),
    "python.unittest": Tool(
        "python", "Discover test*.py", extensions=(".py",), test_report="unittest"
    ),
    "node.check": Tool(
        "node",
        "Check JS syntax",
        ("sh", "-ec", 'for file do node --check "$file"; done', "check"),
        JS,
    ),
    "node.run": Tool("node", "Run a JS script", ("node",), JS, script=True),
    "node.test": Tool(
        "node",
        "Discover Node tests",
        ("node", "--test", "--test-reporter=tap"),
        extensions=JS,
        test_report="tap",
    ),
    "npm.test": Tool(
        "npm",
        "Run package test script offline",
        ("npm", "--offline", "test"),
        manifest="package.json",
    ),
    "npm.build": Tool(
        "npm",
        "Run package build script offline",
        ("npm", "--offline", "run", "build"),
        manifest="package.json",
    ),
    "java.compile": Tool(
        "java",
        "Compile Java sources",
        ("javac", "-proc:none", "-encoding", "UTF-8", "-d", "/work/classes"),
        (".java",),
    ),
    "java.run": Tool(
        "java",
        "Launch Java source",
        ("java", "--source", "21"),
        (".java",),
        script=True,
    ),
    "maven.validate": Tool(
        "maven", "Validate offline", (*MVN, "validate"), manifest="pom.xml"
    ),
    "maven.compile": Tool(
        "maven", "Compile offline", (*MVN, "compile"), manifest="pom.xml"
    ),
    "maven.test": Tool(
        "maven",
        "Run Surefire offline",
        (*MVN, "-DfailIfNoTests=true", "test"),
        manifest="pom.xml",
        test_report="surefire",
    ),
    "maven.package": Tool(
        "maven", "Package offline", (*MVN, "package"), manifest="pom.xml"
    ),
}
Command = Literal[*TOOLS]
SCRIPT_EXTENSIONS = tuple(
    ext for t in TOOLS.values() if t.script for ext in t.extensions
)
