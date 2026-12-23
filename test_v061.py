"""Regression tests for v0.6.1: non-resetting CLI workflow-apply (P1) and strictly zero-write --dry-run (P2)."""
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from cli import run_cli as cli_run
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


def _make_station_with_running_plan(root: Path):
    """Create a station with:
    - parent task (approved plan, running child with active_dispatch)
    - unrelated fresh task (eligible for workflow-apply)
    Returns (parent_id, child_id, dispatch_id, fresh_id).
    """
    Station.create(root)
    key = object()
    with Station(root, key) as st:
        st.registry.add(Agent("Alpha", "manual", ["dev"], ["code"]))
        st.registry.add(Agent("Beta", "manual", ["review"], ["audit"]))
        st.registry.add(Agent("Gamma", "manual", ["signoff"], ["verify"]))
        parent = st.relay.submit("Alpha", "P", "已批准主线任务")
        fresh = st.relay.submit("Alpha", "P", "独立新任务")
        plan = {
            "summary": "existing approved plan",
            "max_concurrent": 1,
            "subtasks": [
                {"key": "s1", "title": "步骤一", "assignee": "Alpha", "depends_on": []},
                {"key": "s2", "title": "步骤二", "assignee": "Beta", "depends_on": ["s1"]},
            ],
        }
        updated_parent = st.relay.set_plan(parent["id"], plan)
        _, subtasks = st.relay.approve_plan(parent["id"], user_key=key, expected_sha256=updated_parent["plan_sha256"])
        child_id = subtasks[0]["id"]
        st.relay.change(child_id, "Alpha", "authorize", user_key=key)
        st.dispatcher.dispatch(child_id, "Alpha", user_key=key)
        child_after = st.relay.resume(resume_id=child_id)
        dispatch_id = child_after["active_dispatch"]
        assert child_after["state"] == "running"
        assert dispatch_id
    return parent["id"], child_id, dispatch_id, fresh["id"]


