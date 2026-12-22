"""Zero-dependency Stdio JSON-RPC 2.0 MCP Server for Synapse Studio.

Hard safety boundary:
- Exposes ONLY read-only inspection tools plus controlled roundtable discussion
  and execution receipt submission.
- NEVER exposes approve_plan, authorize, merge, abort, pause_plan, recover,
  or any arbitrary shell/file write primitives.
"""
import json
import os
import sys
from pathlib import Path

from evidence import revalidate_evidence
from station import Station

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "synapse-studio"
SERVER_VERSION = "0.4.2"

FORBIDDEN_TOOLS = frozenset({
    "approve_plan", "authorize", "merge", "merge_strict", "abort", "abort_plan",
    "pause_plan", "recover", "dispatch", "set_plan", "delete", "exec", "shell",
})

MAX_LINE_BYTES = 262144
MAX_TASK_LIST = 200

TOOL_DEFS = [
    {
        "name": "list_tasks",
        "description": "List tasks in the Synapse Studio station (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project filter."},
                "state": {"type": "string", "description": "Optional state filter."},
                "include_archived": {"type": "boolean", "description": "Include archived tasks."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_task",
        "description": "Inspect a single task snapshot and evidence validation status (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Full task ID or unambiguous hex prefix."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_discussion",
        "description": "Read roundtable discussion entries and plan status for a task (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Full task ID or unambiguous hex prefix."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_subtasks",
        "description": "Inspect planned and materialized DAG subtasks for a parent task (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "parent_id": {"type": "string", "description": "Full parent task ID or unambiguous hex prefix."},
            },
            "required": ["parent_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "append_discussion",
        "description": (
            "Append one roundtable discussion entry (propose/critique/revise/approve). "
            "Content is sanitized against prompt-injection and size limits; locked plans cannot be replaced."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "actor": {"type": "string"},
                "round": {"type": "integer", "minimum": 1, "maximum": 6},
                "stance": {"type": "string", "enum": ["propose", "critique", "revise", "approve"]},
                "content": {"type": "string"},
                "proposed_plan": {"type": "object"},
            },
            "required": ["task_id", "actor", "round", "stance", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_receipt",
        "description": (
            "Submit an execution receipt for an actively running task with matching actor and dispatch_id. "
            "Verifies artifact bounds and test receipts; NEVER auto-merges or bypasses human approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "actor": {"type": "string"},
                "dispatch_id": {"type": "string"},
                "outcome": {"type": "string", "enum": ["pause", "deliver", "failed"]},
                "progress": {"type": "integer", "minimum": 0, "maximum": 100},
                "done": {"type": "string"},
                "next_step": {"type": "string"},
                "artifacts": {"type": "array", "items": {"type": "string"}},
                "test_receipt": {"type": "object"},
            },
            "required": ["task_id", "actor", "dispatch_id", "outcome", "progress", "done"],
            "additionalProperties": False,
        },
    },
]

TOOL_MAP = {t["name"]: t for t in TOOL_DEFS}


def _load_tasks(reader):
    return [json.loads(row[0]) for row in reader.execute("SELECT body FROM relay_tasks ORDER BY rowid DESC")]


def _resolve_by_id(tasks, task_id):
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string")
    raw = task_id.strip().lower()
    hits = [t for t in tasks if t["id"].lower() == raw]
    if not hits:
        hits = [t for t in tasks if t["id"].lower().startswith(raw)]
    if len(hits) == 0:
        raise KeyError(task_id)
    if len(hits) > 1:
        raise ValueError(f"ambiguous task id prefix: {task_id}")
    return hits[0]


def _sanitize_task_snapshot(task):
    return {
        k: task.get(k)
        for k in (
            "id", "project", "title", "coordinator", "state", "progress",
            "done", "next_step", "archived", "plan_status", "plan_sha256",
            "parent_id", "plan_key", "depends_on", "dispatched_at",
            "active_dispatch", "evidence", "merge_audit",
        )
    }


