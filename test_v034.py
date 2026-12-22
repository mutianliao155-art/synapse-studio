"""Regression tests for v0.3.4 P1 fixes:
1. Unified Dispatcher-level live task mutex across Dispatcher, DagDispatcher, and Studio._dispatch_cli_async.
2. Legacy ledger acceptance-contract reconciliation in approve_plan() and _subtasks_match_plan().
"""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from adapters import CLI
from registry import Agent
from scheduler import DagDispatcher
from station import Station
from studio import Studio


def _make_station(tmp, *, runner):
    key = object()
    root = Path(tmp) / "station"
    Station.create(root)
    st = Station(root, key)
    st.dispatcher.adapters["cli"] = CLI(runner)
    st.registry.add(Agent("Alpha", "cli", ["dev"], ["code", "review"]))
    st.registry.add(Agent("Beta", "cli", ["dev"], ["code", "review"]))
    return st, key, root


def _make_plan(acceptance="unit tests pass"):
    return {
        "summary": "v034 test plan",
        "max_concurrent": 2,
        "subtasks": [
            {
                "key": "t1",
                "title": "Build module",
                "assignee": "Alpha",
                "depends_on": [],
                "acceptance": acceptance,
            },
        ],
    }


class TestV034DispatcherMutex(unittest.TestCase):
    def test_direct_dispatcher_vs_dag_mutex(self):
        """Direct station.dispatcher.dispatch() running a subtask must block DagDispatcher.start_parent()
        and prepare_dispatch()."""
        entered = threading.Event()
        release = threading.Event()
        active = 0
        peak = 0
        lock = threading.Lock()

        def blocking_runner(payload):
            nonlocal active, peak
            task = json.loads(payload)
            with lock:
                active += 1
                peak = max(peak, active)
            entered.set()
            release.wait(timeout=5)
            with lock:
                active -= 1
            return {
                "auto_result": {
                    "task_id": task["id"],
                    "actor": task["coordinator"],
                    "dispatch_id": task["dispatch_id"],
                    "outcome": "deliver",
                    "progress": 100,
                    "done": "ok",
                    "next_step": "",
                }
            }

        with tempfile.TemporaryDirectory() as tmp:
            st, key, _ = _make_station(tmp, runner=blocking_runner)
            try:
                parent = st.relay.submit("Alpha", "demo", "Parent")
                st.relay.set_plan(parent["id"], _make_plan())
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                sub_id = subs[0]["id"]

                # Direct Dispatcher.dispatch() holds sub_id -> DagDispatcher.start_parent() must refuse
                st.relay.change(sub_id, "Alpha", "authorize", user_key=key)
                t_direct = threading.Thread(
                    target=st.dispatcher.dispatch,
                    args=(sub_id, "Alpha"),
                    kwargs={"user_key": key},
                )
                t_direct.start()
                self.assertTrue(entered.wait(timeout=3))
                self.assertTrue(st.dispatcher.is_task_live(sub_id))

                dag = DagDispatcher(st, key, max_concurrent=2)
                with self.assertRaises(ValueError):
                    dag.start_parent(parent["id"])
                with self.assertRaises(ValueError):
                    st.dispatcher.prepare_dispatch(sub_id, "Alpha", user_key=key)

                release.set()
                t_direct.join(timeout=5)
                self.assertFalse(st.dispatcher.is_task_live(sub_id))
                self.assertEqual(peak, 1)
                dag.close()
            finally:
                st.close()

    def test_dag_worker_blocks_direct_dispatcher_and_prepare(self):
        """While DagDispatcher is actively running a subtask, direct Dispatcher.dispatch() and
        prepare_dispatch() must be rejected."""
        entered = threading.Event()
        release = threading.Event()
        runs = 0
        lock = threading.Lock()

        def blocking_runner(payload):
            nonlocal runs
            task = json.loads(payload)
            with lock:
                runs += 1
            entered.set()
            release.wait(timeout=5)
            return {
                "auto_result": {
                    "task_id": task["id"],
                    "actor": task["coordinator"],
                    "dispatch_id": task["dispatch_id"],
                    "outcome": "deliver",
                    "progress": 100,
                    "done": "done",
                    "next_step": "",
                }
            }

        with tempfile.TemporaryDirectory() as tmp:
            st, key, _ = _make_station(tmp, runner=blocking_runner)
            try:
                parent = st.relay.submit("Alpha", "demo", "Parent")
                st.relay.set_plan(parent["id"], _make_plan())
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                sub_id = subs[0]["id"]

                dag = DagDispatcher(st, key, max_concurrent=2)
                dag.start_parent(parent["id"])
                self.assertTrue(entered.wait(timeout=3))
                self.assertTrue(st.dispatcher.is_task_live(sub_id))

                with self.assertRaises(ValueError):
                    st.dispatcher.dispatch(sub_id, "Alpha", user_key=key)
                with self.assertRaises(ValueError):
                    st.dispatcher.prepare_dispatch(sub_id, "Alpha", user_key=key)

                release.set()
                deadline = time.time() + 5
                while time.time() < deadline and st.dispatcher.is_task_live(sub_id):
                    time.sleep(0.02)
                self.assertFalse(st.dispatcher.is_task_live(sub_id))
                self.assertEqual(runs, 1)
                dag.close()
            finally:
                st.close()

    def test_studio_dispatch_cli_async_single_lock_no_double_run(self):
        """Concurrent callers into Studio._dispatch_cli_async() must execute at most once (single lock)."""
        started = threading.Event()
        release = threading.Event()
        active = 0
        peak = 0
        total_runs = 0
        lock = threading.Lock()

        def blocking_runner(payload):
            nonlocal active, peak, total_runs
            task = json.loads(payload)
            with lock:
                active += 1
                total_runs += 1
                peak = max(peak, active)
            started.set()
            release.wait(timeout=5)
            with lock:
                active -= 1
            return {
                "auto_result": {
                    "task_id": task["id"],
                    "actor": task["coordinator"],
                    "dispatch_id": task["dispatch_id"],
                    "outcome": "deliver",
                    "progress": 100,
                    "done": "ok",
                    "next_step": "",
                }
            }

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            Station.create(ws)
            studio = Studio(Path(tmp) / "cfg")
            studio.run({"action": "open", "path": str(ws), "version": studio.version})
            try:
                st = studio.s
                st.dispatcher.adapters["cli"] = CLI(blocking_runner)
                st.registry.add(Agent("Alpha", "cli", ["dev"], ["code"]))
                task = st.relay.submit("Alpha", "demo", "Race Task")
                st.relay.change(task["id"], "Alpha", "authorize", user_key=studio.key)

                barrier = threading.Barrier(6)
                outcomes = []
                out_lock = threading.Lock()

                def racer():
                    barrier.wait()
                    try:
                        res = studio._dispatch_cli_async(st, task["id"], "Alpha", st.dispatcher.adapters["cli"])
                        with out_lock:
                            outcomes.append(("ok", res["dispatch_id"]))
                    except Exception as exc:
                        with out_lock:
                            outcomes.append(("err", str(exc)))

                threads = [threading.Thread(target=racer) for _ in range(6)]
                for th in threads:
                    th.start()
                self.assertTrue(started.wait(timeout=3))
                for th in threads:
                    th.join(timeout=5)
                release.set()

                deadline = time.time() + 5
                while time.time() < deadline and st.dispatcher.is_task_live(task["id"]):
                    time.sleep(0.02)

                oks = [o for o in outcomes if o[0] == "ok"]
                self.assertEqual(len(oks), 1, f"Expected exactly 1 async dispatch, got {outcomes}")
                self.assertEqual(peak, 1)
                self.assertEqual(total_runs, 1)
            finally:
                studio.close()