class TestV061Fixes(unittest.TestCase):
    def test_p1_cli_workflow_apply_rejected_locked_plan_does_not_reset_ledger(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            parent_id, child_id, dispatch_id, _ = _make_station_with_running_plan(root)

            # Applying workflow to an approved/locked parent MUST fail AND MUST NOT reset running tasks
            with self.assertRaises(ValueError):
                cli_run([
                    "--station", str(root),
                    "workflow-apply", parent_id,
                    "--template", "dev-review-signoff",
                    "--role", "developer=Alpha",
                    "--role", "reviewer=Beta",
                    "--role", "auditor=Gamma",
                ])

            with Station(root, object(), inspect_only=True) as ro:
                rows = {
                    json.loads(r[0])["id"]: json.loads(r[0])
                    for r in ro.reader.execute("SELECT body FROM relay_tasks").fetchall()
                }
                self.assertEqual(rows[parent_id]["plan_status"], "approved")
                self.assertEqual(rows[child_id]["state"], "running")
                self.assertEqual(rows[child_id]["active_dispatch"], dispatch_id)

    def test_p1_cli_workflow_apply_unrelated_task_preserves_other_running_tasks(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            parent_id, child_id, dispatch_id, fresh_id = _make_station_with_running_plan(root)

            # Valid workflow-apply on unrelated fresh task MUST succeed without pausing other running tasks
            out = cli_run([
                "--station", str(root),
                "workflow-apply", fresh_id,
                "--template", "dev-review-signoff",
                "--role", "developer=Alpha",
                "--role", "reviewer=Beta",
                "--role", "auditor=Gamma",
            ])
            self.assertEqual(out["plan_status"], "draft")
            self.assertEqual(len(out["plan"]["subtasks"]), 3)

            with Station(root, object(), inspect_only=True) as ro:
                rows = {
                    json.loads(r[0])["id"]: json.loads(r[0])
                    for r in ro.reader.execute("SELECT body FROM relay_tasks").fetchall()
                }
                self.assertEqual(rows[fresh_id]["plan_status"], "draft")
                self.assertEqual(rows[parent_id]["plan_status"], "approved")
                self.assertEqual(rows[child_id]["state"], "running")
                self.assertEqual(rows[child_id]["active_dispatch"], dispatch_id)

    def test_p1_cli_workflow_apply_coexists_with_live_open_station(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            Station.create(root)
            key = object()
            with Station(root, key) as live:
                live.registry.add(Agent("Alpha", "manual", ["dev"], ["code"]))
                live.registry.add(Agent("Beta", "manual", ["review"], ["audit"]))
                live.registry.add(Agent("Gamma", "manual", ["signoff"], ["verify"]))
                t_run = live.relay.submit("Alpha", "P", "运行中任务")
                live.relay.change(t_run["id"], "Alpha", "authorize", user_key=key)
                live.dispatcher.dispatch(t_run["id"], "Alpha", user_key=key)
                disp = live.relay.resume(resume_id=t_run["id"])
                t_fresh = live.relay.submit("Alpha", "P", "待套模板任务")

                # CLI workflow-apply while live Station holds lock.sqlite must succeed without reset
                out = cli_run([
                    "--station", str(root),
                    "workflow-apply", t_fresh["id"],
                    "--template", "parallel-audit",
                    "--role", "security=Alpha",
                    "--role", "quality=Beta",
                    "--role", "lead=Gamma",
                ])
                self.assertEqual(out["plan_status"], "draft")

                running_now = live.relay.resume(resume_id=t_run["id"])
                self.assertEqual(running_now["state"], "running")
                self.assertEqual(running_now["active_dispatch"], disp["active_dispatch"])

    def test_p2_closed_station_dry_run_is_strictly_zero_write(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            parent_id, _, _, fresh_id = _make_station_with_running_plan(root)

            # Cleanly closed station should have no -wal or -shm sidecars
            self.assertFalse((root / "data/tasks.sqlite-wal").exists())
            self.assertFalse((root / "data/tasks.sqlite-shm").exists())
            before = _snapshot_tree(root)

            # 1. Passing --dry-run preview: 0 new files, 0 mtime/hash changes
            out = cli_run([
                "--station", str(root),
                "workflow-apply", fresh_id,
                "--template", "dev-review-signoff",
                "--role", "developer=Alpha",
                "--role", "reviewer=Beta",
                "--role", "auditor=Gamma",
                "--dry-run",
            ])
            self.assertTrue(out["dry_run"])
            self.assertEqual(len(out["plan"]["subtasks"]), 3)
            self.assertEqual(_snapshot_tree(root), before)

            # 2. Failing --dry-run preview (locked target): still 0 new files, 0 mtime/hash changes
            with self.assertRaises(ValueError):
                cli_run([
                    "--station", str(root),
                    "workflow-apply", parent_id,
                    "--template", "dev-review-signoff",
                    "--role", "developer=Alpha",
                    "--role", "reviewer=Beta",
                    "--role", "auditor=Gamma",
                    "--dry-run",
                ])
            self.assertEqual(_snapshot_tree(root), before)

            # 3. Failing --dry-run preview (unknown template): still 0 new files, 0 mtime/hash changes
            with self.assertRaises(ValueError):
                cli_run([
                    "--station", str(root),
                    "workflow-apply", fresh_id,
                    "--template", "no-such-template",
                    "--role", "developer=Alpha",
                    "--dry-run",
                ])
            self.assertEqual(_snapshot_tree(root), before)

    def test_p2_live_station_dry_run_sees_uncheckpointed_wal_tasks(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            Station.create(root)
            key = object()
            with Station(root, key) as live:
                live.registry.add(Agent("Alpha", "manual", ["dev"], ["code"]))
                live.registry.add(Agent("Beta", "manual", ["review"], ["audit"]))
                live.registry.add(Agent("Gamma", "manual", ["signoff"], ["verify"]))
                # Created while station is still open (uncheckpointed in WAL)
                t_wal = live.relay.submit("Alpha", "P", "WAL实时任务")

                out = cli_run([
                    "--station", str(root),
                    "workflow-apply", t_wal["id"],
                    "--template", "roundtable-plan",
                    "--role", "architect=Alpha",
                    "--role", "challenger=Beta",
                    "--role", "coordinator=Gamma",
                    "--dry-run",
                ])
                self.assertTrue(out["dry_run"])
                self.assertEqual(out["task_id"], t_wal["id"])
                self.assertEqual(len(out["plan"]["subtasks"]), 3)

    def test_p2_closed_snapshot_isolated_from_concurrent_writer_and_journal_fallback(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            Station.create(root)
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("Alpha", "manual", ["dev"], ["code"]))
                t1 = st.relay.submit("Alpha", "P", "初始任务")

            # Open inspect_only snapshot on closed station, then concurrently write a new task
            with Station(root, object(), inspect_only=True) as ro:
                with Station(root, key) as writer:
                    writer.relay.submit("Alpha", "P", "并发新增任务")
                # In-memory snapshot stays valid, query-only, and never corrupts
                rows = ro.reader.execute("SELECT COUNT(*) FROM relay_tasks").fetchone()[0]
                self.assertEqual(rows, 1)
                with self.assertRaises(Exception):
                    ro.reader.execute("DELETE FROM relay_tasks")

            # Presence of -journal sidecar is detected by _has_sqlite_sidecars
            from station import _has_sqlite_sidecars
            db_path = root / "data/tasks.sqlite"
            self.assertFalse(_has_sqlite_sidecars(db_path))
            journal = db_path.with_name(db_path.name + "-journal")
            journal.write_bytes(b"")
            try:
                self.assertTrue(_has_sqlite_sidecars(db_path))
            finally:
                journal.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
