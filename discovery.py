"""Local Windows file metadata only. No directory traversal or client execution."""
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path, PureWindowsPath

TOOLS = {
    "Git": ("git",), "Node.js": ("node",),
    "Codex": ("codex",), "Claude Code": ("claude",), "Gemini CLI": ("gemini",),
    "反重力": ("agy", "antigravity"), "DSH": ("dsh", "DeepSeek Harness"),
    "Cursor": ("cursor",), "Ollama": ("ollama",),
}
COMMON = {
    "LOCALAPPDATA": ("Programs/Cursor", "Programs/Antigravity", "Programs/Ollama", "Microsoft/WinGet/Links"),
    "APPDATA": ("npm",),
    "USERPROFILE": (".local/bin", ".cargo/bin", "scoop/shims"),
    "ProgramFiles": ("Git/cmd", "nodejs", "DeepSeek Harness", "Antigravity"),
}


def local_drive(drive):
    # Query the DOS mapping, without opening a volume or touching mapped shares.
    import ctypes
    buffer = ctypes.create_unicode_buffer(2048)
    ok = ctypes.windll.kernel32.QueryDosDeviceW(drive, buffer, len(buffer))
    return bool(ok and buffer.value.startswith("\\Device\\HarddiskVolume")
                and buffer.value.removeprefix("\\Device\\HarddiskVolume").isdigit())


def safe_absolute(raw):
    p = PureWindowsPath(raw)
    return (p.is_absolute() and len(p.drive) == 2 and p.drive[0].isascii()
            and p.drive[0].isalpha() and ".." not in p.parts and "\x00" not in raw
            and not any(part.endswith((" ", ".")) or ":" in part or
                        (os.path.isreserved(part) if hasattr(os.path, "isreserved") else PureWindowsPath(part).is_reserved()) for part in p.parts[1:]))


def _normalize_target(target):
    if target.startswith("\\\\?\\UNC\\"):
        return ""
    if target.startswith("\\\\?\\") and len(target) >= 6 and target[5] == ":":
        return target[4:]
    return target


def probe(path):
    try:
        meta = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except (OSError, ValueError):
        return "blocked"
    if stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400:
        try:
            target = _normalize_target(os.path.realpath(path, strict=True))
            if not target or not safe_absolute(target):
                return "blocked"
            if not local_drive(PureWindowsPath(target).drive):
                return "blocked"
            meta = os.stat(target)
        except (OSError, ValueError):
            return "blocked"
    if stat.S_ISDIR(meta.st_mode):
        return "dir"
    return "file" if stat.S_ISREG(meta.st_mode) else "blocked"


def roots(env):
    for key in ("SYNAPSE_AGENT_DIRS", "PATH"):
        for raw in env.get(key, "").split(";"):
            if raw:
                yield raw.strip('"'), key
    for key, suffixes in COMMON.items():
        if env.get(key):
            for suffix in suffixes:
                yield str(PureWindowsPath(env[key]) / suffix), "common"


def discover(env=None):
    env = os.environ if env is None else env
    runtime = dict(system=sys.platform, python=sys.version.split()[0],
                   sqlite=sqlite3.sqlite_version, bits=64 if sys.maxsize > 2**32 else 32)
    hits, blocked, drives, seen = {}, set(), {}, set()
    skipped = 0
    if os.name != "nt":
        blocked.update(TOOLS)
    else:
        cwd = Path.cwd()
        for index, (raw, source) in enumerate(roots(env)):
            if index >= 256:
                skipped += 1
                break
            if not safe_absolute(raw):
                skipped += 1
                continue
            path = Path(raw)
            if path in seen:
                continue
            seen.add(path)
            if path.drive not in drives:
                drives[path.drive] = local_drive(path.drive)
            if not drives[path.drive] or path == cwd:
                skipped += 1
                continue
            # Inspect every ancestor before touching the next component.
            for parent in [*reversed(path.parents), path]:
                kind = probe(parent)
                if kind != "dir":
                    if kind != "absent":
                        skipped += 1
                    break
            else:
                for name, aliases in TOOLS.items():
                    if name in hits:
                        continue
                    for filename in (a + ext for a in aliases for ext in (".exe", ".cmd", ".bat")):
                        kind = probe(path / filename)
                        if kind == "file":
                            hits[name] = dict(file=filename, source=source)
                            break
                        if kind == "blocked":
                            blocked.add(name)
    rows = [dict(name=name, agent=name not in ("Git", "Node.js"),
                 status="found" if name in hits else "unknown" if skipped or name in blocked else "missing",
                 **hits.get(name, {})) for name in TOOLS]
    return dict(runtime=runtime, skipped=skipped, tools=rows)


if __name__ == "__main__":
    print(json.dumps(discover(), ensure_ascii=False, indent=2))