def _validate_value(key, val, spec):
    expected = spec.get("type")
    if expected == "string":
        if not isinstance(val, str):
            raise ValueError(f"argument '{key}' must be a string")
    elif expected == "integer":
        if type(val) is not int:
            raise ValueError(f"argument '{key}' must be an integer")
        if "minimum" in spec and val < spec["minimum"]:
            raise ValueError(f"argument '{key}' must be >= {spec['minimum']}")
        if "maximum" in spec and val > spec["maximum"]:
            raise ValueError(f"argument '{key}' must be <= {spec['maximum']}")
    elif expected == "boolean":
        if type(val) is not bool:
            raise ValueError(f"argument '{key}' must be a boolean")
    elif expected == "object":
        if not isinstance(val, dict):
            raise ValueError(f"argument '{key}' must be an object")
    elif expected == "array":
        if not isinstance(val, list):
            raise ValueError(f"argument '{key}' must be an array")
        item_spec = spec.get("items")
        if isinstance(item_spec, dict):
            for idx, item in enumerate(val):
                _validate_value(f"{key}[{idx}]", item, item_spec)
    if "enum" in spec and val not in spec["enum"]:
        raise ValueError(f"argument '{key}' must be one of {spec['enum']}")


def _check_allowed_keys(args, schema):
    props = schema.get("properties") or {}
    extra = set(args) - set(props)
    if extra:
        raise ValueError(f"unexpected argument(s): {', '.join(sorted(extra))}")
    for req in schema.get("required") or ():
        if req not in args:
            raise ValueError(f"missing required argument: {req}")
    for key, val in args.items():
        spec = props.get(key)
        if isinstance(spec, dict):
            _validate_value(key, val, spec)


