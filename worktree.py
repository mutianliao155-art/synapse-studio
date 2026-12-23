"""Opt-in Git Worktree isolation and safe `--no-ff` merge integrator for Synapse Studio (v1.2.4).

All git invocations use `subprocess.run(..., shell=False)` with explicit argv lists.
Worktree roots and every existing ancestor component are checked for symlinks and
Windows reparse points (junctions), and on Windows directory handles (root, parent,
and exclusively pre-created leaf) are pinned with FILE_SHARE_READ only (no shared
write or delete) across `git worktree add` to block TOCTOU and in-place reparse swaps.
"""
from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any, Iterator

DEFAULT_WORKTREE_DIRNAME = ".synapse-worktrees"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_IN_PROGRESS_REFS = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")


def _norm_win_final_path(raw: str) -> str:
    s = raw
    if s.startswith("\\\\?\\UNC\\"):
        s = "\\\\" + s[8:]
    elif s.startswith("\\\\?\\"):
        s = s[4:]
    return os.path.normcase(os.path.abspath(s))


@contextlib.contextmanager
def _pin_dir_no_delete(path: Path, label: str = "directory") -> Iterator[None]:
    """Hold a non-deletable, non-renameable handle on `path` on Windows to stop TOCTOU swaps.

    Opening without FILE_SHARE_DELETE prevents renaming/replacing the directory while the
    handle is open. Immediately after opening, verifies the kernel final path matches the
    pre-validated path and that the handle itself is not a reparse point.
    """
    _assert_no_reparse_chain(path, label)
    expected = path.resolve()
    if os.name != "nt":
        yield
        return

    GENERIC_READ = 0x80000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.GetFileInformationByHandle.restype = wintypes.BOOL
    k32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    k32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = k32.CreateFileW(
        str(path),
        GENERIC_READ,
        FILE_SHARE_READ,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if not handle or handle == INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        raise WorktreeError(f"cannot pin {label} handle ({path}): winerror={err}")
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            err = ctypes.get_last_error()
            raise WorktreeError(f"cannot inspect pinned {label} handle ({path}): winerror={err}")
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise WorktreeError(f"{label} handle resolved to symlink or reparse point (junction): {path}")

        buf_len = 1024
        buf = ctypes.create_unicode_buffer(buf_len)
        n = k32.GetFinalPathNameByHandleW(handle, buf, buf_len, 0)
        if n == 0 or n >= buf_len:
            buf_len = max(n + 1, 2048)
            buf = ctypes.create_unicode_buffer(buf_len)
            n = k32.GetFinalPathNameByHandleW(handle, buf, buf_len, 0)
        if n == 0 or n >= buf_len:
            err = ctypes.get_last_error()
            raise WorktreeError(f"cannot verify final path for pinned {label} ({path}): winerror={err}")

        actual_norm = _norm_win_final_path(buf.value)
        expected_norm = _norm_win_final_path(str(expected))
        if actual_norm != expected_norm:
            raise WorktreeError(
                f"{label} changed during pinning (TOCTOU detected): expected {expected_norm}, got {actual_norm}"
            )
        yield
    finally:
        k32.CloseHandle(handle)


class WorktreeError(RuntimeError):
    """Raised when a git worktree operation fails validation or execution."""


def _validate_token(value: str, label: str) -> str:
    tok = str(value or "").strip()
    if not tok or not _SAFE_ID_RE.match(tok) or ".." in tok:
        raise WorktreeError(f"invalid {label}: {value!r}")
    return tok


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise WorktreeError(f"cannot inspect path {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return False


def _assert_no_reparse_chain(path: Path, label: str = "path") -> None:
    """Reject symlinks and Windows junctions at `path` or any existing ancestor component."""
    abs_path = Path(os.path.abspath(str(path)))
    cur = abs_path
    checked: set[str] = set()
    while True:
        key = str(cur)
        if key in checked:
            break
        checked.add(key)
        if cur != cur.parent and _is_reparse_or_symlink(cur):
            raise WorktreeError(f"{label} contains symlink or reparse point (junction): {cur}")
        if cur == cur.parent:
            break
        cur = cur.parent


def _run_git(
    args: list[str],
    cwd: Path,
    *,
    timeout: int = 30,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LC_ALL", "C")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        shell=False,
        creationflags=_CREATE_NO_WINDOW,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"git exit {proc.returncode}").strip()
        raise WorktreeError(f"git {' '.join(args)} failed: {detail}")
    return proc


def _resolve_repo_root(repo_dir: str | Path) -> Path:
    raw = Path(os.path.abspath(str(repo_dir)))
    if not raw.is_dir():
        raise WorktreeError(f"repository directory not found: {raw}")
    proc = _run_git(["rev-parse", "--show-toplevel"], raw)
    if proc.returncode != 0:
        raise WorktreeError(f"not a git repository: {raw}")
    top = Path(proc.stdout.strip()).resolve()
    return top


def _resolve_worktree_root(repo_root: Path, worktree_root: str | Path | None = None) -> Path:
    if worktree_root is None:
        raw_root = Path(os.path.abspath(str(repo_root / DEFAULT_WORKTREE_DIRNAME)))
        _assert_no_reparse_chain(raw_root, "default worktree root")
        return raw_root.resolve()
    raw_root = Path(os.path.abspath(str(worktree_root)))
    if raw_root == raw_root.parent:
        raise WorktreeError(f"worktree_root must not be a filesystem root: {raw_root}")
    _assert_no_reparse_chain(raw_root, "explicit worktree_root")
    resolved = raw_root.resolve()
    if resolved == resolved.parent:
        raise WorktreeError(f"worktree_root must not be a filesystem root: {resolved}")
    return resolved


def _ensure_within_root(target: Path, root: Path, label: str = "worktree path") -> Path:
    raw_target = Path(os.path.abspath(str(target)))
    _assert_no_reparse_chain(raw_target, label)
    resolved_target = raw_target.resolve()
    resolved_root = root.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise WorktreeError(f"{label} escapes managed root: {resolved_target} not under {resolved_root}") from exc
    if resolved_target == resolved_root:
        raise WorktreeError(f"{label} must be a subdirectory under {resolved_root}")
    return resolved_target


def is_git_repo(repo_dir: str | Path) -> bool:
    try:
        _resolve_repo_root(repo_dir)
        return True
    except WorktreeError:
        return False


def branch_name_for(parent_id: str, subtask_id: str) -> str:
    pid = _validate_token(parent_id, "task_id")
    sid = _validate_token(subtask_id, "subtask_id")
    return f"synapse/{pid}/{sid}"


def worktree_dir_for(
    repo_root: Path,
    parent_id: str,
    subtask_id: str,
    *,
    worktree_root: str | Path | None = None,
) -> Path:
    """Return a collision-free path `<root>/<parent_id>/<subtask_id>` verified free of reparse points."""
    pid = _validate_token(parent_id, "task_id")
    sid = _validate_token(subtask_id, "subtask_id")
    root = _resolve_worktree_root(repo_root, worktree_root)
    return _ensure_within_root(root / pid / sid, root)


def list_worktrees(repo_dir: str | Path, *, managed_only: bool = False) -> list[dict[str, Any]]:
    repo_root = _resolve_repo_root(repo_dir)
    proc = _run_git(["worktree", "list", "--porcelain"], repo_root, check=True)
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                entries.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = str(Path(line[len("worktree "):]).resolve())
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            cur["branch_ref"] = ref
            cur["branch"] = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
    if cur:
        entries.append(cur)

    for item in entries:
        br = str(item.get("branch") or "")
        item["managed"] = br.startswith("synapse/")
    if managed_only:
        return [it for it in entries if it.get("managed")]
    return entries


def _is_dirty(path: Path) -> tuple[bool, list[str]]:
    proc = _run_git(["status", "--porcelain"], path, check=True)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return bool(lines), lines


def _read_ref_sha(repo_root: Path, ref: str) -> str | None:
    proc = _run_git(["rev-parse", "-q", "--verify", ref], repo_root)
    if proc.returncode == 0:
        val = proc.stdout.strip()
        return val or None
    return None


def _has_in_progress_op(repo_root: Path) -> str | None:
    for ref in _IN_PROGRESS_REFS:
        if _read_ref_sha(repo_root, ref):
            return ref
    return None


def _ensure_local_git_exclude(repo_root: Path) -> None:
    """Add /.synapse-worktrees/ to .git/info/exclude without touching tracked .gitignore."""
    proc = _run_git(["rev-parse", "--git-path", "info/exclude"], repo_root)
    if proc.returncode != 0:
        return
    excl_raw = proc.stdout.strip()
    excl_path = Path(excl_raw)
    if not excl_path.is_absolute():
        excl_path = repo_root / excl_path
    excl_path.parent.mkdir(parents=True, exist_ok=True)
    entry = f"/{DEFAULT_WORKTREE_DIRNAME}/"
    existing = excl_path.read_text(encoding="utf-8", errors="replace") if excl_path.is_file() else ""
    if entry not in existing.splitlines():
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        excl_path.write_text(f"{existing}{prefix}{entry}\n", encoding="utf-8")


def _branch_exists(repo_root: Path, branch: str) -> bool:
    proc = _run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo_root)
    return proc.returncode == 0


def _current_branch(path: Path) -> str:
    proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], path, check=True)
    return proc.stdout.strip()


