"""Cross-entry relay CLI for any Agent: inspect, resume, handoff, and recover tasks cleanly."""
import argparse
import json
import os
import re
import sys
from pathlib import Path

from audit import build_audit_report, compact_station_ledger, export_audit_bundle, render_audit_markdown, station_health_check
from context_pack import build_takeover_brief, load_spec_context
from evidence import revalidate_evidence
from relay import CONTINUE, normalized
from roundtable import run_roundtable, validate_plan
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

    p_create = sub.add_parser("create", help="Create a new task with optional station-internal spec document")
    p_create.add_argument("--project", required=True)
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--assignee", required=True, help="Initial coordinator (must be active member)")
    p_create.add_argument("--spec", default=None, help="Optional UTF-8 spec file path inside the station directory")
    p_create.add_argument("--next-step", default="", help="Optional initial next step")

    p_plan_set = sub.add_parser("plan-set", help="Set a custom draft DAG plan from a JSON file")
    p_plan_set.add_argument("task_id")
    p_plan_set.add_argument("--plan-file", required=True, help="Path to JSON file describing custom subtasks DAG")
    p_plan_set.add_argument("--dry-run", action="store_true", help="Validate plan without modifying ledger")

    p_rt = sub.add_parser("roundtable", help="Run multi-agent roundtable discussion and materialize converged draft plan")
    p_rt.add_argument("task_id")
    p_rt.add_argument("--participants", required=True, help="Comma-separated active agent names")
    p_rt.add_argument("--max-rounds", type=int, default=3, help="Maximum discussion rounds (1..6)")
    p_rt.add_argument("--script", default=None, help="Optional JSON file of scripted turns for hybrid/automated runs")

    p_brief = sub.add_parser("brief", help="Build a complete read-only takeover brief (spec, discussion, subtasks, evidence)")
    p_brief.add_argument("task_id")

    p_takeover = sub.add_parser("takeover", help="Hot-takeover a task (coexists with live Studio) and emit full takeover brief")
    p_takeover.add_argument("task_id")
    p_takeover.add_argument("--to", dest="target", required=True, help="New coordinator (active member)")
    p_takeover.add_argument("--reason", required=True, help="Takeover reason")
    p_takeover.add_argument("--from", dest="actor", default=None, help="Current coordinator for handoff (omit with --confirm for recovery)")
    p_takeover.add_argument("--confirm", action="store_true", help="Explicit human confirmation when taking over without --from")

    p_wt_list = sub.add_parser("worktree-list", help="List Git worktrees for a repository (read-only)")
    p_wt_list.add_argument("--repo", required=True, help="Target Git repository directory")
    p_wt_list.add_argument("--managed-only", action="store_true", help="Show only synapse/* managed worktrees")

    p_wt_create = sub.add_parser("worktree-create", help="Create an isolated Git worktree for a DAG subtask")
    p_wt_create.add_argument("--repo", required=True, help="Target Git repository directory")
    p_wt_create.add_argument("--task", required=True, help="Parent task ID/token")
    p_wt_create.add_argument("--subtask", required=True, help="Subtask ID/token")
    p_wt_create.add_argument("--base", default="HEAD", help="Base Git ref (default HEAD)")
    p_wt_create.add_argument("--autonomy", choices=("L1", "L2", "L3"), default="L2",
                             help="Autonomy level (L1 read-only forbids creating writable worktree)")

    p_wt_arch = sub.add_parser("worktree-archive-remove", help="Archive dirty/unmerged worktree to verified .patch (preserves tree unless --confirm-remove on clean tree)")
    p_wt_arch.add_argument("--repo", required=True, help="Target Git repository directory")
    p_wt_arch.add_argument("--task", required=True, help="Parent task ID/token")
    p_wt_arch.add_argument("--subtask", required=True, help="Subtask ID/token")
    p_wt_arch.add_argument("--archive-dir", required=True, help="Directory to store verified .patch and .sha256")
    p_wt_arch.add_argument("--base", default="HEAD", help="Base Git ref (default HEAD)")
    p_wt_arch.add_argument("--confirm-remove", action="store_true", help="Explicit human confirmation to remove a clean worktree (never forces)")
    p_wt_arch.add_argument("--delete-branch", action="store_true", help="Delete subtask branch after removing worktree")

    p_st_ev = sub.add_parser("stream-events", help="Read unified JSONL discussion stream events for a task (read-only)")
    p_st_ev.add_argument("task_id")
    p_st_ev.add_argument("--limit", type=int, default=200)

    p_st_app = sub.add_parser("stream-append", help="Append one event to the task JSONL discussion stream")
    p_st_app.add_argument("task_id")
    p_st_app.add_argument("--agent", required=True)
    p_st_app.add_argument("--kind", required=True, choices=("message", "dispatch", "gate", "diff_card", "need_input"))
    p_st_app.add_argument("--status", required=True, choices=("queued", "running", "done", "failed", "waiting_approval"))
    p_st_app.add_argument("--title", required=True)
    p_st_app.add_argument("--summary", default="")
    p_st_app.add_argument("--gate-result", default=None)

    p_wt_merge = sub.add_parser("worktree-merge", help="Safely merge a subtask worktree branch with --no-ff (auto-abort on conflict)")
    p_wt_merge.add_argument("--repo", required=True, help="Target Git repository directory")
    p_wt_merge.add_argument("--task", required=True, help="Parent task ID/token")
    p_wt_merge.add_argument("--subtask", required=True, help="Subtask ID/token")
    p_wt_merge.add_argument("--target", default=None, help="Target branch (defaults to current base branch)")
    p_wt_merge.add_argument("--message", default=None, help="Custom merge commit message")
    p_wt_merge.add_argument("--cleanup", action="store_true", help="Remove worktree and merged branch after clean merge")

    p_wt_rm = sub.add_parser("worktree-remove", help="Remove a managed subtask Git worktree")
    p_wt_rm.add_argument("--repo", required=True, help="Target Git repository directory")
    p_wt_rm.add_argument("--task", required=True, help="Parent task ID/token")
    p_wt_rm.add_argument("--subtask", required=True, help="Subtask ID/token")
    p_wt_rm.add_argument("--delete-branch", action="store_true", help="Delete subtask branch after removing worktree")
    p_wt_rm.add_argument("--force", action="store_true", help="Force removal even with uncommitted changes")

    args = p.parse_args(argv)
    if args.cmd == "worktree-list":
        from worktree import list_worktrees
        wts = list_worktrees(args.repo, managed_only=bool(args.managed_only))
        lines = [f"{w.get('branch', '(detached)')} -> {w.get('path', '')}" for w in wts]
        return {"action": "worktree-list", "count": len(wts), "worktrees": wts, "brief": "\n".join(lines) or "(none)"}
    if args.cmd == "worktree-create":
        from stream_ledger import create_worktree_with_autonomy
        res = create_worktree_with_autonomy(
            args.repo,
            args.task,
            args.subtask,
            autonomy=args.autonomy,
            base_ref=args.base,
        )
        return {"action": "worktree-create", **res, "brief": f"[{res['status']} {res['autonomy']}] {res['branch']} -> {res['worktree_path']}"}
    if args.cmd == "worktree-archive-remove":
        from stream_ledger import archive_remove_worktree
        res = archive_remove_worktree(
            args.repo,
            args.task,
            args.subtask,
            archive_dir=args.archive_dir,
            base_ref=args.base,
            confirm_remove=bool(args.confirm_remove),
            delete_branch=bool(args.delete_branch),
        )
        return {"action": "worktree-archive-remove", **res, "brief": f"[{res['status']}] {res['branch']} patch={res['patch_path'] or '(clean)'}"}
    if args.cmd == "worktree-merge":
        from worktree import integrate_subtask_worktree
        res = integrate_subtask_worktree(
            args.repo,
            args.task,
            args.subtask,
            target_branch=args.target,
            commit_message=args.message,
            cleanup=bool(args.cleanup),
        )
        if res.get("status") == "conflict":
            res["action"] = "worktree-merge"
            res["brief"] = f"[conflict] {res['branch']} -> {res['target_branch']} (aborted={res['aborted']}, files={','.join(res['conflicted_files'])})"
            return res
        return {
            "action": "worktree-merge",
            **res,
            "brief": f"[merged] {res['branch']} -> {res['target_branch']} ({res['merge_commit'][:12]})",
        }
    if args.cmd == "worktree-remove":
        from worktree import remove_subtask_worktree
        res = remove_subtask_worktree(
            args.repo,
            args.task,
            args.subtask,
            delete_branch=bool(args.delete_branch),
            force=bool(args.force),
        )
        return {"action": "worktree-remove", **res, "brief": f"[removed] {res['branch']} ({res['worktree_path']})"}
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
    if args.cmd == "stream-events":
        from stream_ledger import read_events, stream_dir_for_station
        res = read_events(stream_dir_for_station(root), args.task_id, limit=args.limit)
        return {"action": "stream-events", **res, "brief": f"[{res['task_id']}] {len(res['events'])} events (corrupt={res['corrupt_lines']})"}
    if args.cmd == "stream-append":
        from stream_ledger import append_event, stream_dir_for_station
        ev = append_event(
            stream_dir_for_station(root),
            task_id=args.task_id,
            agent=args.agent,
            kind=args.kind,
            status=args.status,
            title=args.title,
            summary=args.summary,
            gate_result=args.gate_result,
        )
        return {"action": "stream-append", "event": ev, "brief": f"[{ev['task_id']}] {ev['agent']}/{ev['kind']} {ev['status']}"}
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

    if args.cmd == "brief":
        with Station(root, object(), inspect_only=True) as st:
            tasks = _load_tasks(st.reader)
            hit = _resolve_by_id(tasks, args.task_id)
            tb = build_takeover_brief(st, hit, tasks)
            return dict(action="brief", **tb, brief=tb["brief_markdown"])

    if args.cmd == "create":
        key = object()
        with Station(root, key, skip_reset=True) as st:
            spec_path = None
            spec_sha = None
            if args.spec:
                loaded = load_spec_context(st.root, args.spec)
                spec_path = loaded["spec_path"]
                spec_sha = loaded["spec_sha256"]
            task = st.relay.submit(
                args.assignee,
                args.project,
                args.title,
                spec_path=spec_path,
                spec_sha256=spec_sha,
                next_step=args.next_step,
            )
            return dict(
                action="create",
                station_id=st.registry.identity,
                task=task,
                brief=_brief(task),
            )

    if args.cmd == "plan-set":
        raw_plan = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
        if args.dry_run:
            with Station(root, object(), inspect_only=True) as st:
                tasks = _load_tasks(st.reader)
                hit = _resolve_by_id(tasks, args.task_id)
                assert_workflow_target_eligible(hit)
                norm = validate_plan(raw_plan, active_members=set(st.registry.candidates()))
                return dict(
                    action="plan-set",
                    dry_run=True,
                    station_id=st.registry.identity,
                    task_id=hit["id"],
                    plan=norm,
                    brief=f"[dry-run] 自定义计划校验通过 -> {hit['id'][:8]} ({len(norm['subtasks'])} 步)",
                )
        key = object()
        with Station(root, key, skip_reset=True) as st:
            tasks = _load_tasks(st.relay.db)
            hit = _resolve_by_id(tasks, args.task_id)
            assert_workflow_target_eligible(hit)
            updated = st.relay.set_plan(hit["id"], raw_plan, status="draft")
            return dict(
                action="plan-set",
                dry_run=False,
                station_id=st.registry.identity,
                task_id=updated["id"],
                plan_status=updated.get("plan_status"),
                plan_sha256=updated.get("plan_sha256"),
                plan=updated.get("plan"),
                brief=f"[{updated['id'][:8]}] 已写入自定义草案计划待人工批准 ({len(updated['plan']['subtasks'])} 步)",
            )

    if args.cmd == "roundtable":
        participants = [x.strip() for x in str(args.participants).split(",") if x.strip()]
        script_turns = None
        if args.script:
            script_turns = json.loads(Path(args.script).read_text(encoding="utf-8"))
            if not isinstance(script_turns, list):
                raise ValueError("--script JSON must be a list of turn objects")
        key = object()
        with Station(root, key, skip_reset=True) as st:
            tasks = _load_tasks(st.relay.db)
            hit = _resolve_by_id(tasks, args.task_id)
            cursor = {"idx": 0}

            def _turn_fn(task, history, round_num, actor, ctx):
                if script_turns is not None:
                    while cursor["idx"] < len(script_turns):
                        item = script_turns[cursor["idx"]]
                        cursor["idx"] += 1
                        if not isinstance(item, dict):
                            raise ValueError("each script turn must be an object")
                        if item.get("actor") and item["actor"] != actor:
                            continue
                        if item.get("stance") not in ("propose", "critique", "revise", "approve"):
                            raise ValueError(f"script turn for {actor} missing valid stance")
                        if not isinstance(item.get("content"), str) or not item["content"].strip():
                            raise ValueError(f"script turn for {actor} missing non-empty content")
                        return item
                    raise RuntimeError(f"roundtable interrupted: script exhausted before round {round_num} turn for {actor}")
                adapter = st.dispatcher.resolve(actor)
                from adapters import CLI, Mock
                if isinstance(adapter, Mock):
                    stance = "propose" if round_num == 1 else "approve"
                    return {"stance": stance, "content": f"R{round_num} {actor}（mock）：针对「{task['title']}」给出方案与评审意见。"}
                if isinstance(adapter, CLI):
                    env_payload = st.dispatcher.enrich_envelope(task.copy())
                    env_payload["coordinator"] = actor
                    env_payload["roundtable_round"] = round_num
                    env_payload["discussion_excerpt"] = ctx
                    env_payload["next_step"] = f"圆桌第 {round_num} 轮：请以 {actor} 身份输出方案建议、评审意见或同意结论"
                    res = adapter.send(env_payload)
                    if not isinstance(res, dict) or res.get("status") != "completed":
                        reason = (res.get("auto_result") or {}).get("done") if isinstance(res, dict) else str(res)
                        raise RuntimeError(
                            f"roundtable interrupted: CLI adapter failed for {actor} "
                            f"(status={res.get('status') if isinstance(res, dict) else 'invalid'}): {reason or 'no detail'}"
                        )
                    ar = res.get("auto_result")
                    if not isinstance(ar, dict):
                        raise RuntimeError(f"roundtable interrupted: CLI adapter returned unexpected payload for {actor}")
                    if ar.get("outcome") == "failed":
                        raise RuntimeError(
                            f"roundtable interrupted: CLI adapter reported outcome=failed for {actor}: {ar.get('done', '')}"
                        )
                    stance = ar.get("stance")
                    if stance not in ("propose", "critique", "revise", "approve"):
                        raise RuntimeError(f"roundtable interrupted: CLI adapter for {actor} missing valid stance (got {stance!r})")
                    raw_content = ar.get("content") if isinstance(ar.get("content"), str) and ar.get("content").strip() else ar.get("done")
                    if not isinstance(raw_content, str) or not raw_content.strip():
                        raise RuntimeError(f"roundtable interrupted: CLI adapter for {actor} returned empty content")
                    out_turn = {"stance": stance, "content": raw_content.strip()}
                    if "plan" in ar and ar["plan"] is not None:
                        if not isinstance(ar["plan"], dict):
                            raise RuntimeError(f"roundtable interrupted: CLI adapter for {actor} returned invalid plan")
                        out_turn["plan"] = ar["plan"]
                    return out_turn
                raise ValueError(f"member {actor!r} uses non-automated adapter; pass --script or use MCP append_discussion")

            res = run_roundtable(hit["id"], participants, _turn_fn, st.relay, max_rounds=args.max_rounds)
            after = st.relay.resume(resume_id=hit["id"])
            brief = (
                f"[{hit['id'][:8]}] 圆桌完成 {res['rounds_completed']} 轮 | "
                f"收敛: {res['converged']} ({res['converged_by'] or 'none'}) | "
                f"计划状态: {after.get('plan_status', 'none')}"
            )
            return dict(
                action="roundtable",
                station_id=st.registry.identity,
                task_id=hit["id"],
                plan_status=after.get("plan_status", "none"),
                plan_sha256=after.get("plan_sha256"),
                **res,
                brief=brief,
            )

    if args.cmd == "takeover":
        key = object()
        with Station(root, key, skip_reset=True) as st:
            tasks = _load_tasks(st.relay.db)
            hit = _resolve_by_id(tasks, args.task_id)
            if hit.get("state") == "running" or hit.get("active_dispatch"):
                raise RuntimeError("task is actively running or has an active dispatch; pause it before takeover")
            if args.actor:
                updated = st.relay.change(hit["id"], args.actor, "handoff", target=args.target, reason=args.reason)
            else:
                if not args.confirm:
                    raise PermissionError("explicit --confirm required for takeover without --from")
                updated = st.relay.change(hit["id"], None, "recover", target=args.target, reason=args.reason, user_key=key)
            all_tasks = _load_tasks(st.relay.db)
            tb = build_takeover_brief(st, updated, all_tasks)
            return dict(
                action="takeover",
                station_id=st.registry.identity,
                task=updated,
                takeover_brief=tb,
                brief=tb["brief_markdown"],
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
