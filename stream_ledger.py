"""Generic JSONL discussion stream & L1/L2/L3 autonomy guardrails for Synapse Studio (v1.3.0).

Zero external dependencies, zero private paths or credentials.
Reuses the signed `worktree.py` (v1.2.4) kernel for all low-level Git worktree operations.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import worktree

VALID_AUTONOMY = ("L1", "L2", "L3")
VALID_AGENTS = frozenset({"gemini", "antigravity", "codex", "dsh", "dot", "human", "coordinator", "worker", "reviewer"})
VALID_KINDS = frozenset({"message", "dispatch", "gate", "diff_card", "need_input"})
VALID_STATUSES = frozenset({"queued", "running", "done", "failed", "waiting_approval"})

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SENSITIVE_KEYS = ("password", "api_key", "apikey", "token", "secret", "authorization")
_WRITE_LOCK = threading.RLock()
MAX_READ_BYTES = 1024 * 1024  # 1 MiB bounded tail read


class StreamError(ValueError):
    """Raised when stream schema, path, or autonomy validation fails."""


class AutonomyBlockedError(StreamError):
    """Raised when an autonomy level forbids creating a writable worktree."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_autonomy(level: str) -> str:
    val = str(level or "L2").strip().upper()
    if val not in VALID_AUTONOMY:
        raise StreamError(f"invalid autonomy {level!r}: expected L1, L2, or L3")
    return val


def validate_task_id(task_id: str) -> str:
    val = str(task_id or "").strip()
    if not val or ".." in val or not _SAFE_ID_RE.match(val):
        raise StreamError(f"invalid task_id: {task_id!r}")
    return val


def sanitize_task_id(raw_task_id: str) -> str:
    raw = str(raw_task_id or "").strip()
    if _SAFE_ID_RE.match(raw) and ".." not in raw:
        return raw
    suffix = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:8]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip(".-")
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    if cleaned and _SAFE_ID_RE.match(cleaned) and ".." not in cleaned:
        return f"{cleaned[:55]}-{suffix}"
    return f"task-{suffix}"


