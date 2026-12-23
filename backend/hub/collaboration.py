"""Map approved DAG edges to pinned files, directed messages and output contracts."""

import json

from . import workspace
from .adapters import RunError
from .decision import clean_json
from .models import Handoff
from .store import now

PLANNING = (
    " Each step may also have reads and writes arrays of relative text file names, "
    "and send_to listing direct dependent step IDs for directed messages. "
    "Use these for file or communication tasks. A reader must need the prior writer "
    "or read a listed source. An editor must read the file and need the prior writer. "
    "No parallel writers for the same file. Do not invent source files. Available sources: "
)


def bind(db, plan, task_id):
    outputs = {p for s in plan.steps for p in s.writes}
    if plan.workspace_id:
        workspace.require(db, plan.workspace_id)
    elif outputs:
        plan.workspace_id = workspace.create(db, "Task " + task_id)["id"]
    for path, n in plan.sources.items():
        workspace.version(db, plan.workspace_id, path, n)
    bases = {p: plan.sources.get(p, 0) for p in outputs}
    for path, n in bases.items():
        workspace.check(db, plan.workspace_id, path, n)
    return bases


def preflight(db, t):
    for path, n in t.get("write_heads", {}).items():
        workspace.check(db, t["plan"]["workspace_id"], path, n)


def inbox(db, t, step):
    rows = []
    for source in step["needs"]:
        origin = t["steps"][source]["file_id"]
        rows.extend(
            db.rows(
                """SELECT seq,sender,agent,body FROM messages
            WHERE task=? AND recipient=? AND source=? ORDER BY seq""",
                t["id"],
                step["id"],
                origin,
            )
        )
    return rows


def context(db, t, step):
    plan = t["plan"]
    space = plan.get("workspace_id")
    for path in step.get("writes", []):
        workspace.check(db, space, path, t["write_heads"][path])
    review = step["id"] == "@review"
    versions = (
        {}
        if review
        else {p: plan.get("sources", {}).get(p) for p in step.get("reads", [])}
    )
    for parent in plan["steps"]:
        if parent["id"] in step["needs"]:
            for name, n in t["steps"][parent["id"]].get("published", {}).items():
                if review or name in versions:
                    versions[name] = n
    files = {
        p: {"version": n, "content": workspace.read(db, space, p, n)}
        for p, n in versions.items()
    }
    messages = [] if review else inbox(db, t, step)
    data = {}
    if files:
        data["files"] = files
    if messages:
        data["messages"] = messages
    prior = (
        t["steps"].get(step["id"], {}).get("correction", {}).get("prior_versions", {})
    )
    if prior:
        data["previous_draft"] = {
            p: workspace.read(db, space, p, n) for p, n in prior.items()
        }
    return data, versions, messages


def contract(step):
    writes = step.get("writes", [])
    targets = step.get("send_to", [])
    if not writes and not targets:
        return ""
    shape = {
        "answer": "brief result summary",
        "files": {p: "full UTF-8 text" for p in writes},
        "messages": {k: "note for the recipient" for k in targets},
    }
    return (
        "\nReturn ONLY a JSON object with exactly these file and recipient keys. "
        "Replace placeholders with actual content. Do not use filesystem tools. "
        "The hub saves the files and forwards each message. "
        + json.dumps(shape, ensure_ascii=False)
    )


def decode(step, raw):
    if not contract(step):
        return raw, None
    try:
        packet = Handoff.model_validate_json(clean_json(raw), strict=True)
        if set(packet.files) != set(step["writes"]) or set(packet.messages) != set(
            step["send_to"]
        ):
            raise ValueError
    except ValueError:
        raise RunError("INVALID_HANDOFF") from None
    return packet.answer, packet


def publish(db, t, step, packet, versions, received):
    """Commit with the answer, state transition and events in Store.save."""
    tid, key, actor = t["id"], step["id"], step["agent"]
    state = t["steps"][key]
    if packet:
        space = t["plan"]["workspace_id"]
        for path in packet.files:
            workspace.check(db, space, path, t["write_heads"][path])
        for path, text in packet.files.items():
            n = workspace.put(
                db,
                space,
                path,
                t["write_heads"][path],
                text,
                actor,
                tid,
                key,
                t["revision"],
            )
            t["write_heads"][path] = n
            state.setdefault("published", {})[path] = n
        for dest, body in packet.messages.items():
            cursor = db.db.execute(
                """INSERT INTO messages
                (task,revision,sender,agent,recipient,source,body,created) VALUES(?,?,?,?,?,?,?,?)""",
                (tid, t["revision"], key, actor, dest, state["file_id"], body, now()),
            )
            db.log(tid, "MESSAGE_SENT", key, str(cursor.lastrowid))
    if versions:
        state["consumed"] = versions
        db.log(tid, "FILES_CONSUMED", key, state["file_id"])
    for message in received:
        db.db.execute(
            "INSERT INTO deliveries VALUES(?,?,?,?)",
            (message["seq"], actor, state["file_id"], now()),
        )
        db.log(tid, "MESSAGE_DELIVERED", key, str(message["seq"]))
