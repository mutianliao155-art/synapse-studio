"""Cross-entry relay CLI for any Agent: inspect, resume, handoff, and recover tasks cleanly."""
import argparse
import json
import os
import re
import sys
from pathlib import Path

from audit import build_audit_report, compact_station_ledger, export_audit_bundle, render_audit_markdown, station_health_check
from evidence import revalidate_evidence
from relay import CONTINUE, normalized
from station import Station
from workflows import assert_workflow_target_eligible, list_workflows, render_workflow_plan


def _load_tasks(reader):
    return [json.loads(row[0]) for row in reader.execute("SELECT body FROM relay_tasks ORDER BY rowid DESC")]


def _resolve_by_id(tasks, task_id):
    raw = task_id.strip().lower()
    hits = [t for t in tasks if t["id"].lower() == raw]
    if not hits and raw:
        hits = [t for t in tasks if t["id"].lower().startswith(raw)]
    if len(hits) == 0:
        raise KeyError(task_id)
    if len(hits) > 1:
        raise ValueError(f"ambiguous task id prefix: {task_id}")
    return hits[0]


def _match_tasks(tasks, query, project=None):
    pool = [t for t in tasks if project is None or t["project"] == project]
    raw = query.strip()
    if re.fullmatch(r"[0-9a-f]{32}", raw, re.I):
        return [t for t in pool if t["id"].lower() == raw.lower()]
    norm = normalized(raw)
    suffix = CONTINUE.sub("", norm).strip()
    if re.fullmatch(r"[0-9a-f]{32}", suffix):
        return [t for t in pool if t["id"].lower() == suffix.lower()]
    if not suffix:
        return []
    return [t for t in pool if suffix in normalized(t["title"]) or suffix in normalized(t["project"]) or t["id"].startswith(suffix)]


def _brief(task, evidence_check=None):
    base = (
        f"[{task['id'][:8]}] {task['project']} · {task['title']} | "
        f"协调者: {task['coordinator']} | 状态: {task['state']} ({task['progress']}%) | "
        f"下一步: {task['next_step'] or '无'}"
    )
    if evidence_check:
        parts = []
        v_count = sum(1 for a in evidence_check.get("artifacts", []) if a.get("status") == "verified")
        if v_count:
            parts.append(f"已验产物 {v_count} 项")
        tr = evidence_check.get("test_receipt")
        if tr:
            parts.append(f"测试 {tr.get('status')} ({tr.get('passed', 0)} passed/{tr.get('failed', 0)} failed)")
        if not evidence_check.get("ok"):
            parts.append("校验异常: " + "；".join(evidence_check.get("issues", [])))
        if parts:
            base += " | 证据: " + ", ".join(parts)
    return base


