"""Regression tests for v0.6.2: bounded retry & strict zero-write refusal on sidecar-free snapshot drift."""
import hashlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cli import run_cli
from registry import Agent
from station import Station, _open_readonly_db


def _snapshot_tree(root: Path) -> dict:
    snap = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file():
            st = p.stat()
            snap[rel] = (st.st_size, st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        elif p.is_dir():
            snap[rel + "/"] = ("dir",)
    return snap


class TestV062SnapshotDriftBoundary(unittest.TestCase):
    def test_transient_commit_and_close_drift_retries_cleanly_without_wal_shm(self):
        """If a writer commits and closes between read_bytes() and post-read stat(),
        _open_readonly_db retries and succeeds with strictly zero WAL/SHM creation."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            Station.create(root)
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("Alpha", "manual", ["dev"], ["code"]))
                st.registry.add(Agent("Beta", "manual", ["review"], ["audit"]))
                st.registry.add(Agent("Gamma", "manual", ["signoff"], ["verify"]))
                t1 = st.relay.submit("Alpha", "P", "初版任务")

            db_path = (root / "data/tasks.sqlite").resolve()
            orig_read_bytes = Path.read_bytes
            injected = {"done": False}
            t2_holder = {}

            def read_bytes_with_single_commit_and_close(self_path):
                raw = orig_read_bytes(self_path)
                if self_path.resolve() == db_path and not injected["done"]:
                    injected["done"] = True
                    # Simulate a writer opening, committing a new task, and cleanly closing right before 2nd stat()
                    with Station(root, key) as w:
                        t2_holder["id"] = w.relay.submit("Alpha", "P", "并发提交后关闭任务")["id"]
                return raw

            with patch.object(Path, "read_bytes", read_bytes_with_single_commit_and_close):
                out = run_cli([
                    "--station", str(root),
                    "workflow-apply", t1["id"],
                    "--template", "dev-review-signoff",
                    "--role", "developer=Alpha",
                    "--role", "reviewer=Beta",
                    "--role", "auditor=Gamma",
                    "--dry-run",
                ])

            self.assertTrue(out["dry_run"])
            self.assertTrue(injected["done"])
            self.assertIn("id", t2_holder)
            # Strictly NO -wal or -shm created on disk!
            self.assertFalse((root / "data/tasks.sqlite-wal").exists())
            self.assertFalse((root / "data/tasks.sqlite-shm").exists())

            # And the retry captured the newly committed task cleanly
            before = _snapshot_tree(root)
            listed = run_cli(["--station", str(root), "list"])
            self.assertEqual(len(listed["tasks"]), 2)
            self.assertEqual(_snapshot_tree(root), before)

    def test_persistent_sidecar_free_drift_raises_without_creating_wal_shm(self):
        """If all 3 snapshot attempts observe sidecar-free stat drift, _open_readonly_db
        must raise RuntimeError rather than falling back to ?mode=ro and creating WAL/SHM."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            Station.create(root)
            db_path = (root / "data/tasks.sqlite").resolve()
            before = _snapshot_tree(root)

            orig_stat = Path.stat
            counter = {"n": 0}

            class _FakeStat:
                def __init__(self, real, mtime_ns):
                    self.st_size = real.st_size
                    self.st_mtime_ns = mtime_ns
                    self.st_mode = real.st_mode
                    self.st_nlink = real.st_nlink

            def drifting_stat(self_path, *args, **kwargs):
                real = orig_stat(self_path, *args, **kwargs)
                if self_path == db_path:
                    counter["n"] += 1
                    return _FakeStat(real, real.st_mtime_ns + counter["n"] * 1000)
                return real

            with patch.object(Path, "stat", drifting_stat):
                with self.assertRaises(RuntimeError):
                    _open_readonly_db(db_path)

            # Exactly 3 attempts (2 stat calls per attempt = 6 calls), zero sidecars created, tree unchanged
            self.assertEqual(counter["n"], 6)
            self.assertFalse((root / "data/tasks.sqlite-wal").exists())
            self.assertFalse((root / "data/tasks.sqlite-shm").exists())
            self.assertEqual(_snapshot_tree(root), before)


if __name__ == "__main__":
    unittest.main()
