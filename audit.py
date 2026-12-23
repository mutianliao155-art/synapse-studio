"""Read-only audit timeline, evidence-chain export, station health/backup self-check, and human-confirmed ledger compaction."""
import hashlib
import json
import os
import re
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from evidence import revalidate_evidence
from station import PersistentRegistry, _open_readonly_db, check_paths, read, verify

AUDIT_SCHEMA_VERSION = 1
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _db_of(station):
    if station.relay is not None:
        return station.relay.db
    if hasattr(station, "reader") and station.reader is not None:
        return station.reader
    raise RuntimeError("station has no open database handle")


def _load_all_tasks(db) -> list[dict]:
    return [
        json.loads(row[0])
        for row in db.execute("SELECT body FROM relay_tasks ORDER BY rowid ASC").fetchall()
    ]


def _resolve_task_id(tasks: list[dict], task_id: str) -> dict:
    raw = str(task_id or "").strip().lower()
    if not raw:
        raise ValueError("task_id must be a non-empty string")
    hits = [t for t in tasks if t["id"].lower() == raw]
    if not hits:
        hits = [t for t in tasks if t["id"].lower().startswith(raw)]
    if not hits:
        raise KeyError(task_id)
    if len(hits) > 1:
        raise ValueError(f"ambiguous task id prefix: {task_id}")
    return hits[0]


def _clean_md(text) -> str:
    s = _CTRL_RE.sub("", str(text if text is not None else ""))
    return s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ").strip()


def _task_timeline(task: dict) -> list[dict]:
    events = []
    for h in task.get("coordinator_history") or []:
        events.append({
            "kind": "handoff",
            "time": h.get("time", ""),
            "actor": h.get("to", ""),
            "detail": f"{h.get('from', '')} -> {h.get('to', '')}: {h.get('reason', '')}",
        })
    for d in task.get("discussion") or []:
        events.append({
            "kind": "discussion",
            "time": d.get("time", ""),
            "actor": d.get("actor", ""),
            "round": d.get("round"),
            "stance": d.get("stance", ""),
            "detail": d.get("content", ""),
        })
    for idx, c in enumerate(task.get("checkpoints") or [], 1):
        events.append({
            "kind": "checkpoint",
            "time": c.get("time", ""),
            "actor": c.get("actor", ""),
            "seq": idx,
            "progress": c.get("progress"),
            "detail": c.get("done", ""),
            "next_step": c.get("next_step", ""),
        })
    ma = task.get("merge_audit")
    if isinstance(ma, dict):
        events.append({
            "kind": "merge_audit",
            "time": ma.get("verified_at", ""),
            "actor": "human",
            "has_verified_evidence": bool(ma.get("has_verified_evidence")),
            "verified_artifacts": ma.get("verified_artifacts", 0),
            "test_status": ma.get("test_status"),
            "override_reason": ma.get("override_reason", ""),
        })
    return events