def _head_commit(path: Path) -> str:
    proc = _run_git(["rev-parse", "HEAD"], path, check=True)
    return proc.stdout.strip()


def worktree_status(worktree_path: str | Path, *, base_ref: str | None = None) -> dict[str, Any]:
    wt = Path(os.path.abspath(str(worktree_path)))
    _assert_no_reparse_chain(wt, "worktree_path")
    wt = wt.resolve()
    if not wt.is_dir():
        raise WorktreeError(f"worktree directory not found: {wt}")
    dirty, changed = _is_dirty(wt)
    info: dict[str, Any] = {
        "path": str(wt),
        "branch": _current_branch(wt),
        "head": _head_commit(wt),
        "dirty": dirty,
        "changed_files": changed,
    }
    if base_ref:
        ref_tok = str(base_ref).strip()
        if not ref_tok or ref_tok.startswith("-") or ".." in ref_tok or any(ch.isspace() for ch in ref_tok):
            raise WorktreeError(f"invalid base_ref: {base_ref!r}")
        cnt = _run_git(["rev-list", "--count", f"{ref_tok}..HEAD"], wt)
        if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
            info["ahead_commits"] = int(cnt.stdout.strip())
    return info


def create_subtask_worktree(
    repo_dir: str | Path,
    parent_id: str,
    subtask_id: str,
    *,
    base_ref: str = "HEAD",
    worktree_root: str | Path | None = None,
) -> dict[str, Any]:
    repo_root = _resolve_repo_root(repo_dir)
    branch = branch_name_for(parent_id, subtask_id)
    wt_root = _resolve_worktree_root(repo_root, worktree_root)
    wt_path = worktree_dir_for(repo_root, parent_id, subtask_id, worktree_root=wt_root)
    base_token = str(base_ref or "HEAD").strip()
    if not base_token or base_token.startswith("-") or any(ch.isspace() for ch in base_token):
        raise WorktreeError(f"invalid base_ref: {base_ref!r}")

    existing = {str(Path(it["path"]).resolve()): it for it in list_worktrees(repo_root)}
    wt_key = str(wt_path)
    if wt_key in existing:
        if existing[wt_key].get("branch") != branch:
            raise WorktreeError(
                f"worktree path {wt_path} already bound to branch {existing[wt_key].get('branch')!r}, expected {branch!r}"
            )
        return {
            "status": "existing",
            "repo_root": str(repo_root),
            "worktree_path": wt_key,
            "branch": branch,
            "head": existing[wt_key].get("head", ""),
        }

    if wt_path.exists():
        raise WorktreeError(f"worktree path already exists and is not registered: {wt_path}")

    wt_path.parent.mkdir(parents=True, exist_ok=True)
    _assert_no_reparse_chain(wt_path, "worktree path")
    if wt_root == Path(os.path.abspath(str(repo_root / DEFAULT_WORKTREE_DIRNAME))).resolve():
        _ensure_local_git_exclude(repo_root)
    with _pin_dir_no_delete(wt_root, "worktree_root"), _pin_dir_no_delete(wt_path.parent, "worktree parent"):
        _assert_no_reparse_chain(wt_path, "worktree path")
        try:
            wt_path.mkdir(exist_ok=False)
        except FileExistsError as exc:
            raise WorktreeError(f"worktree path already exists: {wt_path}") from exc
        created_ok = False
        try:
            with _pin_dir_no_delete(wt_path, "worktree leaf"):
                _assert_no_reparse_chain(wt_path, "worktree leaf")
                if _branch_exists(repo_root, branch):
                    _run_git(["worktree", "add", str(wt_path), branch], repo_root, check=True)
                else:
                    _run_git(["worktree", "add", "-b", branch, str(wt_path), base_token], repo_root, check=True)
                _assert_no_reparse_chain(wt_path, "created worktree path")
                created_ok = True
        finally:
            if not created_ok and wt_path.exists() and not _is_reparse_or_symlink(wt_path):
                try:
                    wt_path.rmdir()
                except OSError:
                    pass

    return {
        "status": "created",
        "repo_root": str(repo_root),
        "worktree_path": wt_key,
        "branch": branch,
        "base_ref": base_token,
        "head": _head_commit(wt_path),
    }


