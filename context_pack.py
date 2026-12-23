"""Rich task context loader, complete takeover brief builder, and provider failover policy (v1.2.4)."""
import hashlib
import os
import re
import stat
from pathlib import Path

from evidence import resolve_safe_file, revalidate_evidence, verify_open_fd_within_roots
from roundtable import sanitize_peer_content

MAX_SPEC_RAW_BYTES = 65536
MAX_SPEC_EXCERPT_BYTES = 8192

FAILOVER_ERROR_PATTERNS = re.compile(
    r"(?:"
    r"\b429\b|\b503\b|"
    r"rate[\s_-]*limit|too many requests|insufficient[\s_-]*quota|quota[\s_-]*exceeded|"
    r"overloaded|service unavailable|timed?\s*out|connection\s+(?:reset|refused)|"
    r"额度|限流|配额|超时"
    r")",
    re.IGNORECASE,
)


def load_spec_context(station_root: Path, spec_path: str, *, max_bytes: int = MAX_SPEC_EXCERPT_BYTES) -> dict:
    """Safely resolve and read a station-internal specification file (rejects links/junctions/traversal/oversized/binary)."""
    if not isinstance(spec_path, str) or not spec_path.strip():
        raise ValueError("spec_path must be a non-empty string")
    root = Path(station_root).resolve()
    raw_in = spec_path.strip()
    candidate = Path(raw_in)
    if not candidate.is_absolute():
        candidate = root / raw_in
    resolved = resolve_safe_file(str(candidate), [root])
    rel_posix = resolved.relative_to(root).as_posix()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(resolved), flags)
    try:
        verify_open_fd_within_roots(fd, [root], expected_path=resolved)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("spec file must be a regular local file")
        if getattr(st, "st_nlink", 1) > 1:
            raise ValueError("spec file cannot be a hardlink")
        if st.st_size > MAX_SPEC_RAW_BYTES:
            raise ValueError(f"spec file exceeds {MAX_SPEC_RAW_BYTES} bytes limit")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read(MAX_SPEC_RAW_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if not raw_bytes:
        raise ValueError("spec file is empty")
    if len(raw_bytes) > MAX_SPEC_RAW_BYTES:
        raise ValueError(f"spec file exceeds {MAX_SPEC_RAW_BYTES} bytes limit")
    if b"\x00" in raw_bytes:
        raise ValueError("spec file must be UTF-8 text, not binary")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("spec file must be valid UTF-8 text") from exc
    excerpt = sanitize_peer_content(text, max_bytes=max_bytes)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return {
        "spec_path": rel_posix,
        "spec_sha256": digest,
        "bytes": len(raw_bytes),
        "excerpt": excerpt,
    }


def validate_fallback_pools(raw) -> dict[str, list[str]]:
    """Validate optional fallback_pools mapping {agent_name: [backup_agent_1, ...]}."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("fallback_pools must be an object mapping agent names to backup lists")
    cleaned: dict[str, list[str]] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("fallback_pools keys must be non-empty agent names")
        k = key.strip()
        if not isinstance(val, list) or any(not isinstance(x, str) or not x.strip() for x in val):
            raise ValueError(f"fallback_pools[{k!r}] must be a list of non-empty agent names")
        seen = {k}
        pool = []
        for item in val:
            name = item.strip()
            if name not in seen:
                seen.add(name)
                pool.append(name)
        if pool:
            cleaned[k] = pool
    return cleaned


def is_failover_eligible(
    error_text: str,
    *,
    status: str | None = None,
    test_receipt: dict | None = None,
    process_tree_terminated: bool | None = None,
) -> bool:
    """Return True only for transient provider outages/rate-limits/quotas/timeouts (never test, schema, or unverified process-tree failures)."""
    if process_tree_terminated is False:
        return False
    if status in ("invalid_output", "cancelled"):
        return False
    if isinstance(test_receipt, dict) and test_receipt.get("exit_code", 0) != 0:
        return False
    if status == "timeout":
        return True
    return bool(FAILOVER_ERROR_PATTERNS.search(str(error_text or "")))


def select_fallback_agent(
    current_actor: str,
    tried_actors: set[str],
    fallback_pools: dict[str, list[str]],
    active_members,
    *,
    original_actor: str | None = None,
) -> str | None:
    """Pick the first active backup agent in the pool that has not already been tried for this task."""
    if not fallback_pools or not current_actor:
        return None
    candidates = list(fallback_pools.get(current_actor, ()))
    if original_actor and original_actor != current_actor:
        for item in fallback_pools.get(original_actor, ()):
            if item not in candidates:
                candidates.append(item)
    for candidate in candidates:
        if candidate != current_actor and candidate not in tried_actors and candidate in active_members:
            return candidate
    return None


def build_takeover_brief(station, task: dict, all_tasks: list[dict]) -> dict:
    """Build a complete, self-contained handoff/takeover context package for any Agent."""
    spec_info = None
    spec_path = task.get("spec_path")
    if spec_path:
        expected_sha = task.get("spec_sha256")
        try:
            loaded = load_spec_context(station.root, spec_path)
            integrity = "verified" if (not expected_sha or loaded["spec_sha256"] == expected_sha) else "tampered"
            spec_info = dict(
                loaded,
                expected_sha256=expected_sha,
                integrity=integrity,
                excerpt=loaded["excerpt"] if integrity == "verified" else "",
            )
        except Exception as exc:
            spec_info = {
                "spec_path": spec_path,
                "expected_sha256": expected_sha,
                "integrity": "missing_or_invalid",
                "error": str(exc),
                "excerpt": "",
            }

    disc = task.get("discussion") or []
    recent_disc = [
        {
            "round": d.get("round"),
            "actor": d.get("actor"),
            "stance": d.get("stance"),
            "content": d.get("content", ""),
        }
        for d in disc[-8:]
    ]

    parent_id = task.get("parent_id")
    if parent_id:
        related_children = [t for t in all_tasks if t.get("parent_id") == parent_id]
        parent_task = next((t for t in all_tasks if t["id"] == parent_id), None)
    else:
        related_children = [t for t in all_tasks if t.get("parent_id") == task["id"]]
        parent_task = None

    subtasks_summary = [
        {
            "id": c["id"],
            "plan_key": c.get("plan_key"),
            "title": c["title"],
            "coordinator": c["coordinator"],
            "state": c["state"],
            "progress": c["progress"],
            "done": c.get("done", ""),
            "next_step": c.get("next_step", ""),
            "failover_count": len(c.get("failover_history") or []),
            "artifacts": [a.get("path") for a in (c.get("evidence") or {}).get("artifacts", [])],
        }
        for c in related_children
    ]

    try:
        ev_check = revalidate_evidence(task, allowed_roots=[station.root])
    except Exception as exc:
        ev_check = {"ok": False, "artifacts": [], "test_receipt": None, "issues": [f"evidence check error: {exc}"]}
    failovers = list(task.get("failover_history") or [])
    coord_hist = list(task.get("coordinator_history") or [])

    lines = [
        f"# 接手简报 · [{task['id'][:8]}] {task['project']} · {task['title']}",
        f"- **当前协调者**：{task['coordinator']} | **状态**：{task['state']} ({task['progress']}%) | **计划状态**：{task.get('plan_status', 'none')}",
        f"- **已完成**：{task.get('done') or '无'}",
        f"- **下一步**：{task.get('next_step') or '无'}",
    ]
    if parent_task:
        lines.append(f"- **所属父任务**：[{parent_task['id'][:8]}] {parent_task['title']} ({parent_task.get('plan_status', 'none')})")
    if spec_info:
        lines.append(f"- **需求文档**：`{spec_info['spec_path']}`（校验：{spec_info['integrity']}）")
        if spec_info.get("excerpt"):
            lines.append("\n## 需求文档摘要\n" + spec_info["excerpt"])
    if recent_disc:
        lines.append(f"\n## 圆桌讨论记录（共 {len(disc)} 条，展示最近 {len(recent_disc)} 条）")
        for d in recent_disc:
            lines.append(f"- R{d['round']} **{d['actor']}** ({d['stance']}): {d['content']}")
    if subtasks_summary:
        lines.append(f"\n## 相关子任务（{len(subtasks_summary)} 项）")
        for s in subtasks_summary:
            extra = f" | 故障切换 {s['failover_count']} 次" if s["failover_count"] else ""
            lines.append(f"- [{s['id'][:8]}] {s['plan_key'] or '-'} · {s['title']} | {s['coordinator']} | {s['state']} ({s['progress']}%){extra}")
    if failovers:
        lines.append(f"\n## 自动切换记录（{len(failovers)} 次）")
        for f in failovers[-5:]:
            lines.append(f"- {f.get('from')} -> {f.get('to')}：{f.get('reason', '')}")
    if not ev_check.get("ok"):
        lines.append("\n## 证据校验告警\n- " + "\n- ".join(ev_check.get("issues", [])))

    return {
        "station_id": station.registry.identity,
        "task_id": task["id"],
        "project": task["project"],
        "title": task["title"],
        "coordinator": task["coordinator"],
        "state": task["state"],
        "progress": task["progress"],
        "done": task.get("done", ""),
        "next_step": task.get("next_step", ""),
        "plan_status": task.get("plan_status", "none"),
        "spec": spec_info,
        "discussion_count": len(disc),
        "discussion_recent": recent_disc,
        "subtasks": subtasks_summary,
        "evidence_check": ev_check,
        "failover_history": failovers,
        "coordinator_history": coord_hist,
        "brief_markdown": "\n".join(lines),
    }