def redact_trace(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if any(tok in str(k).lower() for tok in _SENSITIVE_KEYS):
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_trace(v)
        return out
    if isinstance(obj, list):
        return [redact_trace(x) for x in obj]
    return obj


def stream_dir_for_station(station_root: str | Path) -> Path:
    return Path(station_root).resolve() / "data" / "stream"


def event_file_for(stream_dir: str | Path, task_id: str) -> Path:
    tid = validate_task_id(task_id)
    root = Path(stream_dir).resolve()
    target = (root / f"{tid}.jsonl").resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise StreamError(f"event path escapes stream_dir: {target}") from exc
    return target


@contextlib.contextmanager
def _interprocess_lock(target: Path, timeout_s: float = 5.0) -> Iterator[None]:
    """OS-enforced cross-process file lock (msvcrt.locking on Windows, fcntl.flock on POSIX)."""
    lock_path = target.with_suffix(target.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for OS stream lock: {lock_path}")
                time.sleep(0.02)
        try:
            yield
        finally:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        fh.close()


def build_event(
    *,
    task_id: str,
    agent: str,
    kind: str,
    status: str,
    title: str,
    summary: str = "",
    parent_id: str | None = None,
    gate_result: str | None = None,
    duration_s: float | int | None = None,
    trace: dict[str, Any] | None = None,
    event_id: str | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    tid = validate_task_id(task_id)
    ag = str(agent or "").strip().lower()
    if ag not in VALID_AGENTS:
        raise StreamError(f"invalid agent {agent!r}: must be one of {sorted(VALID_AGENTS)}")
    kd = str(kind or "").strip().lower()
    if kd not in VALID_KINDS:
        raise StreamError(f"invalid kind {kind!r}: must be one of {sorted(VALID_KINDS)}")
    st = str(status or "").strip().lower()
    if st not in VALID_STATUSES:
        raise StreamError(f"invalid status {status!r}: must be one of {sorted(VALID_STATUSES)}")
    dur = round(float(duration_s), 3) if duration_s is not None else None
    tr = redact_trace(trace) if isinstance(trace, dict) else {}
    return {
        "id": str(event_id or f"ev_{uuid.uuid4().hex[:12]}"),
        "parent_id": str(parent_id) if parent_id else None,
        "task_id": tid,
        "ts": str(ts or utc_now_iso()),
        "agent": ag,
        "kind": kd,
        "status": st,
        "title": str(title or "").strip()[:300],
        "summary": str(summary or "").strip()[:4000],
        "gate_result": str(gate_result).strip() if gate_result is not None else None,
        "duration_s": dur,
        "trace": tr,
    }


def append_event(stream_dir: str | Path, **kwargs: Any) -> dict[str, Any]:
    rec = build_event(**kwargs)
    path = event_file_for(stream_dir, rec["task_id"])
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _WRITE_LOCK:
        with _interprocess_lock(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
    return rec


def _read_bounded_lines(path: Path, max_bytes: int = MAX_READ_BYTES) -> tuple[list[str], bool]:
    size = path.stat().st_size
    truncated = size > max_bytes
    with path.open("rb") as fh:
        if truncated:
            fh.seek(max(0, size - max_bytes))
            raw = fh.read(max_bytes)
            nl = raw.find(b"\n")
            if nl >= 0:
                raw = raw[nl + 1:]
        else:
            raw = fh.read()
    return raw.decode("utf-8", errors="replace").splitlines(), truncated


def read_events(
    stream_dir: str | Path,
    task_id: str,
    *,
    limit: int = 200,
    max_bytes: int = MAX_READ_BYTES,
) -> dict[str, Any]:
    tid = validate_task_id(task_id)
    path = event_file_for(stream_dir, tid)
    if not path.is_file():
        return {"task_id": tid, "events": [], "corrupt_lines": 0, "truncated": False, "jsonl": ""}
    lines, truncated = _read_bounded_lines(path, max_bytes=max_bytes)
    out: list[dict[str, Any]] = []
    corrupt = 0
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                obj["trace"] = redact_trace(obj.get("trace", {}))
                out.append(obj)
            else:
                corrupt += 1
        except json.JSONDecodeError:
            corrupt += 1
    safe_limit = max(1, min(int(limit or 200), 1000))
    sliced = out[-safe_limit:]
    return {
        "task_id": tid,
        "events": sliced,
        "corrupt_lines": corrupt,
        "truncated": truncated,
        "jsonl": "\n".join(json.dumps(e, ensure_ascii=False) for e in sliced),
    }


def merge_projection_and_stream(
    task: dict[str, Any] | None,
    stream_data: dict[str, Any],
) -> dict[str, Any]:
    """Always merge deterministic SQLite projection with JSONL events, deduplicated by stable id."""
    proj = rebuild_projection_from_task(task) if isinstance(task, dict) else []
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for ev in proj + list(stream_data.get("events") or []):
        eid = str(ev.get("id") or "")
        if eid and eid in seen_ids:
            continue
        if eid:
            seen_ids.add(eid)
        merged.append(ev)
    return {
        "task_id": stream_data.get("task_id", ""),
        "events": merged,
        "corrupt_lines": int(stream_data.get("corrupt_lines", 0) or 0),
        "truncated": bool(stream_data.get("truncated", False)),
        "jsonl": "\n".join(json.dumps(e, ensure_ascii=False) for e in merged),
    }


def rebuild_projection_from_task(task: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministically project an authoritative SQLite ledger task into JSONL stream events."""
    tid = sanitize_task_id(str(task.get("id") or "unknown"))
    events: list[dict[str, Any]] = []
    state_map = {
        "awaiting_user": "waiting_approval",
        "running": "running",
        "done": "done",
        "completed": "done",
        "failed": "failed",
        "paused": "queued",
    }
    st = state_map.get(str(task.get("state") or "").lower(), "queued")
    events.append(
        build_event(
            task_id=tid,
            agent="coordinator",
            kind="dispatch",
            status=st,
            title=str(task.get("title") or tid),
            summary=f"project={task.get('project', '')} coordinator={task.get('coordinator', '')} progress={task.get('progress', 0)}%",
            trace={"source": "sqlite_projection", "state": task.get("state", "")},
            event_id=f"proj_{tid[:12]}_root",
            ts=str(task.get("updated_at") or task.get("created_at") or utc_now_iso()),
        )
    )
    for idx, turn in enumerate(task.get("discussion") or []):
        if not isinstance(turn, dict):
            continue
        events.append(
            build_event(
                task_id=tid,
                agent="worker",
                kind="message",
                status="done",
                title=f"{turn.get('agent', 'agent')} (round {turn.get('round', idx + 1)})",
                summary=str(turn.get("content") or turn.get("summary") or "")[:2000],
                parent_id=f"proj_{tid[:12]}_root",
                trace={"source": "sqlite_projection", "agent_name": turn.get("agent", "")},
                event_id=f"proj_{tid[:12]}_d{idx}",
            )
        )
    return events


def create_worktree_with_autonomy(
    repo_dir: str | Path,
    parent_id: str,
    subtask_id: str,
    *,
    autonomy: str = "L2",
    base_ref: str = "HEAD",
    worktree_root: str | Path | None = None,
) -> dict[str, Any]:
    """Enforce L1/L2/L3 autonomy before delegating to signed v1.2.4 `worktree.py`."""
    level = validate_autonomy(autonomy)
    if level == "L1":
        raise AutonomyBlockedError(
            f"autonomy=L1 forbids creating a writable worktree ({parent_id}/{subtask_id})"
        )
    res = worktree.create_subtask_worktree(
        repo_dir,
        parent_id,
        subtask_id,
        base_ref=base_ref,
        worktree_root=worktree_root,
    )
    res["autonomy"] = level
    return res


def _snapshot_tree_hashes(tree_dir: Path) -> dict[str, str]:
    """Compute SHA-256 manifest of all tracked + non-ignored untracked files under `tree_dir`."""
    tracked = worktree._run_git(["-c", "core.quotepath=false", "ls-files"], tree_dir, check=True).stdout.splitlines()
    untracked = worktree._run_git(
        ["-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard"],
        tree_dir,
        check=True,
    ).stdout.splitlines()
    manifest: dict[str, str] = {}
    for rel in sorted({ln.strip() for ln in (tracked + untracked) if ln.strip()}):
        fpath = tree_dir / rel
        if fpath.is_file() and not fpath.is_symlink():
            manifest[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
    return manifest


def _verify_patch_recoverable(
    repo_root: Path,
    base_commit: str,
    patch_file: Path,
    expected_manifest: dict[str, str],
) -> None:
    """Verify in an isolated temp clone that `patch_file` applies cleanly AND matches original tree byte-for-byte."""
    with tempfile.TemporaryDirectory(prefix="synapse-verify-") as tmp:
        clone_dir = Path(tmp) / "restore"
        worktree._run_git(["clone", "--no-checkout", str(repo_root), str(clone_dir)], Path(tmp), check=True)
        worktree._run_git(["checkout", "--detach", base_commit], clone_dir, check=True)
        chk = worktree._run_git(["apply", "--check", "--binary", str(patch_file)], clone_dir)
        if chk.returncode != 0:
            detail = (chk.stderr or chk.stdout or "git apply --check failed").strip()
            raise worktree.WorktreeError(
                f"archived patch failed recoverability check ({patch_file}); preserving worktree: {detail}"
            )
        app = worktree._run_git(["apply", "--binary", str(patch_file)], clone_dir)
        if app.returncode != 0:
            detail = (app.stderr or app.stdout or "git apply failed").strip()
            raise worktree.WorktreeError(
                f"archived patch failed trial restore ({patch_file}); preserving worktree: {detail}"
            )
        restored_manifest = _snapshot_tree_hashes(clone_dir)
        if restored_manifest != expected_manifest:
            raise worktree.WorktreeError(
                f"restored tree manifest differs from original worktree ({patch_file}); preserving worktree"
            )


def _list_ignored_files(tree_dir: Path) -> list[str]:
    proc = worktree._run_git(
        ["-c", "core.quotepath=false", "ls-files", "--others", "--ignored", "--exclude-standard"],
        tree_dir,
        check=True,
    )
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def archive_remove_worktree(
    repo_dir: str | Path,
    parent_id: str,
    subtask_id: str,
    *,
    archive_dir: str | Path,
    base_ref: str = "HEAD",
    worktree_root: str | Path | None = None,
    confirm_remove: bool = False,
    delete_branch: bool = False,
) -> dict[str, Any]:
    """Export binary-safe .patch + .sha256, verify full tree trial restore, and preserve worktree by default.

    Automatic `force=True` deletion is strictly forbidden. Physical removal only runs when
    `confirm_remove=True` AND the worktree is clean with zero unarchived ignored files, using
    safe `force=False` removal.
    """
    repo_root = worktree._resolve_repo_root(repo_dir)
    wt_root = worktree._resolve_worktree_root(repo_root, worktree_root)
    wt_path = worktree.worktree_dir_for(repo_root, parent_id, subtask_id, worktree_root=wt_root)
    branch = worktree.branch_name_for(parent_id, subtask_id)
    base_commit = worktree._run_git(["rev-parse", f"{base_ref}^{{commit}}"], repo_root, check=True).stdout.strip()

    patch_path_str = ""
    patch_bytes = 0
    patch_sha256 = ""
    dirty = False
    ignored_files: list[str] = []

    if wt_path.is_dir():
        before_manifest = _snapshot_tree_hashes(wt_path)
        st = worktree.worktree_status(wt_path, base_ref=base_commit)
        ahead = int(st.get("ahead_commits", 0) or 0)
        dirty = bool(st.get("dirty"))
        ignored_files = _list_ignored_files(wt_path)
        if dirty or ahead > 0:
            parts: list[str] = []
            tracked = worktree._run_git(
                ["-c", "core.quotepath=false", "diff", "--binary", base_commit],
                wt_path,
                check=True,
            )
            if tracked.stdout.strip():
                parts.append(tracked.stdout.rstrip("\n"))
            untracked = worktree._run_git(
                ["-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard"],
                wt_path,
                check=True,
            ).stdout.splitlines()
            for rel in (ln.strip() for ln in untracked if ln.strip()):
                fpath = wt_path / rel
                if not fpath.is_file():
                    continue
                p = worktree._run_git(
                    ["-c", "core.quotepath=false", "diff", "--binary", "--no-index", "--", os.devnull, rel],
                    wt_path,
                )
                if p.returncode not in (0, 1):
                    raise worktree.WorktreeError(f"failed to diff untracked file {rel!r}")
                if p.stdout.strip():
                    parts.append(p.stdout.rstrip("\n"))

            patch_text = ("\n".join(parts) + "\n") if parts else ""
            if not patch_text.strip():
                raise worktree.WorktreeError("dirty/unmerged worktree produced empty patch; preserving worktree")
            adir = Path(os.path.abspath(str(archive_dir)))
            adir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            patch_file = adir / f"{stamp}_{parent_id}_{subtask_id}.patch"
            raw = patch_text.encode("utf-8")
            expected_sha = hashlib.sha256(raw).hexdigest()
            tmp = patch_file.with_suffix(".patch.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, patch_file)
            if not patch_file.is_file() or patch_file.stat().st_size <= 0:
                raise worktree.WorktreeError(f"archived patch verification failed: {patch_file}")
            actual_sha = hashlib.sha256(patch_file.read_bytes()).hexdigest()
            if actual_sha != expected_sha:
                raise worktree.WorktreeError(f"archived patch SHA-256 mismatch: {patch_file}")
            _verify_patch_recoverable(repo_root, base_commit, patch_file, before_manifest)
            final_manifest = _snapshot_tree_hashes(wt_path)
            if final_manifest != before_manifest:
                raise worktree.WorktreeError(
                    f"worktree changed concurrently during archive verification; preserving worktree: {wt_path}"
                )
            patch_file.with_suffix(".patch.sha256").write_text(f"{actual_sha}  {patch_file.name}\n", encoding="utf-8")
            patch_path_str = str(patch_file)
            patch_bytes = patch_file.stat().st_size
            patch_sha256 = actual_sha

    removed: dict[str, Any] | None = None
    removed_worktree = False
    if confirm_remove and wt_path.is_dir():
        if dirty:
            raise worktree.WorktreeError(
                f"refusing to force-remove dirty worktree ({wt_path}); patch archived at {patch_path_str or '(none)'}"
            )
        if ignored_files:
            raise worktree.WorktreeError(
                f"refusing to remove worktree with unarchived ignored files ({len(ignored_files)}): {wt_path}"
            )
        removed = worktree.remove_subtask_worktree(
            repo_root,
            parent_id,
            subtask_id,
            worktree_root=wt_root,
            delete_branch=delete_branch,
            force=False,
        )
        removed_worktree = bool(removed.get("removed_worktree"))

    return {
        "status": "archived_removed" if removed_worktree else "archived_preserved",
        "branch": branch,
        "patch_path": patch_path_str,
        "patch_bytes": patch_bytes,
        "patch_sha256": patch_sha256,
        "removed_worktree": removed_worktree,
        "worktree_preserved": wt_path.is_dir(),
        "removed": removed,
    }