def _call_tool(station_dir: Path, name: str, arguments: dict) -> dict:
    if name in FORBIDDEN_TOOLS:
        raise PermissionError(f"tool '{name}' is forbidden via MCP (human approval required)")
    schema = TOOL_MAP.get(name)
    if schema is None:
        raise KeyError(f"unknown tool: {name}")
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    _check_allowed_keys(arguments, schema["inputSchema"])

    if name in ("list_tasks", "get_task", "get_discussion", "get_subtasks"):
        with Station(station_dir, object(), inspect_only=True) as st:
            tasks = _load_tasks(st.reader)
            if name == "list_tasks":
                include_archived = arguments.get("include_archived", False)
                if not isinstance(include_archived, bool):
                    raise ValueError("include_archived must be a boolean")
                if not include_archived:
                    tasks = [t for t in tasks if not t.get("archived")]
                if "project" in arguments:
                    if not isinstance(arguments["project"], str):
                        raise ValueError("project must be a string")
                    tasks = [t for t in tasks if t["project"] == arguments["project"]]
                if "state" in arguments:
                    if not isinstance(arguments["state"], str):
                        raise ValueError("state must be a string")
                    tasks = [t for t in tasks if t["state"] == arguments["state"]]
                tasks = tasks[:MAX_TASK_LIST]
                return {
                    "station_id": st.registry.identity,
                    "count": len(tasks),
                    "tasks": [
                        {k: t.get(k) for k in ("id", "project", "title", "coordinator", "state", "progress", "next_step", "plan_status", "parent_id", "plan_key")}
                        for t in tasks
                    ],
                }
            if name == "get_task":
                hit = _resolve_by_id(tasks, arguments["task_id"])
                ev_check = revalidate_evidence(hit, allowed_roots=[st.root])
                return {
                    "station_id": st.registry.identity,
                    "task": _sanitize_task_snapshot(hit),
                    "evidence_check": ev_check,
                }
            if name == "get_discussion":
                hit = _resolve_by_id(tasks, arguments["task_id"])
                disc = hit.get("discussion") or []
                return {
                    "station_id": st.registry.identity,
                    "task_id": hit["id"],
                    "title": hit["title"],
                    "plan_status": hit.get("plan_status", "none"),
                    "count": len(disc),
                    "discussion": disc,
                }
            parent = _resolve_by_id(tasks, arguments["parent_id"])
            children = [t for t in reversed(tasks) if t.get("parent_id") == parent["id"]]
            return {
                "station_id": st.registry.identity,
                "parent_id": parent["id"],
                "parent_title": parent["title"],
                "plan_status": parent.get("plan_status", "none"),
                "plan_sha256": parent.get("plan_sha256"),
                "count": len(children),
                "subtasks": [
                    {k: c.get(k) for k in ("id", "plan_key", "title", "coordinator", "state", "progress", "depends_on", "next_step")}
                    for c in children
                ],
            }

    # Controlled write tools: never expose human-approval or merge gates
    key = object()
    with Station(station_dir, key, skip_reset=True) as st:
        if name == "append_discussion":
            entry = {
                "actor": arguments["actor"],
                "round": arguments["round"],
                "stance": arguments["stance"],
                "content": arguments["content"],
            }
            if "proposed_plan" in arguments:
                entry["proposed_plan"] = arguments["proposed_plan"]
            updated = st.relay.append_discussion(arguments["task_id"], entry)
            return {
                "ok": True,
                "task_id": updated["id"],
                "plan_status": updated.get("plan_status", "none"),
                "discussion_count": len(updated.get("discussion") or []),
            }

        # submit_receipt: strict active dispatch_id + actor check, never auto-merges
        task_id = arguments["task_id"]
        actor = arguments["actor"]
        dispatch_id = arguments["dispatch_id"]
        if not isinstance(dispatch_id, str) or not dispatch_id.strip():
            raise ValueError("dispatch_id required")
        task = st.relay.resume(resume_id=task_id)
        if "id" not in task:
            raise KeyError(task_id)
        if task.get("state") != "running":
            raise ValueError("task is not running")
        if task.get("coordinator") != actor:
            raise PermissionError("current coordinator required")
        active_dispatch = task.get("active_dispatch")
        if not active_dispatch or dispatch_id != active_dispatch:
            raise ValueError("stale or mismatched dispatch_id")

        raw = {
            "task_id": task_id,
            "actor": actor,
            "dispatch_id": dispatch_id,
            "outcome": arguments["outcome"],
            "progress": arguments["progress"],
            "done": arguments["done"],
            "next_step": arguments.get("next_step", ""),
        }
        if "artifacts" in arguments:
            raw["artifacts"] = arguments["artifacts"]
        if "test_receipt" in arguments:
            raw["test_receipt"] = arguments["test_receipt"]

        collected = st.dispatcher.collect(
            task_id, actor, raw, require_dispatch_id=True, user_key=key
        )
        updated = collected["task"]
        return {
            "ok": True,
            "task_id": updated["id"],
            "state": updated["state"],
            "progress": updated["progress"],
            "outcome": collected["receipt"]["outcome"],
        }


def _rpc_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": str(message)}}


def _rpc_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _has_surrogates(val) -> bool:
    stack = [val]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if any(0xD800 <= ord(ch) <= 0xDFFF for ch in cur):
                return True
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, dict):
            for k, v in cur.items():
                stack.append(k)
                stack.append(v)
    return False