def build_audit_report(station, *, task_id: str | None = None, include_archived: bool = True) -> dict:
    """Build a deterministic read-only audit & evidence-chain report without mutating the station."""
    if station.registry.closed:
        raise RuntimeError("closed station")
    db = _db_of(station)
    all_tasks = _load_all_tasks(db)

    if task_id is not None:
        target = _resolve_task_id(all_tasks, task_id)
        children = [t for t in all_tasks if t.get("parent_id") == target["id"]]
        selected = [target] + children
        scope = "task"
    else:
        selected = [t for t in all_tasks if include_archived or not t.get("archived")]
        scope = "station"

    by_state: dict[str, int] = {}
    pending_approval = 0
    verified_artifacts = 0
    evidence_issues = 0
    merged_with_override = 0
    audited_tasks = []

    for t in selected:
        st_name = t.get("state", "pending")
        by_state[st_name] = by_state.get(st_name, 0) + 1
        if not t.get("archived") and (st_name == "awaiting_user" or t.get("plan_status") == "converged"):
            pending_approval += 1

        ev_check = revalidate_evidence(t, allowed_roots=[station.root])
        v_arts = sum(1 for a in ev_check.get("artifacts", []) if a.get("status") == "verified")
        verified_artifacts += v_arts
        if not ev_check.get("ok"):
            evidence_issues += 1
        ma = t.get("merge_audit")
        if isinstance(ma, dict) and ma.get("override_reason"):
            merged_with_override += 1

        audited_tasks.append({
            "id": t["id"],
            "project": t.get("project", ""),
            "title": t.get("title", ""),
            "coordinator": t.get("coordinator", ""),
            "state": st_name,
            "progress": t.get("progress", 0),
            "archived": bool(t.get("archived", False)),
            "parent_id": t.get("parent_id"),
            "plan_key": t.get("plan_key"),
            "plan_status": t.get("plan_status", "none"),
            "plan_sha256": t.get("plan_sha256"),
            "active_dispatch": t.get("active_dispatch"),
            "done": t.get("done", ""),
            "next_step": t.get("next_step", ""),
            "timeline": _task_timeline(t),
            "evidence_check": ev_check,
            "merge_audit": ma,
        })

    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "generated_at": _utc_now(),
        "scope": scope,
        "target_task_id": selected[0]["id"] if (scope == "task" and selected) else None,
        "station": {
            "id": station.registry.identity,
            "root": str(station.root),
            "agent_count": len(station.registry._items),
            "active_agents": list(station.registry.candidates()),
            "retired_agents": sorted(station.registry._retired),
        },
        "summary": {
            "total_tasks": len(audited_tasks),
            "by_state": by_state,
            "pending_approval": pending_approval,
            "verified_artifacts": verified_artifacts,
            "evidence_issues": evidence_issues,
            "merged_with_override": merged_with_override,
        },
        "tasks": audited_tasks,
    }


def render_audit_markdown(report: dict) -> str:
    """Render an audit report dictionary into a clean, self-contained Markdown document."""
    st = report["station"]
    sm = report["summary"]
    lines = [
        "# Synapse Studio 审计与证据链报告",
        "",
        f"- **生成时间 (UTC)**：{report['generated_at']}",
        f"- **工作站 ID**：`{st['id']}`",
        f"- **范围**：`{report['scope']}`" + (f" (`{report['target_task_id']}`)" if report.get("target_task_id") else ""),
        f"- **活跃成员**：{', '.join(_clean_md(a) for a in st['active_agents']) or '无'}",
        f"- **统计汇总**：任务 `{sm['total_tasks']}` · 待拍板 `{sm['pending_approval']}` · 已核验产物 `{sm['verified_artifacts']}` · 证据异常 `{sm['evidence_issues']}` · 人工豁免 `{sm['merged_with_override']}`",
        "",
    ]

    if not report["tasks"]:
        lines.append("_当前范围内无任务记录。_")
        return "\n".join(lines) + "\n"

    for t in report["tasks"]:
        lines.append(f"## [{t['id'][:8]}] {_clean_md(t['title'])}")
        lines.append("")
        lines.append(
            f"- **项目**：{_clean_md(t['project'])} | **协调者**：{_clean_md(t['coordinator'])} | "
            f"**状态**：`{t['state']}` ({t['progress']}%) | **归档**：`{t['archived']}`"
        )
        if t.get("parent_id"):
            lines.append(f"- **父任务**：`{t['parent_id'][:8]}` (plan_key: `{_clean_md(t.get('plan_key', ''))}`)")
        if t.get("plan_status") and t["plan_status"] != "none":
            sha = f" · sha256:`{t['plan_sha256'][:12]}`" if t.get("plan_sha256") else ""
            lines.append(f"- **拆单计划**：`{t['plan_status']}`{sha}")

        ev = t.get("evidence_check") or {}
        arts = ev.get("artifacts") or []
        tr = ev.get("test_receipt")
        lines.append(f"- **现场证据复核**：`{'PASS' if ev.get('ok') else 'ISSUE'}`")
        for a in arts:
            sha = f" sha256:`{a['sha256'][:16]}`" if a.get("sha256") else ""
            lines.append(f"  - 产物 `{_clean_md(a.get('path', ''))}` -> `{a.get('status', 'unknown')}`{sha}")
        if tr:
            lines.append(
                f"  - 测试回执 `{_clean_md(tr.get('command', ''))}` -> `{tr.get('status', 'unknown')}` "
                f"(exit={tr.get('exit_code')}, {tr.get('passed', 0)} passed / {tr.get('failed', 0)} failed)"
            )
        for iss in ev.get("issues") or []:
            lines.append(f"  - 异常：{_clean_md(iss)}")

        ma = t.get("merge_audit")
        if isinstance(ma, dict):
            override = f" · 豁免理由：{_clean_md(ma['override_reason'])}" if ma.get("override_reason") else ""
            lines.append(
                f"- **人工完成审计**：核验时间 `{ma.get('verified_at', '')}` · "
                f"已验产物 `{ma.get('verified_artifacts', 0)}` 项{override}"
            )

        tl = t.get("timeline") or []
        if tl:
            lines.append("- **时间线**：")
            for item in tl:
                kind = item.get("kind", "event")
                actor = _clean_md(item.get("actor", ""))
                when = f" [{item['time']}]" if item.get("time") else ""
                if kind == "discussion":
                    lines.append(
                        f"  - `discussion`{when} R{item.get('round')} ({item.get('stance', '')}) {actor}：{_clean_md(item.get('detail', ''))}"
                    )
                elif kind == "checkpoint":
                    lines.append(
                        f"  - `checkpoint`{when} {actor} ({item.get('progress')}%)：{_clean_md(item.get('detail', ''))}"
                    )
                elif kind == "handoff":
                    lines.append(f"  - `handoff`{when} {_clean_md(item.get('detail', ''))}")
                elif kind == "merge_audit":
                    lines.append(
                        f"  - `merge_audit`{when} human confirmed (verified_artifacts={item.get('verified_artifacts', 0)})"
                    )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _assert_safe_exports_dir(exports_dir: Path) -> None:
    if (
        not exports_dir.is_dir()
        or exports_dir.is_symlink()
        or getattr(exports_dir, "is_junction", lambda: False)()
        or exports_dir.resolve() != exports_dir
    ):
        raise ValueError("redirected or missing exports directory")