class TestV034AcceptanceReconciliation(unittest.TestCase):
    def test_legacy_ledger_acceptance_only_change_rejected(self):
        """Modifying ONLY a plan's acceptance criteria in a legacy ledger (with or without plan_sha256)
        must be rejected by approve_plan()."""
        with tempfile.TemporaryDirectory() as tmp:
            st, key, _ = _make_station(tmp, runner=lambda p: {})
            try:
                # Case 1: Legacy subtask (no plan_acceptance) + plan_sha256 cleared + acceptance modified
                p1 = st.relay.submit("Alpha", "demo", "Legacy Acceptance 1")
                st.relay.set_plan(p1["id"], _make_plan("old acceptance"))
                _, subs1 = st.relay.approve_plan(p1["id"], user_key=key)
                st.relay.pause_plan(p1["id"], reason="paused")

                row_p = json.loads(st.relay.db.execute("SELECT body FROM relay_tasks WHERE id=?", (p1["id"],)).fetchone()[0])
                row_p["plan"]["subtasks"][0]["acceptance"] = "NEW strict acceptance"
                row_p["plan_sha256"] = None
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(row_p), p1["id"]))

                row_s = json.loads(st.relay.db.execute("SELECT body FROM relay_tasks WHERE id=?", (subs1[0]["id"],)).fetchone()[0])
                row_s.pop("plan_acceptance", None)
                row_s["state"] = "pending"
                row_s["checkpoints"] = []
                row_s["next_step"] = "old acceptance"
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(row_s), subs1[0]["id"]))
                st.relay.db.commit()

                with self.assertRaises(ValueError):
                    st.relay.approve_plan(p1["id"], user_key=key)

                # Case 2: Subtask has plan_acceptance, was paused (next_step overwritten), plan_sha256 cleared, acceptance modified
                p2 = st.relay.submit("Alpha", "demo", "Legacy Acceptance 2")
                st.relay.set_plan(p2["id"], _make_plan("old acceptance v2"))
                _, subs2 = st.relay.approve_plan(p2["id"], user_key=key)
                st.relay.pause_plan(p2["id"], reason="paused")

                row_p2 = json.loads(st.relay.db.execute("SELECT body FROM relay_tasks WHERE id=?", (p2["id"],)).fetchone()[0])
                row_p2["plan"]["subtasks"][0]["acceptance"] = "mutated acceptance v2"
                row_p2["plan_sha256"] = None
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(row_p2), p2["id"]))

                row_s2 = json.loads(st.relay.db.execute("SELECT body FROM relay_tasks WHERE id=?", (subs2[0]["id"],)).fetchone()[0])
                row_s2["next_step"] = "恢复计划后继续"
                row_s2["checkpoints"] = [{"action": "pause"}]
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(row_s2), subs2[0]["id"]))
                st.relay.db.commit()

                with self.assertRaises(ValueError):
                    st.relay.approve_plan(p2["id"], user_key=key)

                # Case 3: Legacy subtask paused (next_step overwritten, no plan_acceptance) but plan_sha256 retained -> sha check catches acceptance tamper
                p3 = st.relay.submit("Alpha", "demo", "Legacy Acceptance 3")
                st.relay.set_plan(p3["id"], _make_plan("old acceptance v3"))
                _, subs3 = st.relay.approve_plan(p3["id"], user_key=key)
                st.relay.pause_plan(p3["id"], reason="paused")

                row_p3 = json.loads(st.relay.db.execute("SELECT body FROM relay_tasks WHERE id=?", (p3["id"],)).fetchone()[0])
                row_p3["plan"]["subtasks"][0]["acceptance"] = "mutated acceptance v3"
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(row_p3), p3["id"]))

                row_s3 = json.loads(st.relay.db.execute("SELECT body FROM relay_tasks WHERE id=?", (subs3[0]["id"],)).fetchone()[0])
                row_s3.pop("plan_acceptance", None)
                row_s3["next_step"] = "恢复计划后继续"
                row_s3["checkpoints"] = [{"action": "pause"}]
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(row_s3), subs3[0]["id"]))
                st.relay.db.commit()

                with self.assertRaises(ValueError):
                    st.relay.approve_plan(p3["id"], user_key=key)

                # Case 4: Unmodified paused plan still re-approves cleanly
                p4 = st.relay.submit("Alpha", "demo", "Valid Paused Plan")
                st.relay.set_plan(p4["id"], _make_plan("same acceptance"))
                st.relay.approve_plan(p4["id"], user_key=key)
                st.relay.pause_plan(p4["id"], reason="paused")
                t4, subs4 = st.relay.approve_plan(p4["id"], user_key=key)
                self.assertEqual(t4["plan_status"], "approved")
                self.assertEqual(len(subs4), 1)
            finally:
                st.close()


if __name__ == "__main__":
    unittest.main()