def handle_request(station_dir: Path, msg):
    if _has_surrogates(msg):
        return _rpc_error(None, -32600, "Invalid Request: lone Unicode surrogate not allowed")
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    method = msg.get("method")
    if not isinstance(method, str):
        return _rpc_error(msg.get("id"), -32600, "Invalid Request: missing method")
    is_notification = "id" not in msg
    req_id = msg.get("id")
    params = msg.get("params") if "params" in msg else {}

    if method == "notifications/initialized" or is_notification:
        return None
    if method == "initialize":
        return _rpc_result(req_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "ping":
        return _rpc_result(req_id, {})
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": TOOL_DEFS})
    if method == "tools/call":
        if not isinstance(params, dict):
            return _rpc_error(req_id, -32602, "Invalid params: expected object")
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or not name:
            return _rpc_error(req_id, -32602, "Invalid params: missing tool name")
        if name in FORBIDDEN_TOOLS:
            return _rpc_error(req_id, -32601, f"Tool '{name}' is forbidden via MCP (human approval required)")
        if name not in TOOL_MAP:
            return _rpc_error(req_id, -32601, f"Unknown tool: {name}")
        try:
            payload = _call_tool(station_dir, name, args)
        except Exception as exc:
            return _rpc_result(req_id, {
                "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                "isError": True,
            })
        return _rpc_result(req_id, {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": False,
        })
    return _rpc_error(req_id, -32601, f"Method not found: {method}")


def build_mcp_config(station_dir: str | Path, *, python_exe: str | None = None, cli_path: str | None = None) -> dict:
    py = python_exe or sys.executable
    cli = cli_path or str(Path(__file__).resolve().parent / "cli.py")
    station = str(Path(station_dir).resolve()) if station_dir else "<PATH_TO_STATION_DIR>"
    return {
        "mcpServers": {
            "synapse-studio": {
                "command": py,
                "args": ["-B", "-E", "-S", "-X", "utf8", cli, "--station", station, "mcp-server"],
                "env": {"PYTHONUTF8": "1"},
            }
        }
    }


def _strip_surrogates(val):
    if isinstance(val, str):
        return "".join(ch for ch in val if not (0xD800 <= ord(ch) <= 0xDFFF))
    if isinstance(val, list):
        return [_strip_surrogates(x) for x in val]
    if isinstance(val, dict):
        return {_strip_surrogates(k): _strip_surrogates(v) for k, v in val.items()}
    return val


def _write_json_line(out, obj) -> None:
    safe_obj = _strip_surrogates(obj)
    text = json.dumps(safe_obj, ensure_ascii=False) + "\n"
    try:
        out.write(text)
    except UnicodeEncodeError:
        out.write(json.dumps(safe_obj, ensure_ascii=True) + "\n")
    out.flush()


def _discard_rest_of_line(inp) -> None:
    while True:
        chunk = inp.readline(MAX_LINE_BYTES)
        if not chunk or chunk.endswith("\n"):
            break


def serve_stdio(station_dir: Path, *, stdin=None, stdout=None) -> int:
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    while True:
        try:
            raw_line = inp.readline(MAX_LINE_BYTES + 1)
        except (UnicodeError, ValueError):
            _write_json_line(out, _rpc_error(None, -32700, "Parse error: invalid UTF-8 input"))
            continue
        if not raw_line:
            break
        if len(raw_line) > MAX_LINE_BYTES or (
            not raw_line.endswith("\n") and len(raw_line.encode("utf-8", errors="replace")) > MAX_LINE_BYTES
        ):
            if not raw_line.endswith("\n"):
                _discard_rest_of_line(inp)
            _write_json_line(out, _rpc_error(None, -32600, "Request exceeds size limit"))
            continue
        if len(raw_line.encode("utf-8", errors="replace")) > MAX_LINE_BYTES:
            _write_json_line(out, _rpc_error(None, -32600, "Request exceeds size limit"))
            continue
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (json.JSONDecodeError, RecursionError, UnicodeError, ValueError) as exc:
            _write_json_line(out, _rpc_error(None, -32700, f"Parse error: {exc}"))
            continue
        try:
            resp = handle_request(station_dir, msg)
        except (RecursionError, UnicodeError, ValueError) as exc:
            req_id = msg.get("id") if isinstance(msg, dict) else None
            resp = _rpc_error(req_id, -32600, f"Invalid Request: {exc}")
        if resp is not None:
            _write_json_line(out, resp)
    return 0


if __name__ == "__main__":
    station_env = os.environ.get("SYNAPSE_STATION_DIR", "").strip()
    if len(sys.argv) > 1 and sys.argv[1].strip():
        station_env = sys.argv[1].strip()
    if not station_env:
        sys.stderr.write("error: station directory required\n")
        raise SystemExit(1)
    raise SystemExit(serve_stdio(Path(station_env)))