@contextmanager
def _pin_exports_dir(exports_dir: Path):
    """Bind the verified exports directory identity to the publish step (no TOCTOU).

    - Windows: opens a directory handle with FILE_FLAG_OPEN_REPARSE_POINT and
      FILE_SHARE_READ | FILE_SHARE_WRITE (omitting FILE_SHARE_DELETE), verifies
      the opened handle's attributes (directory, non-reparse) and final path,
      and holds the handle across publish so the OS kernel blocks any concurrent
      delete, rename, or junction swap on exports_dir.
    - POSIX: opens exports_dir with O_RDONLY | O_DIRECTORY | O_NOFOLLOW, verifies
      canonical identity, and yields dir_fd so os.replace(..., dst_dir_fd=dir_fd)
      publishes atomically into the verified inode rather than re-walking path.
    """
    if sys.platform == "win32":
        import ctypes
        import ctypes.wintypes as wt

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE,
        ]
        k32.CreateFileW.restype = wt.HANDLE
        k32.GetFileInformationByHandle.argtypes = [wt.HANDLE, wt.LPVOID]
        k32.GetFileInformationByHandle.restype = wt.BOOL
        k32.GetFinalPathNameByHandleW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
        k32.GetFinalPathNameByHandleW.restype = wt.DWORD
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL

        class _ByHandleFileInfo(ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", wt.DWORD),
                ("ftCreationTime", wt.FILETIME),
                ("ftLastAccessTime", wt.FILETIME),
                ("ftLastWriteTime", wt.FILETIME),
                ("dwVolumeSerialNumber", wt.DWORD),
                ("nFileSizeHigh", wt.DWORD),
                ("nFileSizeLow", wt.DWORD),
                ("nNumberOfLinks", wt.DWORD),
                ("nFileIndexHigh", wt.DWORD),
                ("nFileIndexLow", wt.DWORD),
            ]

        FILE_LIST_DIRECTORY = 0x0001
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        OPEN_EXISTING = 3
        FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
        FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
        FILE_ATTRIBUTE_DIRECTORY = 0x00000010
        FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
        INVALID_HANDLE_VALUE = wt.HANDLE(-1).value

        handle = k32.CreateFileW(
            str(exports_dir),
            FILE_LIST_DIRECTORY,
            FILE_SHARE_READ | FILE_SHARE_WRITE,  # intentionally omit FILE_SHARE_DELETE
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == INVALID_HANDLE_VALUE:
            raise ValueError("redirected or missing exports directory")
        try:
            info = _ByHandleFileInfo()
            if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise ValueError("unable to verify exports directory handle")
            attrs = info.dwFileAttributes
            if not (attrs & FILE_ATTRIBUTE_DIRECTORY) or (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("redirected or non-directory exports path")
            buf_size = 512
            while True:
                buf = ctypes.create_unicode_buffer(buf_size)
                n = k32.GetFinalPathNameByHandleW(handle, buf, buf_size, 0)
                if n == 0:
                    raise ValueError("unable to resolve exports directory handle path")
                if n < buf_size:
                    final_path = buf.value
                    break
                buf_size = n + 1
            if final_path.startswith("\\\\?\\UNC\\"):
                final_path = "\\\\" + final_path[8:]
            elif final_path.startswith("\\\\?\\"):
                final_path = final_path[4:]
            if os.path.normcase(final_path.rstrip("\\")) != os.path.normcase(str(exports_dir).rstrip("\\")):
                raise ValueError("redirected exports directory")
            yield None
        finally:
            k32.CloseHandle(handle)
    else:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            dir_fd = os.open(str(exports_dir), flags)
        except OSError as exc:
            raise ValueError("redirected or missing exports directory") from exc
        try:
            if exports_dir.resolve() != exports_dir:
                raise ValueError("redirected exports directory")
            st_fd = os.fstat(dir_fd)
            st_path = os.lstat(exports_dir)
            if not os.path.samestat(st_fd, st_path):
                raise ValueError("redirected exports directory")
            yield dir_fd
        finally:
            os.close(dir_fd)


def _publish_staged_file_win(tmp: Path, out_path: Path) -> None:
    """Atomically publish staged file on Windows without overwriting an existing target."""
    import ctypes
    import ctypes.wintypes as wt

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.MoveFileExW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, wt.DWORD]
    k32.MoveFileExW.restype = wt.BOOL
    # dwFlags=0 omits MOVEFILE_REPLACE_EXISTING -> atomic fail-closed if out_path exists
    if not k32.MoveFileExW(str(tmp), str(out_path), 0):
        err = ctypes.get_last_error()
        if err in (80, 183):  # ERROR_FILE_EXISTS / ERROR_ALREADY_EXISTS
            raise ValueError("conflicting export filename")
        raise ctypes.WinError(err)


def export_audit_bundle(
    station,
    *,
    fmt: str = "markdown",
    task_id: str | None = None,
    include_archived: bool = True,
) -> dict:
    """Atomically write an audit & evidence-chain file into station/exports/."""
    fmt_norm = str(fmt or "markdown").strip().lower()
    if fmt_norm in ("md", "markdown"):
        fmt_norm = "markdown"
        ext = "md"
    elif fmt_norm == "json":
        ext = "json"
    else:
        raise ValueError(f"unsupported audit format: {fmt!r} (expected markdown or json)")

    exports_dir = station.root / "exports"
    _assert_safe_exports_dir(exports_dir)

    report = build_audit_report(station, task_id=task_id, include_archived=include_archived)
    if fmt_norm == "markdown":
        content = render_audit_markdown(report)
    else:
        content = json.dumps(report, ensure_ascii=False, indent=2) + "\n"

    payload = content.encode("utf-8")
    raw_target = report.get("target_task_id") or ""
    scope_tag = raw_target[:8].lower() if re.fullmatch(r"[0-9a-fA-F]{8,32}", raw_target) else "station"
    out_name = f"audit-{scope_tag}-{uuid4().hex[:16]}.{ext}"
    out_path = exports_dir / out_name

    # Pin verified exports_dir identity (Windows no-delete handle / POSIX dir_fd) across
    # staging and publish so exports/ cannot be swapped to a junction/symlink before publish.
    with _pin_exports_dir(exports_dir) as dst_dir_fd:
        if dst_dir_fd is not None:
            # POSIX: stage and publish entirely via dir_fd (zero path re-traversal; atomic no-overwrite via os.link)
            tmp_name = f".audit_stage_{uuid4().hex[:16]}"
            open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            tmp_created = False
            try:
                fd = os.open(tmp_name, open_flags, 0o600, dir_fd=dst_dir_fd)
                tmp_created = True
                try:
                    view = memoryview(payload)
                    written = 0
                    while written < len(view):
                        written += os.write(fd, view[written:])
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if not os.path.samestat(os.fstat(dst_dir_fd), os.lstat(exports_dir)):
                    raise ValueError("redirected exports directory")
                try:
                    os.link(
                        tmp_name,
                        out_name,
                        src_dir_fd=dst_dir_fd,
                        dst_dir_fd=dst_dir_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError as exc:
                    raise ValueError("conflicting export filename") from exc
            finally:
                if tmp_created:
                    try:
                        os.unlink(tmp_name, dir_fd=dst_dir_fd)
                    except FileNotFoundError:
                        pass
        else:
            # Windows: exports_dir (and its ancestors) are kernel-pinned by the open no-delete handle
            f = NamedTemporaryFile(prefix=".audit_stage_", dir=station.root, delete=False)
            tmp = Path(f.name)
            try:
                with f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                _publish_staged_file_win(tmp, out_path)
            finally:
                tmp.unlink(missing_ok=True)

    return {
        "path": str(out_path),
        "format": fmt_norm,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
        "scope": report["scope"],
        "target_task_id": report.get("target_task_id"),
        "summary": report["summary"],
    }


def _check_single_backup(folder: Path) -> dict:
    name = folder.name
    try:
        if folder.is_symlink() or getattr(folder, "is_junction", lambda: False)() or folder.resolve() != folder:
            return {"name": name, "ok": False, "error": "redirected backup folder"}
        cfg = folder / "station.json"
        db_file = folder / "tasks.sqlite"
        if not cfg.is_file() or not db_file.is_file():
            return {"name": name, "ok": False, "error": "missing station.json or tasks.sqlite"}
        if (
            cfg.is_symlink()
            or db_file.is_symlink()
            or cfg.resolve() != cfg
            or db_file.resolve() != db_file
            or cfg.stat().st_nlink > 1
            or db_file.stat().st_nlink > 1
        ):
            return {"name": name, "ok": False, "error": "redirected or hardlinked backup file"}
        for suffix in ("-wal", "-shm", "-journal"):
            sc = db_file.with_name(db_file.name + suffix)
            if sc.exists() or sc.is_symlink():
                return {"name": name, "ok": False, "error": f"unexpected sqlite sidecar in backup ({suffix})"}
        body = read(cfg)
        if body.get("version") != 1:
            return {"name": name, "ok": False, "error": "unsupported backup version"}
        PersistentRegistry(body, None)
        with closing(_open_readonly_db(db_file)) as src:
            verify(src, body["id"])
            if src.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                return {"name": name, "ok": False, "error": "sqlite integrity_check failed"}
            count = src.execute("SELECT COUNT(*) FROM relay_tasks").fetchone()[0]
        return {"name": name, "ok": True, "station_id": body["id"], "task_count": count}
    except Exception as exc:
        return {"name": name, "ok": False, "error": f"backup check failed ({type(exc).__name__})"}


def station_health_check(station, *, verify_backups: bool = True) -> dict:
    """Strictly read-only health & backup self-check for a Synapse Studio station."""
    if station.registry.closed:
        raise RuntimeError("closed station")

    issues: list[str] = []
    paths_safe = True
    try:
        check_paths(station.root)
    except Exception as exc:
        paths_safe = False
        issues.append(f"paths: {exc}")

    db = _db_of(station)
    sqlite_integrity = False
    try:
        sqlite_integrity = db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        if not sqlite_integrity:
            issues.append("sqlite integrity_check failed")
    except Exception as exc:
        issues.append(f"sqlite integrity_check error: {exc}")

    identity_match = False
    try:
        verify(db, station.registry.identity)
        identity_match = True
    except Exception as exc:
        issues.append(f"identity mismatch: {exc}")

    tasks = _load_all_tasks(db)
    broken_evidence = []
    archived_count = 0
    merged_count = 0
    active_count = 0
    for t in tasks:
        if t.get("archived"):
            archived_count += 1
        else:
            if t.get("state") == "merged":
                merged_count += 1
            else:
                active_count += 1
        ev = revalidate_evidence(t, allowed_roots=[station.root])
        if not ev.get("ok"):
            broken_evidence.append({
                "id": t["id"],
                "title": t.get("title", ""),
                "issues": ev.get("issues", []),
            })
            issues.append(f"evidence[{t['id'][:8]}]: " + "; ".join(ev.get("issues", [])))

    backups_info = {"total": 0, "checked": 0, "healthy": 0, "unhealthy": 0, "items": []}
    backups_dir = station.root / "backups"
    if (
        verify_backups
        and backups_dir.is_dir()
        and not backups_dir.is_symlink()
        and not getattr(backups_dir, "is_junction", lambda: False)()
        and backups_dir.resolve() == backups_dir
    ):
        entries = [p for p in backups_dir.iterdir() if p.is_dir()]
        entries.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
        backups_info["total"] = len(entries)
        for folder in entries:
            res = _check_single_backup(folder)
            backups_info["items"].append(res)
            backups_info["checked"] += 1
            if res["ok"]:
                backups_info["healthy"] += 1
            else:
                backups_info["unhealthy"] += 1
                issues.append(f"backup[{res['name']}]: {res.get('error', 'invalid')}")

    db_file = station.root / "data/tasks.sqlite"
    wal_file = db_file.with_name(db_file.name + "-wal")
    shm_file = db_file.with_name(db_file.name + "-shm")
    ledger_stats = {
        "db_bytes": db_file.stat().st_size if db_file.is_file() else 0,
        "wal_bytes": wal_file.stat().st_size if wal_file.is_file() else 0,
        "shm_bytes": shm_file.stat().st_size if shm_file.is_file() else 0,
        "total_tasks": len(tasks),
        "active_tasks": active_count,
        "merged_tasks": merged_count,
        "archived_tasks": archived_count,
    }

    ok = (
        paths_safe
        and sqlite_integrity
        and identity_match
        and len(broken_evidence) == 0
        and backups_info["unhealthy"] == 0
    )

    return {
        "ok": ok,
        "checked_at": _utc_now(),
        "station_id": station.registry.identity,
        "root": str(station.root),
        "paths_safe": paths_safe,
        "sqlite_integrity": sqlite_integrity,
        "identity_match": identity_match,
        "broken_evidence_tasks": broken_evidence,
        "backups": backups_info,
        "ledger_stats": ledger_stats,
        "issues": issues,
    }


def compact_station_ledger(station, *, user_key) -> dict:
    """Human-confirmed SQLite checkpoint + VACUUM compaction without deleting any task or evidence."""
    if station.registry.closed or station.relay is None:
        raise RuntimeError("closed or read-only station")
    if user_key is not station.relay._key:
        raise PermissionError("explicit user confirmation required")

    db = station.relay.db
    tasks = _load_all_tasks(db)
    busy_tasks = [t["id"][:8] for t in tasks if t.get("state") in ("authorized", "running")]
    if busy_tasks:
        raise ValueError(f"cannot compact ledger while tasks are active/authorized: {', '.join(busy_tasks)}")

    db_file = station.root / "data/tasks.sqlite"
    before_bytes = db_file.stat().st_size if db_file.is_file() else 0
    if db.in_transaction:
        db.commit()
    busy1 = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    if busy1:
        raise RuntimeError("WAL checkpoint busy: active reader transaction prevents compaction; retry later")
    db.execute("VACUUM")
    busy2 = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    if busy2:
        raise RuntimeError("post-VACUUM WAL checkpoint busy: active reader transaction prevents truncation")
    integrity_ok = db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    after_bytes = db_file.stat().st_size if db_file.is_file() else 0

    return {
        "ok": integrity_ok,
        "station_id": station.registry.identity,
        "task_count": len(tasks),
        "before_bytes": before_bytes,
        "after_bytes": after_bytes,
        "saved_bytes": max(0, before_bytes - after_bytes),
        "checkpoint_busy": False,
        "integrity_ok": integrity_ok,
    }