def _conflicted_files(repo_root: Path) -> list[str]:
    proc = _run_git(["diff", "--name-only", "--diff-filter=U"], repo_root)
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def integrate_subtask_worktree(
    repo_dir: str | Path,
    parent_id: str,
    subtask_id: str,
    *,
    target_branch: str | None = None,
    worktree_root: str | Path | None = None,
    commit_message: str | None = None,
    cleanup: bool = False,
) -> dict[str, Any]:
    """Safely merge a subtask branch into `target_branch` using `git merge --no-ff`.

    Refuses to run when a merge/rebase/cherry-pick/revert is already in progress, when the
    base working tree is dirty, or when `target_branch` is not an actual local branch ref.
    Only aborts a merge that this call started. Post-merge cleanup failures never hide the
    fact that the merge commit succeeded.
    """
    repo_root = _resolve_repo_root(repo_dir)
    branch = branch_name_for(parent_id, subtask_id)
    wt_root = _resolve_worktree_root(repo_root, worktree_root)
    wt_path = worktree_dir_for(repo_root, parent_id, subtask_id, worktree_root=wt_root)

    if not _branch_exists(repo_root, branch):
        raise WorktreeError(f"subtask branch does not exist: {branch}")

    in_prog = _has_in_progress_op(repo_root)
    if in_prog:
        raise WorktreeError(f"repository has an in-progress {in_prog} operation; refusing to merge or abort")

    dirty_base, dirty_lines = _is_dirty(repo_root)
    if dirty_base:
        raise WorktreeError(
            f"base repository working tree is dirty ({len(dirty_lines)} entry/entries); aborting merge"
        )

    cur_branch = _current_branch(repo_root)
    if cur_branch == "HEAD" and not target_branch:
        raise WorktreeError("base repository is in detached HEAD state; specify --target branch")
    dest_branch = str(target_branch or cur_branch).strip()
    if not dest_branch or dest_branch.startswith("-") or ".." in dest_branch or any(ch.isspace() for ch in dest_branch):
        raise WorktreeError(f"invalid target_branch: {target_branch!r}")
    if dest_branch == branch:
        raise WorktreeError("cannot merge a subtask branch into itself")
    if not _branch_exists(repo_root, dest_branch):
        raise WorktreeError(f"target_branch is not an existing local branch (refs/heads/{dest_branch}): {dest_branch!r}")

    if dest_branch != cur_branch:
        _run_git(["checkout", dest_branch], repo_root, check=True)
        if _current_branch(repo_root) != dest_branch:
            raise WorktreeError(f"checkout did not land on branch {dest_branch!r}")

    msg = str(commit_message or f"synapse: merge {branch} into {dest_branch}").strip()
    source_commit = _read_ref_sha(repo_root, f"refs/heads/{branch}")
    merge_head_before = _read_ref_sha(repo_root, "MERGE_HEAD")
    before_head = _head_commit(repo_root)
    if merge_head_before:
        raise WorktreeError("repository has an in-progress MERGE_HEAD operation; refusing to merge or abort")

    merge_proc = _run_git(["merge", "--no-ff", "--no-edit", "-m", msg, branch], repo_root)

    if merge_proc.returncode != 0:
        detail = (merge_proc.stderr or merge_proc.stdout or "merge conflict").strip()
        detail_low = detail.lower()
        conflicts = _conflicted_files(repo_root)
        merge_head_after = _read_ref_sha(repo_root, "MERGE_HEAD")
        foreign_op = (
            "merge_head exists" in detail_low
            or "you have not concluded your merge" in detail_low
            or "unresolved conflict" in detail_low
        )
        # Only abort if *this* exact merge commit entered MERGE_HEAD conflict state.
        aborted = False
        if (
            not foreign_op
            and source_commit is not None
            and merge_head_after == source_commit
            and (conflicts or "conflict (" in detail_low)
        ):
            abort_proc = _run_git(["merge", "--abort"], repo_root)
            aborted = abort_proc.returncode == 0
        after_dirty, _ = _is_dirty(repo_root)
        return {
            "status": "conflict",
            "aborted": aborted,
            "base_clean": not after_dirty,
            "base_head": _head_commit(repo_root),
            "expected_base_head": before_head,
            "branch": branch,
            "target_branch": dest_branch,
            "worktree_path": str(wt_path) if wt_path.exists() else "",
            "conflicted_files": conflicts,
            "detail": detail,
        }

    merge_commit = _head_commit(repo_root)
    cleaned_up = False
    cleanup_error = ""
    if cleanup and wt_path.exists():
        try:
            remove_subtask_worktree(
                repo_root,
                parent_id,
                subtask_id,
                worktree_root=wt_root,
                delete_branch=True,
            )
            cleaned_up = True
        except Exception as exc:
            cleanup_error = str(exc)

    res: dict[str, Any] = {
        "status": "merged",
        "merge_commit": merge_commit,
        "branch": branch,
        "target_branch": dest_branch,
        "worktree_path": "" if cleaned_up else (str(wt_path) if wt_path.exists() else ""),
        "cleaned_up": cleaned_up,
    }
    if cleanup_error:
        res["cleanup_error"] = cleanup_error
    return res