def run_cli(argv=None, env=None):
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(description="Synapse Studio cross-entry relay CLI")
    p.add_argument("--station", default=env.get("SYNAPSE_STATION_DIR", ""),
                   help="Independent station directory (or set SYNAPSE_STATION_DIR)")
    p.add_argument("--brief", action="store_true", help="Print compact human-readable summary")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List tasks (read-only)")
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--state", default=None)
    p_list.add_argument("--include-archived", action="store_true", help="Include archived tasks")

    p_status = sub.add_parser("status", help="Inspect one task by ID (read-only)")
    p_status.add_argument("task_id")

    p_discuss = sub.add_parser("discuss", help="Inspect roundtable discussion log for a task (read-only)")
    p_discuss.add_argument("task_id")

    p_subtasks = sub.add_parser("subtasks", help="Inspect planned and materialized subtasks of a parent task (read-only)")
    p_subtasks.add_argument("parent_id")

    p_resume = sub.add_parser("resume", help="Resolve one task from a phrase or ID without mutating (read-only)")
    p_resume.add_argument("query")
    p_resume.add_argument("--project", default=None)

    p_handoff = sub.add_parser("handoff", help="Hand off coordinator to another active agent")
    p_handoff.add_argument("task_id")
    p_handoff.add_argument("--from", dest="actor", required=True)
    p_handoff.add_argument("--to", dest="target", required=True)
    p_handoff.add_argument("--reason", required=True)

    p_recover = sub.add_parser("recover", help="User-confirmed recovery when coordinator is unavailable")
    p_recover.add_argument("task_id")
    p_recover.add_argument("--to", dest="target", required=True)
    p_recover.add_argument("--reason", required=True)
    p_recover.add_argument("--confirm", action="store_true", help="Explicit user confirmation required")

    sub.add_parser("mcp-server", help="Run zero-dependency Stdio JSON-RPC 2.0 MCP server")
    sub.add_parser("mcp-config", help="Print MCP client configuration JSON snippet")
    p_mcp_install = sub.add_parser("mcp-install", help="Safely merge Synapse Studio MCP config into a client JSON file")
    p_mcp_install.add_argument("--client", choices=["claude", "cursor", "generic"], default="generic")
    p_mcp_install.add_argument("--config-path", default=None, help="Target JSON config file path")
    p_mcp_install.add_argument("--apply", action="store_true", help="Write changes (default is dry-run preview)")

    sub.add_parser("workflow-list", help="List built-in multi-agent workflow templates (read-only)")
    p_wf_apply = sub.add_parser("workflow-apply", help="Apply a workflow template to a task as a draft DAG plan")
    p_wf_apply.add_argument("task_id")
    p_wf_apply.add_argument("--template", required=True, help="Workflow template ID")
    p_wf_apply.add_argument("--role", action="append", default=[], metavar="ROLE=AGENT",
                            help="Map a template role to an active agent (repeatable)")
    p_wf_apply.add_argument("--goal", default=None, help="Optional goal text (defaults to task title)")
    p_wf_apply.add_argument("--max-concurrent", type=int, choices=[1, 2, 3, 4], default=None,
                            help="Override max concurrent subtasks (1..4)")
    p_wf_apply.add_argument("--dry-run", action="store_true", help="Preview rendered draft DAG without modifying ledger")

    p_audit = sub.add_parser("audit-export", help="Export chronological audit timeline & evidence chain (read-only unless --save)")
    p_audit.add_argument("--task", default=None, help="Optional single task ID or prefix (includes child subtasks)")
    p_audit.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format")
    p_audit.add_argument("--exclude-archived", action="store_true", help="Exclude archived tasks from station-wide export")
    p_audit.add_argument("--save", action="store_true", help="Save atomically to station/exports/ instead of returning full body")

    p_health = sub.add_parser("health", help="Run read-only station, evidence, and backup integrity self-check")
    p_health.add_argument("--skip-backups", action="store_true", help="Skip scanning backups/ subdirectories")

    p_compact = sub.add_parser("compact", help="Compact SQLite ledger via checkpoint + VACUUM (requires --confirm)")
    p_compact.add_argument("--confirm", action="store_true", help="Explicit human confirmation")

    args = p.parse_args(argv)
    if args.cmd == "workflow-list":
        wfs = list_workflows()
        lines = [
            f"{w['id']} — {w['title']} (角色: {', '.join(r['key'] for r in w['roles'])})"
            for w in wfs
        ]
        return {"workflows": wfs, "brief": "\n".join(lines)}
    if args.cmd == "mcp-config":
        from mcp_server import build_mcp_config
        return build_mcp_config(args.station or "")
    if args.cmd == "mcp-install":
        from mcp_server import install_mcp_config
        return install_mcp_config(
            args.station or "",
            client=args.client,
            config_path=args.config_path,
            apply=bool(args.apply),
        )
    if not args.station or not str(args.station).strip():
        raise ValueError("station directory required (--station or SYNAPSE_STATION_DIR)")
    root = Path(args.station)
    if args.cmd == "mcp-server":
        from mcp_server import serve_stdio
        return {"_mcp_served": True, "exit_code": serve_stdio(root)}

    if args.cmd in ("list", "status", "resume", "discuss", "subtasks"):
        with Station(root, object(), inspect_only=True) as st:
            tasks = _load_tasks(st.reader)
            if args.cmd == "list":
                if not args.include_archived:
                    tasks = [t for t in tasks if not t.get("archived")]
                if args.project is not None:
                    tasks = [t for t in tasks if t["project"] == args.project]
                if args.state is not None:
                    tasks = [t for t in tasks if t["state"] == args.state]
                return dict(
                    station_id=st.registry.identity,
                    agents=st.registry.candidates(),
                    count=len(tasks),
                    tasks=[{k: t[k] for k in ("id", "project", "title", "coordinator", "state", "progress", "next_step")} for t in tasks],
                )
            if args.cmd == "status":
                hit = _resolve_by_id(tasks, args.task_id)
                ev_check = revalidate_evidence(hit, allowed_roots=[st.root])
                return dict(
                    station_id=st.registry.identity,
                    task=hit,
                    evidence_check=ev_check,
                    brief=_brief(hit, ev_check),
                )
            if args.cmd == "discuss":
                hit = _resolve_by_id(tasks, args.task_id)
                disc = hit.get("discussion") or []
                lines = [f"[{hit['id'][:8]}] {hit['title']} | 讨论 {len(disc)} 条 | 计划状态: {hit.get('plan_status', 'none')}"]
                for d in disc:
                    lines.append(f"  R{d.get('round', '?')} {d.get('actor', '')} ({d.get('stance', '')}): {d.get('content', '')}")
                return dict(
                    station_id=st.registry.identity,
                    task_id=hit["id"],
                    title=hit["title"],
                    plan_status=hit.get("plan_status", "none"),
                    discussion=disc,
                    brief="\n".join(lines),
                )
            if args.cmd == "subtasks":
                parent = _resolve_by_id(tasks, args.parent_id)
                children = [t for t in reversed(tasks) if t.get("parent_id") == parent["id"]]
                lines = [
                    f"[{parent['id'][:8]}] {parent['title']} | 计划状态: {parent.get('plan_status', 'none')} | 子任务 {len(children)} 项"
                ]
                for c in children:
                    lines.append("  " + _brief(c))
                return dict(
                    station_id=st.registry.identity,
                    parent_id=parent["id"],
                    parent_title=parent["title"],
                    plan_status=parent.get("plan_status", "none"),
                    plan_sha256=parent.get("plan_sha256"),
                    count=len(children),
                    subtasks=[{
                        k: c.get(k)
                        for k in ("id", "plan_key", "title", "coordinator", "state", "progress", "depends_on", "next_step")
                    } for c in children],
                    brief="\n".join(lines),
                )
            hits = _match_tasks(tasks, args.query, project=args.project)
            if len(hits) == 1:
                return dict(matched=True, station_id=st.registry.identity, task=hits[0], brief=_brief(hits[0]))
            return dict(
                matched=False,
                station_id=st.registry.identity,
                state="needs_clarification" if hits else "not_found",
                candidates=[{k: t[k] for k in ("id", "project", "title", "coordinator", "state", "progress")} for t in hits],
            )

    if args.cmd == "workflow-apply":
        role_map = {}
        for item in args.role or []:
            if "=" not in item:
                raise ValueError(f"invalid --role format (expected ROLE=AGENT): {item!r}")
            rk, av = item.split("=", 1)
            rk = rk.strip()
            av = av.strip()
            if not rk or not av:
                raise ValueError(f"invalid --role entry: {item!r}")
            if rk in role_map:
                raise ValueError(f"duplicate --role key: {rk!r}")
            role_map[rk] = av
        if args.dry_run:
            with Station(root, object(), inspect_only=True) as st:
                tasks = _load_tasks(st.reader)
                hit = _resolve_by_id(tasks, args.task_id)
                assert_workflow_target_eligible(hit)
                goal = args.goal if (isinstance(args.goal, str) and args.goal.strip()) else hit["title"]
                plan = render_workflow_plan(
                    args.template,
                    goal=goal,
                    role_map=role_map,
                    active_members=set(st.registry.candidates()),
                    max_concurrent=args.max_concurrent,
                )
                return dict(
                    action="workflow-apply",
                    dry_run=True,
                    station_id=st.registry.identity,
                    task_id=hit["id"],
                    template=args.template,
                    plan=plan,
                    brief=f"[dry-run] {args.template} -> {hit['id'][:8]} ({len(plan['subtasks'])} subtasks)",
                )
        key = object()
        with Station(root, key, skip_reset=True) as st:
            tasks = _load_tasks(st.relay.db)
            hit = _resolve_by_id(tasks, args.task_id)
            assert_workflow_target_eligible(hit)
            goal = args.goal if (isinstance(args.goal, str) and args.goal.strip()) else hit["title"]
            plan = render_workflow_plan(
                args.template,
                goal=goal,
                role_map=role_map,
                active_members=set(st.registry.candidates()),
                max_concurrent=args.max_concurrent,
            )
            updated = st.relay.set_plan(hit["id"], plan)
            return dict(
                action="workflow-apply",
                dry_run=False,
                station_id=st.registry.identity,
                task_id=updated["id"],
                template=args.template,
                plan_status=updated.get("plan_status"),
                plan_sha256=updated.get("plan_sha256"),
                plan=updated.get("plan"),
                brief=f"[{updated['id'][:8]}] 已套用模板 {args.template} -> 草案待人工批准 ({len(plan['subtasks'])} 步)",
            )

    if args.cmd == "health":
        with Station(root, object(), inspect_only=True) as st:
            report = station_health_check(st, verify_backups=not args.skip_backups)
            b = report["backups"]
            ls = report["ledger_stats"]
            status_tag = "健康" if report["ok"] else "异常"
            brief = (
                f"[{status_tag}] SQLite={'ok' if report['sqlite_integrity'] else 'FAIL'} | "
                f"任务 {ls['total_tasks']} (归档 {ls['archived_tasks']}) | "
                f"证据异常 {len(report['broken_evidence_tasks'])} | "
                f"备份 {b['healthy']}/{b['checked']} 正常"
            )
            return dict(report, brief=brief)

    if args.cmd == "audit-export":
        with Station(root, object(), inspect_only=True) as st:
            include_archived = not args.exclude_archived
            if args.save:
                res = export_audit_bundle(st, fmt=args.format, task_id=args.task, include_archived=include_archived)
                return dict(
                    action="audit-export",
                    saved=True,
                    station_id=st.registry.identity,
                    **res,
                    brief=f"已导出审计报告 ({res['format']}): {res['path']} (sha256:{res['sha256'][:12]})",
                )
            report = build_audit_report(st, task_id=args.task, include_archived=include_archived)
            if args.format == "markdown":
                md = render_audit_markdown(report)
                return dict(
                    action="audit-export",
                    saved=False,
                    format="markdown",
                    station_id=st.registry.identity,
                    summary=report["summary"],
                    markdown=md,
                    brief=md,
                )
            return dict(
                action="audit-export",
                saved=False,
                format="json",
                station_id=st.registry.identity,
                report=report,
                brief=f"[audit-json] 任务 {report['summary']['total_tasks']} · 已验产物 {report['summary']['verified_artifacts']} · 证据异常 {report['summary']['evidence_issues']}",
            )

    if args.cmd == "compact":
        if not args.confirm:
            raise PermissionError("explicit --confirm required for ledger compaction")
        import sqlite3
        from contextlib import closing
        key = object()
        with Station(root, key, skip_reset=True) as st:
            lock_db = st.root / "data/lock.sqlite"
            with closing(sqlite3.connect(lock_db, timeout=0)) as lk:
                try:
                    lk.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    raise RuntimeError("station is currently open in another process; run compact from Studio or close it first") from exc
                try:
                    res = compact_station_ledger(st, user_key=key)
                finally:
                    if lk.in_transaction:
                        lk.rollback()
            return dict(
                action="compact",
                **res,
                brief=f"[compact] 任务 {res['task_count']} | {res['before_bytes']}B -> {res['after_bytes']}B (释放 {res['saved_bytes']}B) | integrity={'ok' if res['integrity_ok'] else 'FAIL'}",
            )

    key = object()
    with Station(root, key) as st:
        if args.cmd == "handoff":
            updated = st.relay.change(args.task_id, args.actor, "handoff", target=args.target, reason=args.reason)
            return dict(action="handoff", station_id=st.registry.identity, task=updated, brief=_brief(updated))
        if not args.confirm:
            raise PermissionError("explicit --confirm required for recovery")
        updated = st.relay.change(args.task_id, None, "recover", target=args.target, reason=args.reason, user_key=key)
        return dict(action="recover", station_id=st.registry.identity, task=updated, brief=_brief(updated))


def main(argv=None):
    try:
        out = run_cli(argv)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    if isinstance(out, dict) and out.get("_mcp_served"):
        return int(out.get("exit_code", 0))
    if "--brief" in (sys.argv[1:] if argv is None else argv):
        if "brief" in out:
            print(out["brief"])
        elif "tasks" in out:
            for t in out["tasks"]:
                print(_brief(t))
        else:
            print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
