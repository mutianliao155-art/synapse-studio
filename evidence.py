"""Verifiable artifact hashing, test receipt validation, and merge gate checks."""
import hashlib
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_ARTIFACTS = 50
ARTIFACT_KINDS = ("file", "report", "patch", "build", "note")
HEX64 = re.compile(r"^[0-9a-f]{64}$", re.I)


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid ISO timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sha256_file(path: Path):
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_ARTIFACT_BYTES:
                raise ValueError(f"artifact exceeds size limit ({MAX_ARTIFACT_BYTES} bytes)")
            h.update(chunk)
    return h.hexdigest(), size


def _check_path_syntax(path_str: str):
    if not isinstance(path_str, str) or not path_str.strip() or "\x00" in path_str:
        raise ValueError("invalid artifact path")
    s = path_str.strip()
    if s.startswith("\\\\") or s.startswith("//"):
        raise ValueError("UNC or network paths are forbidden for artifacts")
    if ".." in Path(s).parts:
        raise ValueError("path traversal is forbidden for artifacts")
    return s


def _is_reparse_or_link(p: Path) -> bool:
    if p.is_symlink() or getattr(p, "is_junction", lambda: False)():
        return True
    try:
        lst = os.lstat(p)
    except OSError:
        return False
    attrs = getattr(lst, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(attrs & reparse_flag)


def _check_no_link_components(base: Path, rel_parts: tuple[str, ...]) -> None:
    cur = base
    for part in rel_parts:
        cur = cur / part
        if _is_reparse_or_link(cur):
            raise ValueError("artifact path cannot contain a symlink or junction")


def _get_open_fd_final_path(fd: int) -> Path:
    if os.name == "nt":
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetFinalPathNameByHandleW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
        k32.GetFinalPathNameByHandleW.restype = ctypes.c_uint32
        buf_len = 512
        buf = ctypes.create_unicode_buffer(buf_len)
        needed = k32.GetFinalPathNameByHandleW(ctypes.c_void_p(handle), buf, buf_len, 0)
        if needed == 0:
            raise ValueError("unable to verify kernel path of open file handle")
        if needed >= buf_len:
            buf = ctypes.create_unicode_buffer(needed + 2)
            needed2 = k32.GetFinalPathNameByHandleW(ctypes.c_void_p(handle), buf, needed + 2, 0)
            if needed2 == 0 or needed2 >= needed + 2:
                raise ValueError("unable to verify kernel path of open file handle")
        raw = buf.value
        if raw.startswith("\\\\?\\UNC\\"):
            raise ValueError("UNC or network paths are forbidden")
        if raw.startswith("\\\\?\\"):
            raw = raw[4:]
        return Path(raw)
    proc_fd = Path(f"/proc/self/fd/{fd}")
    if proc_fd.exists():
        return Path(os.readlink(str(proc_fd))).resolve()
    import fcntl
    f_getpath = getattr(fcntl, "F_GETPATH", None)
    if f_getpath is not None:
        raw = fcntl.fcntl(fd, f_getpath, b"\x00" * 1024).split(b"\x00", 1)[0]
        return Path(os.fsdecode(raw)).resolve()
    raise ValueError("unable to verify kernel path of open file handle on this platform")


def verify_open_fd_within_roots(fd: int, allowed_roots, *, expected_path: Path | None = None) -> Path:
    """Verify an already-open file descriptor's kernel path resides inside allowed_roots (defeats TOCTOU junction swaps)."""
    roots = [Path(r).resolve() for r in allowed_roots]
    if not roots:
        raise ValueError("allowed_roots required")
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_nlink", 1) > 1:
        raise ValueError("opened file must be a regular non-hardlinked local file")
    final_path = _get_open_fd_final_path(fd)
    norm_final = os.path.normcase(str(final_path))
    in_root = False
    for r in roots:
        norm_r = os.path.normcase(str(r))
        if norm_final == norm_r or norm_final.startswith(norm_r + os.sep):
            in_root = True
            break
    if not in_root:
        raise ValueError("opened file handle resolved outside allowed workspace")
    if expected_path is not None:
        norm_exp = os.path.normcase(str(expected_path))
        if norm_final != norm_exp:
            raise ValueError("opened file handle diverged from verified path (possible TOCTOU swap)")
    return final_path


def resolve_safe_file(path_str: str, allowed_roots):
    s = _check_path_syntax(path_str)
    raw_roots = [Path(r) for r in allowed_roots]
    roots = [r.resolve() for r in raw_roots]
    if not roots:
        raise ValueError("allowed_roots required")
    raw = Path(s)
    if not raw.is_absolute():
        candidate = roots[0] / raw
        _check_no_link_components(roots[0], raw.parts)
    else:
        candidate = raw
        if _is_reparse_or_link(candidate):
            raise ValueError("artifact path cannot contain a symlink or junction")
        for base in (*roots, *raw_roots):
            try:
                rel = candidate.relative_to(base)
            except ValueError:
                continue
            _check_no_link_components(base, rel.parts)
            break
    resolved = candidate.resolve(strict=True)
    if not any(resolved.is_relative_to(r) for r in roots):
        raise ValueError("artifact path outside allowed workspace")
    if not resolved.is_file() or resolved.stat().st_nlink > 1:
        raise ValueError("artifact must be a regular local file")
    return resolved


def verify_artifacts(raw_artifacts, *, allowed_roots=None):
    if raw_artifacts is None:
        return [], []
    if not isinstance(raw_artifacts, list) or len(raw_artifacts) > MAX_ARTIFACTS:
        raise ValueError("invalid artifacts")
    raw_paths = []
    entries = []
    now = utc_now_iso()
    for item in raw_artifacts:
        if isinstance(item, str):
            s = _check_path_syntax(item)
            raw_paths.append(s)
            if allowed_roots:
                try:
                    resolved = resolve_safe_file(s, allowed_roots)
                except FileNotFoundError:
                    entries.append(dict(
                        path=s, kind="note", sha256=None, size=None,
                        verified_at=None, status="unverified",
                    ))
                    continue
                digest, size = _sha256_file(resolved)
                entries.append(dict(
                    path=s, resolved_path=str(resolved), kind="file",
                    sha256=digest, size=size, verified_at=now, status="verified",
                ))
            else:
                entries.append(dict(
                    path=s, kind="note", sha256=None, size=None,
                    verified_at=None, status="unverified",
                ))
        elif isinstance(item, dict):
            s = _check_path_syntax(item.get("path", ""))
            kind = item.get("kind", "file")
            if kind not in ARTIFACT_KINDS:
                raise ValueError(f"unsupported artifact kind: {kind}")
            expected = item.get("sha256")
            if expected is not None:
                if not isinstance(expected, str) or not HEX64.match(expected.strip()):
                    raise ValueError("artifact sha256 must be a 64-character hex string")
                expected = expected.strip().lower()
            raw_paths.append(s)
            if not allowed_roots:
                raise ValueError("structured artifact verification requires station workspace")
            try:
                resolved = resolve_safe_file(s, allowed_roots)
            except FileNotFoundError as exc:
                raise ValueError(f"artifact missing: {s}") from exc
            digest, size = _sha256_file(resolved)
            if expected is not None and digest != expected:
                raise ValueError(f"artifact sha256 mismatch for {s}")
            entries.append(dict(
                path=s, resolved_path=str(resolved), kind=kind,
                sha256=digest, size=size, verified_at=now, status="verified",
            ))
        else:
            raise ValueError("invalid artifacts")
    return raw_paths, entries


def verify_test_receipt(raw, *, allowed_roots=None, dispatched_at=None, outcome="deliver"):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("test_receipt must be a JSON object")
    cmd = raw.get("command", "")
    if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd or len(cmd.strip()) > 500:
        raise ValueError("test_receipt command required")
    cmd = cmd.strip()
    exit_code = raw.get("exit_code")
    passed = raw.get("passed", 0)
    failed = raw.get("failed", 0)
    if type(exit_code) is not int:
        raise ValueError("test_receipt exit_code must be an integer")
    if type(passed) is not int or passed < 0 or type(failed) is not int or failed < 0:
        raise ValueError("test_receipt passed/failed must be non-negative integers")
    finished_raw = raw.get("finished_at")
    finished_dt = _parse_iso(finished_raw) if finished_raw is not None else datetime.now(timezone.utc)
    finished_iso = finished_dt.isoformat()

    report_path = raw.get("report_path")
    report_sha = raw.get("report_sha256")
    resolved_report = None
    if report_sha is not None:
        if not isinstance(report_sha, str) or not HEX64.match(report_sha.strip()):
            raise ValueError("test_receipt report_sha256 must be a 64-character hex string")
        report_sha = report_sha.strip().lower()
    if report_path is not None:
        report_path = _check_path_syntax(report_path)
        if not allowed_roots:
            raise ValueError("test_receipt report_path verification requires station workspace")
        try:
            resolved_report = resolve_safe_file(report_path, allowed_roots)
        except FileNotFoundError as exc:
            raise ValueError(f"test report missing: {report_path}") from exc
        actual_sha, _ = _sha256_file(resolved_report)
        if report_sha is not None and actual_sha != report_sha:
            raise ValueError(f"test report sha256 mismatch for {report_path}")
        report_sha = actual_sha

    if exit_code != 0 or failed > 0:
        status = "failed"
    elif dispatched_at and finished_dt < _parse_iso(dispatched_at):
        status = "stale"
    else:
        status = "passed"

    if outcome == "deliver" and status != "passed":
        raise ValueError(f"deliver requires passing fresh test_receipt (got {status})")

    return dict(
        command=cmd,
        exit_code=exit_code,
        passed=passed,
        failed=failed,
        finished_at=finished_iso,
        report_path=report_path,
        resolved_report=str(resolved_report) if resolved_report else None,
        report_sha256=report_sha,
        status=status,
    )


def revalidate_evidence(task, *, allowed_roots=None):
    evidence = task.get("evidence") or {}
    issues = []
    checked_artifacts = []
    for entry in evidence.get("artifacts", []):
        cur = dict(entry)
        if cur.get("status") == "verified" and allowed_roots:
            target = cur.get("resolved_path") or cur.get("path")
            try:
                resolved = resolve_safe_file(target, allowed_roots)
                digest, size = _sha256_file(resolved)
            except FileNotFoundError:
                cur["status"] = "missing"
                issues.append(f"产物缺失：{cur.get('path')}")
            except Exception as exc:
                cur["status"] = "missing"
                issues.append(f"产物不可读（{cur.get('path')}）：{exc}")
            else:
                if digest != cur.get("sha256"):
                    cur["status"] = "mismatch"
                    cur["actual_sha256"] = digest
                    issues.append(f"产物已被修改（sha256 不匹配）：{cur.get('path')}")
                else:
                    cur["size"] = size
        checked_artifacts.append(cur)

    tr = evidence.get("test_receipt")
    checked_tr = dict(tr) if isinstance(tr, dict) else None
    if checked_tr is not None:
        if checked_tr.get("exit_code") != 0 or checked_tr.get("failed", 0) > 0:
            checked_tr["status"] = "failed"
            issues.append(f"测试未通过（exit_code={checked_tr.get('exit_code')}, failed={checked_tr.get('failed')}）")
        elif task.get("dispatched_at") and checked_tr.get("finished_at"):
            try:
                if _parse_iso(checked_tr["finished_at"]) < _parse_iso(task["dispatched_at"]):
                    checked_tr["status"] = "stale"
                    issues.append("测试报告早于本次派发时间")
            except ValueError:
                checked_tr["status"] = "stale"
                issues.append("测试报告时间无效")
        if checked_tr.get("report_path") and allowed_roots:
            target = checked_tr.get("resolved_report") or checked_tr["report_path"]
            try:
                resolved = resolve_safe_file(target, allowed_roots)
                digest, _ = _sha256_file(resolved)
            except Exception:
                checked_tr["status"] = "tampered"
                issues.append(f"测试报告缺失或不可读：{checked_tr['report_path']}")
            else:
                if checked_tr.get("report_sha256") and digest != checked_tr["report_sha256"]:
                    checked_tr["status"] = "tampered"
                    issues.append(f"测试报告已被修改：{checked_tr['report_path']}")

    has_verified = any(a.get("status") == "verified" for a in checked_artifacts) or (
        checked_tr is not None and checked_tr.get("status") == "passed"
    )
    return dict(
        ok=not issues,
        has_verified_evidence=has_verified,
        artifacts=checked_artifacts,
        test_receipt=checked_tr,
        issues=issues,
        verified_at=utc_now_iso(),
    )
