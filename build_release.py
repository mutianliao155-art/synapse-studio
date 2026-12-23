"""Deterministic portable ZIP release packager for Synapse Studio (stdlib-only)."""
import argparse
import hashlib
import sys
import zipfile
from pathlib import Path

from install import FILES

ROOT = Path(__file__).resolve().parent
EXTRA_RELEASE_FILES = (
    "Install.cmd",
    "install.py",
    "pyproject.toml",
    "CHANGELOG.md",
    "profiles/minimal.example.json",
    "profiles/personal.example.json",
    "profiles/office.example.json",
    "examples/cli_bridge.py",
    "examples/cli_allowlist.example.json",
)
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def collect_release_files(src: Path = ROOT) -> list[Path]:
    rel_names = sorted(set(FILES) | set(EXTRA_RELEASE_FILES))
    out: list[Path] = []
    for name in rel_names:
        p = src / name
        if not p.is_file():
            raise FileNotFoundError(f"missing release file: {name}")
        if p.name.endswith(".private.json") or p.suffix in (".sqlite", ".db"):
            raise ValueError(f"refusing to package private/database file: {name}")
        out.append(p)
    return out


def build_portable_zip(out_dir: Path, *, version: str = "1.1.1", src: Path = ROOT) -> dict:
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    files = collect_release_files(src)

    archive_root = f"synapse-studio-v{version}"
    zip_path = out_dir / f"{archive_root}-portable.zip"
    sha_path = out_dir / f"{archive_root}-portable.zip.sha256"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fpath in files:
            rel = fpath.relative_to(src).as_posix()
            info = zipfile.ZipInfo(f"{archive_root}/{rel}", date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, fpath.read_bytes())

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    return {
        "zip_path": str(zip_path),
        "sha256_path": str(sha_path),
        "sha256": digest,
        "bytes": zip_path.stat().st_size,
        "file_count": len(files),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build deterministic portable Synapse Studio ZIP.")
    parser.add_argument("--version", default="1.1.1")
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    res = build_portable_zip(args.out_dir, version=args.version)
    print(f"Built {res['zip_path']} ({res['file_count']} files, {res['bytes']} bytes)")
    print(f"SHA-256: {res['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
