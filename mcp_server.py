"""Zero-dependency Stdio JSON-RPC 2.0 MCP Server for Synapse Studio.

Hard safety boundary:
- Exposes ONLY read-only inspection tools plus controlled roundtable discussion
  and execution receipt submission.
- NEVER exposes approve_plan, authorize, merge, abort, pause_plan, recover,
  or any arbitrary shell/file write primitives.
"""
import datetime
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from pathlib import Path

from audit import build_audit_report, station_health_check
from evidence import revalidate_evidence
from station import Station
from workflows import assert_workflow_target_eligible, list_workflows, render_workflow_plan

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "synapse-studio"
SERVER_VERSION = "1.2.2"

FORBIDDEN_TOOLS = frozenset({
    "approve_plan", "authorize", "merge", "merge_strict", "abort", "abort_plan",
    "pause_plan", "recover", "dispatch", "set_plan", "delete", "exec", "shell",
    "compact_ledger", "export_audit", "switch_station",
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
    {
        "name": "apply_workflow_template",
        "description": (
            "Apply a built-in multi-agent workflow template (e.g. dev-review-signoff, parallel-audit, roundtable-plan) "
            "to an existing task as a DRAFT DAG plan. NEVER approves, authorizes, or dispatches tasks; "
            "refuses to overwrite locked or materialized plans."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Full task ID or unambiguous hex prefix."},
                "template": {"type": "string", "description": "Built-in workflow template ID."},
                "role_map": {"type": "object", "description": "Mapping of template role keys to active agent names."},
                "goal": {"type": "string", "description": "Optional goal text (defaults to task title)."},
                "max_concurrent": {"type": "integer", "minimum": 1, "maximum": 4},
            },
            "required": ["task_id", "template", "role_map"],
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

        if name == "apply_workflow_template":
            tasks = _load_tasks(st.relay.db)
            hit = _resolve_by_id(tasks, arguments["task_id"])
            assert_workflow_target_eligible(hit)
            raw_goal = arguments.get("goal")
            goal = hit["title"] if (raw_goal is None or (isinstance(raw_goal, str) and not raw_goal.strip())) else raw_goal
            plan = render_workflow_plan(
                arguments["template"],
                goal=goal,
                role_map=arguments["role_map"],
                active_members=set(st.registry.candidates()),
                max_concurrent=arguments.get("max_concurrent"),
            )
            updated = st.relay.set_plan(hit["id"], plan)
            return {
                "ok": True,
                "task_id": updated["id"],
                "template": arguments["template"],
                "plan_status": updated.get("plan_status", "draft"),
                "plan_sha256": updated.get("plan_sha256"),
                "subtask_count": len(plan["subtasks"]),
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


RESOURCE_DEFS = [
    {
        "uri": "synapse://station/summary",
        "name": "Station Summary",
        "description": "Read-only overview of station identity, active agents, and pending approval count.",
        "mimeType": "application/json",
    },
    {
        "uri": "synapse://tasks/pending_approval",
        "name": "Pending Approval Tasks",
        "description": "Read-only list of tasks currently awaiting human confirmation or plan approval.",
        "mimeType": "application/json",
    },
    {
        "uri": "synapse://tasks/active",
        "name": "Active Tasks",
        "description": "Read-only list of non-archived, non-merged tasks in the station.",
        "mimeType": "application/json",
    },
    {
        "uri": "synapse://workflows/catalog",
        "name": "Workflow Templates Catalog",
        "description": "Read-only list of built-in multi-agent workflow templates and their required roles.",
        "mimeType": "application/json",
    },
    {
        "uri": "synapse://station/health",
        "name": "Station Health & Backup Self-Check",
        "description": "Read-only SQLite integrity, evidence verification, and backup health report.",
        "mimeType": "application/json",
    },
]

RESOURCE_TEMPLATES = [
    {
        "uriTemplate": "synapse://task/{task_id}/brief",
        "name": "Task Handoff Brief",
        "description": "Read-only task snapshot, discussion summary, and live evidence validation.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "synapse://task/{task_id}/audit",
        "name": "Task Audit Timeline & Evidence Chain",
        "description": "Read-only chronological audit timeline, child subtasks, and live evidence verification.",
        "mimeType": "application/json",
    },
]

PROMPT_DEFS = [
    {
        "name": "handoff_brief",
        "description": "Generate a structured read-only handoff brief for continuing a task cleanly.",
        "arguments": [
            {"name": "task_id", "description": "Full task ID or unambiguous hex prefix.", "required": True},
        ],
    },
    {
        "name": "readonly_review",
        "description": "Generate a strict read-only independent verification checklist for a task.",
        "arguments": [
            {"name": "task_id", "description": "Full task ID or unambiguous hex prefix.", "required": True},
        ],
    },
]

_TASK_BRIEF_URI_RE = re.compile(r"^synapse://task/([0-9a-fA-F]{4,32})/brief$")
_TASK_AUDIT_URI_RE = re.compile(r"^synapse://task/([0-9a-fA-F]{4,32})/audit$")


def _read_resource(station_dir: Path, uri: str) -> dict:
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("uri must be a non-empty string")
    uri = uri.strip()
    with Station(station_dir, object(), inspect_only=True) as st:
        tasks = _load_tasks(st.reader)
        if uri == "synapse://station/summary":
            by_state = {}
            pending_approval = 0
            active_count = 0
            for t in tasks:
                if t.get("archived"):
                    continue
                st_name = t.get("state", "pending")
                by_state[st_name] = by_state.get(st_name, 0) + 1
                if st_name != "merged":
                    active_count += 1
                if st_name == "awaiting_user" or t.get("plan_status") == "converged":
                    pending_approval += 1
            payload = {
                "station_id": st.registry.identity,
                "agents": st.registry.candidates(),
                "total_tasks": len(tasks),
                "active_tasks": active_count,
                "pending_approval_count": pending_approval,
                "by_state": by_state,
            }
        elif uri == "synapse://tasks/pending_approval":
            all_hits = [
                {
                    "id": t["id"],
                    "project": t["project"],
                    "title": t["title"],
                    "coordinator": t["coordinator"],
                    "state": t["state"],
                    "plan_status": t.get("plan_status", "none"),
                    "progress": t["progress"],
                    "next_step": t.get("next_step", ""),
                }
                for t in tasks
                if not t.get("archived") and (t.get("state") == "awaiting_user" or t.get("plan_status") == "converged")
            ]
            hits = all_hits[:MAX_TASK_LIST]
            payload = {"station_id": st.registry.identity, "count": len(hits), "total": len(all_hits), "tasks": hits}
        elif uri == "synapse://tasks/active":
            all_hits = [
                {
                    "id": t["id"],
                    "project": t["project"],
                    "title": t["title"],
                    "coordinator": t["coordinator"],
                    "state": t["state"],
                    "plan_status": t.get("plan_status", "none"),
                    "progress": t["progress"],
                    "next_step": t.get("next_step", ""),
                }
                for t in tasks
                if not t.get("archived") and t.get("state") != "merged"
            ]
            hits = all_hits[:MAX_TASK_LIST]
            payload = {"station_id": st.registry.identity, "count": len(hits), "total": len(all_hits), "tasks": hits}
        elif uri == "synapse://workflows/catalog":
            wfs = list_workflows()
            payload = {"station_id": st.registry.identity, "count": len(wfs), "workflows": wfs}
        elif uri == "synapse://station/health":
            payload = station_health_check(st)
        else:
            m_brief = _TASK_BRIEF_URI_RE.match(uri)
            m_audit = _TASK_AUDIT_URI_RE.match(uri)
            if m_brief:
                hit = _resolve_by_id(tasks, m_brief.group(1))
                ev_check = revalidate_evidence(hit, allowed_roots=[st.root])
                try:
                    from context_pack import build_takeover_brief
                    takeover = build_takeover_brief(st, hit, tasks)
                except Exception as exc:
                    takeover = {"error": str(exc)}
                payload = {
                    "station_id": st.registry.identity,
                    "task": hit,
                    "evidence_check": ev_check,
                    "takeover_brief": takeover,
                }
            elif m_audit:
                payload = build_audit_report(st, task_id=m_audit.group(1))
            else:
                raise ValueError(f"unsupported resource URI: {uri}")
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        ]
    }


def _get_prompt(station_dir: Path, name: str, arguments) -> dict:
    if not isinstance(name, str) or name not in ("handoff_brief", "readonly_review"):
        raise ValueError(f"unknown prompt: {name}")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    task_id = arguments.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id argument is required")
    with Station(station_dir, object(), inspect_only=True) as st:
        tasks = _load_tasks(st.reader)
        hit = _resolve_by_id(tasks, task_id)
        ev_check = revalidate_evidence(hit, allowed_roots=[st.root])
        disc = hit.get("discussion") or []
    summary_lines = [
        f"Task ID: {hit['id']}",
        f"Project: {hit['project']}",
        f"Title: {hit['title']}",
        f"Coordinator: {hit['coordinator']}",
        f"State: {hit['state']} ({hit['progress']}%)",
        f"Plan Status: {hit.get('plan_status', 'none')}",
        f"Done: {hit.get('done') or 'N/A'}",
        f"Next Step: {hit.get('next_step') or 'N/A'}",
        f"Evidence OK: {ev_check.get('ok')} (issues: {ev_check.get('issues') or []})",
        f"Discussion Entries: {len(disc)}",
    ]
    body = "\n".join(summary_lines)
    if name == "handoff_brief":
        text = (
            "Continue this Synapse Studio task from its verified checkpoint. "
            "Do not bypass human approval gates.\n\n" + body
        )
        desc = "Structured handoff brief for continuing a task."
    else:
        text = (
            "Perform a strict read-only independent verification of this Synapse Studio task. "
            "Do NOT modify repository files, commit, tag, or publish. Verify evidence hashes, "
            "test receipts, and acceptance criteria.\n\n" + body
        )
        desc = "Read-only independent verification prompt."
    return {
        "description": desc,
        "messages": [
            {"role": "user", "content": {"type": "text", "text": text}},
        ],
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
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "ping":
        return _rpc_result(req_id, {})
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": TOOL_DEFS})
    if method == "resources/list":
        return _rpc_result(req_id, {"resources": RESOURCE_DEFS})
    if method == "resources/templates/list":
        return _rpc_result(req_id, {"resourceTemplates": RESOURCE_TEMPLATES})
    if method == "resources/read":
        if not isinstance(params, dict):
            return _rpc_error(req_id, -32602, "Invalid params: expected object")
        try:
            return _rpc_result(req_id, _read_resource(station_dir, params.get("uri")))
        except (ValueError, KeyError) as exc:
            return _rpc_error(req_id, -32602, f"Invalid params: {exc}")
    if method == "prompts/list":
        return _rpc_result(req_id, {"prompts": PROMPT_DEFS})
    if method == "prompts/get":
        if not isinstance(params, dict):
            return _rpc_error(req_id, -32602, "Invalid params: expected object")
        try:
            return _rpc_result(req_id, _get_prompt(station_dir, params.get("name"), params.get("arguments")))
        except (ValueError, KeyError) as exc:
            return _rpc_error(req_id, -32602, f"Invalid params: {exc}")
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


def default_client_config_path(client: str) -> Path:
    home = Path.home()
    if client == "claude":
        if os.name == "nt":
            base = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
            return base / "Claude" / "claude_desktop_config.json"
        if sys.platform == "darwin":
            return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    if client == "cursor":
        return home / ".cursor" / "mcp.json"
    raise ValueError("--config-path is required for generic client")


def _is_reparse_or_link(p: Path) -> bool:
    if p.is_symlink():
        return True
    is_junc = getattr(p, "is_junction", None)
    if callable(is_junc) and is_junc():
        return True
    os_junc = getattr(os.path, "isjunction", None)
    if callable(os_junc) and os_junc(str(p)):
        return True
    return False


def _assert_no_symlink_target(path: Path) -> None:
    abs_path = Path(os.path.abspath(str(path)))
    for p in (abs_path, *abs_path.parents):
        if _is_reparse_or_link(p):
            raise ValueError(f"refusing to write through symlink or junction: {p}")


def install_mcp_config(
    station_dir: str | Path,
    *,
    client: str = "generic",
    config_path: str | Path | None = None,
    apply: bool = False,
    python_exe: str | None = None,
    cli_path: str | None = None,
) -> dict:
    if client not in ("claude", "cursor", "generic"):
        raise ValueError(f"unsupported client: {client}")
    if config_path is not None and str(config_path).strip():
        raw_path = Path(str(config_path).strip())
        if ".." in raw_path.parts:
            raise ValueError("path traversal ('..') is not allowed in config_path")
        target = Path(os.path.abspath(raw_path))
    else:
        target = Path(os.path.abspath(default_client_config_path(client)))

    _assert_no_symlink_target(target)
    if target.exists() and target.is_dir():
        raise ValueError(f"config path is a directory: {target}")

    existing = {}
    if target.exists():
        try:
            raw_text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"existing config is not valid UTF-8 JSON: {exc}") from exc
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"existing config is not valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("existing config root must be a JSON object")
        existing = parsed

    servers = existing.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError("existing config 'mcpServers' must be a JSON object")

    snippet = build_mcp_config(station_dir, python_exe=python_exe, cli_path=cli_path)
    merged = dict(existing)
    merged_servers = dict(servers)
    preserved = sorted(k for k in merged_servers if k != SERVER_NAME)
    merged_servers[SERVER_NAME] = snippet["mcpServers"][SERVER_NAME]
    merged["mcpServers"] = merged_servers

    backup_path = None
    if apply:
        _assert_no_symlink_target(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
            raw_bytes = target.read_bytes()
            for _ in range(16):
                candidate = target.with_name(f"{target.name}.bak.{ts}.{secrets.token_hex(3)}")
                try:
                    bfd = os.open(str(candidate), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    continue
                with os.fdopen(bfd, "wb") as bfh:
                    bfh.write(raw_bytes)
                backup_path = str(candidate)
                break
            else:
                raise OSError("failed to allocate unique backup file")
        fd, tmp_name = tempfile.mkstemp(prefix=".synapse_mcp_", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(merged, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            _assert_no_symlink_target(target)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    return {
        "applied": bool(apply),
        "client": client,
        "config_path": str(target),
        "backup_path": backup_path,
        "server_name": SERVER_NAME,
        "preserved_servers": preserved,
        "config": merged,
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
    buf = getattr(out, "buffer", None)
    if buf is not None:
        try:
            buf.write(text.encode("utf-8"))
            buf.flush()
            return
        except (ValueError, OSError):
            pass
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