def remove_subtask_worktree(
    repo_dir: str | Path,
    parent_id: str,
    subtask_id: str,
    *,
    worktree_root: str | Path | None = None,
    delete_branch: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    repo_root = _resolve_repo_root(repo_dir)
    branch = branch_name_for(parent_id, subtask_id)
    wt_root = _resolve_worktree_root(repo_root, worktree_root)
    wt_path = worktree_dir_for(repo_root, parent_id, subtask_id, worktree_root=wt_root)
    wt_key = str(wt_path)

    existing = {str(Path(it["path"]).resolve()): it for it in list_worktrees(repo_root)}
    removed_wt = False
    if wt_path.exists():
        entry = existing.get(wt_key)
        if entry is None:
            raise WorktreeError(f"refusing to remove unregistered directory: {wt_path}")
        if entry.get("branch") != branch:
            raise WorktreeError(
                f"refusing to remove worktree bound to branch {entry.get('branch')!r}, expected {branch!r}"
            )
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(wt_key)
        _run_git(args, repo_root, check=True)
        removed_wt = True
    else:
        _run_git(["worktree", "prune"], repo_root)

    deleted_branch = False
    if delete_branch and _branch_exists(repo_root, branch):
        flag = "-D" if force else "-d"
        _run_git(["branch", flag, branch], repo_root, check=True)
        deleted_branch = True

    return {
        "status": "removed",
        "worktree_path": wt_key,
        "branch": branch,
        "removed_worktree": removed_wt,
        "deleted_branch": deleted_branch,
    }
