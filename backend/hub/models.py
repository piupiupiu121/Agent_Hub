import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from .tool_registry import TOOLS
from .tool_registry import Command as Builtin

Command = (
    Builtin
    | Annotated[
        str, StringConstraints(pattern=r"^(custom|mcp)\.[a-z][a-z0-9_-]{0,39}$")
    ]
)
PROJECT_FILES = 256

Name = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
Text = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=4000, pattern=r"^[^\x00]+$"
    ),
]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def safe_path(path: str):
    for part in path.split("/"):
        if not re.fullmatch(r"[\w-][\w .-]{0,79}", part) or part.endswith((" ", ".")):
            raise ValueError("Invalid relative file name")
        if re.fullmatch(
            r"con|aux|prn|nul|(?:com|lpt)[0-9¹²³]",
            part.split(".")[0].rstrip(),
            re.IGNORECASE,
        ):
            raise ValueError("Reserved device name")
    return path


FileName = Annotated[str, StringConstraints(max_length=160), AfterValidator(safe_path)]
SpaceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Content = Annotated[str, StringConstraints(max_length=16000, pattern=r"^[^\x00]*$")]
Version = Annotated[int, Field(ge=1, strict=True)]


class Workspace(Model):
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]


class Upload(Model):
    path: FileName
    content: Content
    base_version: int = Field(ge=0, strict=True)


class Handoff(Model):
    answer: Text
    files: dict[FileName, Content] = Field(default_factory=dict, max_length=4)
    messages: dict[Name, Text] = Field(default_factory=dict, max_length=7)


class Scope(Model):
    workspace_id: SpaceId | None = None
    sources: dict[FileName, Version] = Field(
        default_factory=dict, max_length=PROJECT_FILES
    )

    @model_validator(mode="after")
    def source_scope(self):
        if self.sources and not self.workspace_id:
            raise ValueError("Sources need a workspace")
        return self


class Project(Workspace):
    root: str = Field(min_length=1, max_length=400)
    files: list[FileName] = Field(min_length=1, max_length=PROJECT_FILES)
    writable: list[FileName] = Field(default_factory=list, max_length=8)
    agents: list[Name] = Field(default_factory=list, max_length=12)
    commands: list[Command] = Field(default_factory=list, max_length=64)
    scripts: list[FileName] = Field(default_factory=list, max_length=8)
    confirm_local_access: bool = Field(strict=True)


class Scan(Model):
    root: str = Field(min_length=1, max_length=400)
    confirm_local_access: bool = Field(strict=True)


class BuildOptions(Model):
    artifacts: list[FileName] = Field(default_factory=list, max_length=8)
    cache_id: SpaceId | None = None


class ProjectRun(BuildOptions):
    tool: Command
    script: FileName | None = None
    timeout: int = Field(default=120, ge=5, le=600)


class ApplyChange(Model):
    task: SpaceId
    path: FileName
    version: Version
    digest: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    confirm_write: bool = Field(strict=True)


class Step(BuildOptions):
    artifact_inputs: dict[FileName, Name] = Field(default_factory=dict, max_length=8)
    id: Name
    agent: Name | Literal["@sandbox", "@mcp"]
    instruction: Text
    tool: Command | None = None
    script: FileName | None = None
    needs: list[Name] = Field(default_factory=list, max_length=7)
    reads: list[FileName] = Field(default_factory=list, max_length=PROJECT_FILES)
    writes: list[FileName] = Field(default_factory=list, max_length=4)
    send_to: list[Name] = Field(default_factory=list, max_length=7)

    @model_validator(mode="after")
    def check_tool(self):
        if self.artifacts or self.cache_id or self.artifact_inputs:
            if self.agent != "@sandbox":
                raise ValueError("Build options require a Docker step")
            if len({p.casefold() for p in self.artifacts}) != len(self.artifacts):
                raise ValueError("Duplicate artifact")
            paths = [p.casefold() for p in [*self.reads, *self.artifact_inputs]]
            if len(paths) != len(set(paths)) or any(
                a.startswith(b + "/") for a in paths for b in paths
            ):
                raise ValueError("Artifact input conflicts with a project file")
        if self.tool and self.tool.startswith("mcp."):
            if (
                self.agent != "@mcp"
                or len(self.reads) != 1
                or not self.reads[0].endswith(".json")
                or self.script
            ):
                raise ValueError("MCP requires one JSON snapshot")
        elif self.agent == "@mcp" or (self.agent == "@sandbox") != bool(self.tool):
            raise ValueError("Invalid tool agent")
        if not self.tool and len(self.reads) > 8:
            raise ValueError("Agent input limit")
        if self.tool and (not self.reads or self.writes or self.send_to):
            raise ValueError(
                "Tools consume declared snapshots and return only a report"
            )
        if self.tool and self.tool.startswith("custom."):
            if "package.json" not in self.reads or self.script:
                raise ValueError("npm requires package.json")
        elif self.tool in TOOLS:
            TOOLS[self.tool].validate(self.reads, self.script)
        elif self.script:
            raise ValueError("Invalid script")
        return self


