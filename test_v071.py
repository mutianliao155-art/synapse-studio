"""Tests for v0.7.1: hardening fixes from v0.7.0 independent audit (P1 + 3 P2)."""
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import audit as audit_mod
from audit import compact_station_ledger, export_audit_bundle, station_health_check
from cli import run_cli
from registry import Agent
from station import Station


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


def _make_redirect(link_path: Path, target_dir: Path) -> None:
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"mklink /J failed: {proc.stderr or proc.stdout}")
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


class TestV071Hardening(unittest.TestCase):
    def test_p1_backup_sidecar_hardlink_rejected_zero_write(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "station"
            Station.create(root)
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("Dev", "manual", ["dev"], ["code"]))
                st.relay.submit("Dev", "P1", "backup sidecar test")
                bdir = st.backup()

                # Create an external file and hardlink it as tasks.sqlite-wal inside the backup dir
                ext_wal = base / "external_wal_bait.bin"
                ext_wal.write_bytes(b"fake-wal-content")
                wal_link = bdir / "tasks.sqlite-wal"
                os.link(ext_wal, wal_link)
                self.assertGreater(wal_link.stat().st_nlink, 1)

                before_snap = _snapshot_tree(bdir)
                report = station_health_check(st, verify_backups=True)
                after_snap = _snapshot_tree(bdir)

                self.assertFalse(report["ok"])
                self.assertEqual(report["backups"]["total"], 1)
                self.assertEqual(report["backups"]["checked"], 1)
                self.assertEqual(report["backups"]["healthy"], 0)
                self.assertEqual(report["backups"]["unhealthy"], 1)
                self.assertIn("sidecar", report["backups"]["items"][0]["error"])
                # Strictly zero writes (no -shm or any other file created/modified in backup dir)
                self.assertEqual(before_snap, after_snap)

    def test_p2_1_export_mid_flight_junction_swap_zero_write(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "station"
            outside = base / "outside_target"
            outside.mkdir()
            Station.create(root)
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("Dev", "manual", ["dev"], ["code"]))
                st.relay.submit("Dev", "P2-1", "export junction swap test")

                real_build = audit_mod.build_audit_report

                def _swap_during_build(*args, **kwargs):
                    rep = real_build(*args, **kwargs)
                    exp_dir = st.root / "exports"
                    shutil.rmtree(exp_dir)
                    _make_redirect(exp_dir, outside)
                    return rep

                with patch.object(audit_mod, "build_audit_report", side_effect=_swap_during_build):
                    with self.assertRaises(ValueError):
                        export_audit_bundle(st, fmt="markdown")

                # Target directory must receive ZERO writes / temp files
                self.assertEqual(list(outside.iterdir()), [])
                # No leftover staging files in station.root
                leftover = list(st.root.glob(".audit_stage_*"))
                self.assertEqual(leftover, [])

    def test_p2_2_compact_rejects_when_wal_checkpoint_busy(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "station"
            Station.create(root)
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("Dev", "manual", ["dev"], ["code"]))
                st.relay.submit("Dev", "P2-2", "initial task")

                db_path = st.root / "data" / "tasks.sqlite"
                reader = sqlite3.connect(str(db_path), isolation_level=None)
                try:
                    # Hold an open read transaction snapshot on the older WAL state
                    reader.execute("BEGIN")
                    reader.execute("SELECT COUNT(*) FROM relay_tasks").fetchall()

                    # Write a new task so WAL advances past the reader's snapshot
                    st.relay.submit("Dev", "P2-2", "second task while reader active")

                    with self.assertRaises(RuntimeError) as ctx:
                        compact_station_ledger(st, user_key=key)
                    self.assertIn("busy", str(ctx.exception).lower())
                finally:
                    reader.execute("ROLLBACK")
                    reader.close()

                # Once reader releases its snapshot, compaction must succeed cleanly
                res = compact_station_ledger(st, user_key=key)
                self.assertTrue(res["ok"])
                self.assertFalse(res["checkpoint_busy"])
                self.assertTrue(res["integrity_ok"])

            # Also verify CLI compact --confirm fails cleanly when a reader holds WAL open
            db_path = root / "data" / "tasks.sqlite"
            reader2 = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                reader2.execute("BEGIN")
                reader2.execute("SELECT COUNT(*) FROM relay_tasks").fetchall()
                with Station(root, key, skip_reset=True) as st2:
                    st2.relay.submit("Dev", "P2-2", "third task for cli busy test")
                with self.assertRaises(RuntimeError) as ctx2:
                    run_cli(["--station", str(root), "compact", "--confirm"])
                self.assertIn("busy", str(ctx2.exception).lower())
            finally:
                reader2.execute("ROLLBACK")
                reader2.close()

            cli_res = run_cli(["--station", str(root), "compact", "--confirm"])
            self.assertTrue(cli_res["ok"])
            self.assertFalse(cli_res["checkpoint_busy"])

    def test_p2_3_health_checks_all_backups_beyond_20(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "station"
            Station.create(root)
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("Dev", "manual", ["dev"], ["code"]))
                st.relay.submit("Dev", "P2-3", "many backups test")

                # Create 1 healthy template backup and clone it into 22 backups with staggered mtimes
                seed_bdir = st.backup()
                backups_dir = st.root / "backups"

                # Make the oldest backup (#00) corrupted
                oldest = backups_dir / "20250101-000000-00"
                shutil.copytree(seed_bdir, oldest)
                (oldest / "tasks.sqlite").write_bytes(b"corrupted-sqlite-header")
                os.utime(oldest, (1700000000, 1700000000))

                # Create 20 more healthy newer backups (plus seed_bdir = 22 total)
                for idx in range(1, 21):
                    dst = backups_dir / f"20260101-000000-{idx:02d}"
                    shutil.copytree(seed_bdir, dst)
                    ts = 1750000000 + idx * 10
                    os.utime(dst, (ts, ts))

                report = station_health_check(st, verify_backups=True)
                self.assertFalse(report["ok"])
                self.assertEqual(report["backups"]["total"], 22)
                self.assertEqual(report["backups"]["checked"], 22)
                self.assertEqual(report["backups"]["healthy"], 21)
                self.assertEqual(report["backups"]["unhealthy"], 1)
                bad_names = [it["name"] for it in report["backups"]["items"] if not it["ok"]]
                self.assertEqual(bad_names, ["20250101-000000-00"])


if __name__ == "__main__":
    unittest.main()