class Supervision(Model):
    reviewer: Name
    criteria: list[Text] = Field(
        default_factory=lambda: [
            "All requested deliverables are present, correct and consistent."
        ],
        min_length=1,
        max_length=6,
    )
    fallback_agents: list[Name] = Field(default_factory=list, max_length=4)
    extra_calls: int = Field(default=2, ge=0, le=10)


class Verdict(Model):
    decision: Literal["accept", "revise", "reject", "supplement"]
    reason: Text
    checks: list[bool] = Field(min_length=1, max_length=6)
    target: Name | None = None
    addition: Step | None = None

    @model_validator(mode="after")
    def consistent(self):
        if (self.decision == "accept") != all(self.checks):
            raise ValueError("verdict disagrees with checks")
        if (self.decision == "revise") != (self.target is not None):
            raise ValueError("revision requires one target")
        if (self.decision == "supplement") != (self.addition is not None):
            raise ValueError("supplement requires one step")
        return self


class Acceptance(Model):
    accepted: bool = Field(strict=True)
    comment: Text | None = None


class Profile(Model):
    skills: list[Name] = Field(max_length=12)


class Plan(Scope):
    goal: Text
    steps: list[Step] = Field(min_length=1, max_length=8)
    timeout: int = Field(default=120, ge=5, le=600)
    supervision: Supervision | None = None

    @model_validator(mode="after")
    def validate_order(self):
        seen = set()
        writers = {}
        consumers = {s.id: s.needs for s in self.steps}
        for s in self.steps:
            if (
                s.id in seen
                or not set(s.needs) <= seen
                or len(s.needs) != len(set(s.needs))
            ):
                raise ValueError(
                    "Use unique step IDs and list dependencies before their consumers"
                )
            seen.add(s.id)
            for items in (s.reads, s.writes, s.send_to):
                if len(items) != len(set(items)):
                    raise ValueError("Repeated file or recipient")
            if any(s.id not in consumers.get(dest, []) for dest in s.send_to):
                raise ValueError("Recipient must depend on sender")
            for path, parent in s.artifact_inputs.items():
                if parent not in s.needs or not any(
                    t.id == parent and path in t.artifacts for t in self.steps
                ):
                    raise ValueError(
                        "Artifact must come from a declared direct dependency"
                    )
            for path in s.reads:
                if writers.get(path) not in s.needs and path not in self.sources:
                    raise ValueError("Missing source or direct writer dependency")
            for path in s.writes:
                if path in writers and writers[path] not in s.needs:
                    raise ValueError("Multiple writers must form a dependency chain")
                if (path in writers or path in self.sources) and path not in s.reads:
                    raise ValueError("Updates require reading the prior version")
                writers[path] = s.id
        names = set(writers) | set(self.sources)
        if len({n.casefold() for n in names}) != len(names):
            raise ValueError("Ambiguous file names")
        if any(
            a.casefold().startswith(b.casefold() + "/") for a in names for b in names
        ):
            raise ValueError("File and folder conflict")
        return self


class Request(Scope):
    goal: Text
    agents: list[Name] = Field(default_factory=list, max_length=4)
    master: Name | None = None
    supervision: Supervision | None = None
    timeout: int = Field(default=120, ge=5, le=600)


class Approval(Model):
    revision: int = Field(ge=1)
    allow_external_processing: bool = Field(strict=True)
    allow_tools: bool = Field(default=False, strict=True)
    allow_mcp: bool = Field(default=False, strict=True)


class Probe(Model):
    allow_external_processing: bool = Field(strict=True)
    timeout: int = Field(default=45, ge=1, le=120, strict=True)


class Resume(Approval):
    confirm_replay: bool = Field(strict=True)


class Registration(Model):
    id: Name
    adapter: Name


class Generated(Model):
    steps: list[Step] = Field(min_length=1, max_length=8)
    rationale: Text | None = None
