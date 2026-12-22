"""Regression tests for v0.3.3 Dot 6-subagent adversarial audit fixes."""
import json
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from registry import Agent
from roundtable import format_discussion_context
from scheduler import DagDispatcher
from station import Station


def _mk_station(root: Path):
    Station.create(root)
    st = Station(root, object())
    for ag in [
        Agent("Alpha", "mock", ["lead"], ["plan"]),
        Agent("Beta", "mock", ["dev"], ["code"]),
        Agent("Gamma", "mock", ["qa"], ["test"]),
    ]:
        st.registry.add(ag)
    return st


class TestV033AuditFixes(unittest.TestCase):
    def test_p1_1_handoff_history_still_rejects_mismatched_original_assignee(self):
        with TemporaryDirectory() as tmp:
            st = _mk_station(Path(tmp) / "st")
            try:
                key = st.relay._key
                parent = st.relay.submit("Alpha", "proj", "handoff mismatch")
                plan_v1 = {
                    "summary": "v1",
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "s1", "title": "step one", "assignee": "Alpha", "depends_on": []},
                    ],
                }
                st.relay.set_plan(parent["id"], plan_v1)
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                # Legitimate handoff Alpha -> Beta creates coordinator_history
                st.relay.change(subs[0]["id"], "Alpha", "handoff", target="Beta", reason="cover")
                st.relay.pause_plan(parent["id"], reason="pause")
                # Tamper plan assignee to Gamma (neither original Alpha nor legitimate plan)
                t = st.relay.resume(resume_id=parent["id"])
                t["plan"]["subtasks"][0]["assignee"] = "Gamma"
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), parent["id"]))
                st.relay.db.commit()
                with self.assertRaisesRegex(ValueError, "do not match current plan"):
                    st.relay.approve_plan(parent["id"], user_key=key)
                # Restoring original assignee Alpha still allows re-approval cleanly
                t["plan"]["subtasks"][0]["assignee"] = "Alpha"
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), parent["id"]))
                st.relay.db.commit()
                st.relay.approve_plan(parent["id"], user_key=key)
            finally:
                st.close()

    def test_p1_2_late_exiting_paused_subtask_after_early_reapprove_is_resumed(self):
        with TemporaryDirectory() as tmp:
            st = _mk_station(Path(tmp) / "st")
            try:
                key = st.relay._key
                parent = st.relay.submit("Alpha", "proj", "late pause")
                plan = {
                    "summary": "single",
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "s1", "title": "step one", "assignee": "Alpha", "depends_on": []},
                    ],
                }
                st.relay.set_plan(parent["id"], plan)
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                st.relay.pause_plan(parent["id"], reason="pause")
                # Early re-approve BEFORE late worker writes paused
                st.relay.approve_plan(parent["id"], user_key=key)
                # Late worker exits and leaves subtask in paused
                row = st.relay.resume(resume_id=subs[0]["id"])
                row["state"] = "paused"
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(row), subs[0]["id"]))
                st.relay.db.commit()
                # Starting DAG must reset late-paused subtask to pending and finish parent
                dag = DagDispatcher(st, key, max_concurrent=1)
                try:
                    dag.start_parent(parent["id"])
                    deadline = time.time() + 5.0
                    while time.time() < deadline:
                        if st.relay.resume(resume_id=parent["id"]).get("plan_status") == "completed":
                            break
                        time.sleep(0.05)
                    self.assertEqual(st.relay.resume(resume_id=parent["id"]).get("plan_status"), "completed")
                finally:
                    dag.close()
            finally:
                st.close()

    def test_p1_3_concurrent_dual_entry_never_exceeds_max_concurrent(self):
        with TemporaryDirectory() as tmp:
            st = _mk_station(Path(tmp) / "st")
            try:
                key = st.relay._key
                parent = st.relay.submit("Alpha", "proj", "dual race")
                plan = {
                    "summary": "race",
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "s1", "title": "one", "assignee": "Alpha", "depends_on": []},
                        {"key": "s2", "title": "two", "assignee": "Beta", "depends_on": []},
                        {"key": "s3", "title": "three", "assignee": "Gamma", "depends_on": []},
                    ],
                }
                st.relay.set_plan(parent["id"], plan)
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                barrier = threading.Barrier(4)
                winners = []
                lock = threading.Lock()

                def try_claim():
                    barrier.wait()
                    sub, _ = st.relay.claim_next_ready_subtask(parent["id"], user_key=key, max_concurrent=1)
                    if sub is not None:
                        with lock:
                            winners.append(("claim", sub["id"]))

                def try_auth(sub):
                    barrier.wait()
                    try:
                        st.relay.change(sub["id"], sub["coordinator"], "authorize", user_key=key)
                        with lock:
                            winners.append(("auth", sub["id"]))
                    except ValueError:
                        pass

                threads = [
                    threading.Thread(target=try_claim),
                    threading.Thread(target=try_claim),
                    threading.Thread(target=try_auth, args=(subs[0],)),
                    threading.Thread(target=try_auth, args=(subs[1],)),
                ]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join()

                active = [s for s in st.relay.get_subtasks(parent["id"]) if s["state"] in ("authorized", "running")]
                self.assertEqual(len(active), 1)
                self.assertEqual(len(winners), 1)
            finally:
                st.close()

    def test_p1_4_live_external_worker_blocks_dag_orphan_reclaim(self):
        with TemporaryDirectory() as tmp:
            st = _mk_station(Path(tmp) / "st")
            try:
                key = st.relay._key
                parent = st.relay.submit("Alpha", "proj", "external live worker")
                plan = {
                    "summary": "live check",
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "s1", "title": "step one", "assignee": "Alpha", "depends_on": []},
                    ],
                }
                st.relay.set_plan(parent["id"], plan)
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                live_id = subs[0]["id"]
                dag = DagDispatcher(st, key, max_concurrent=1, is_task_live=lambda tid: tid == live_id)
                try:
                    with self.assertRaisesRegex(ValueError, "后台子任务线程未退出"):
                        dag.start_parent(parent["id"])
                finally:
                    dag.close()
            finally:
                st.close()

    def test_p2_roundtable_tiny_budget_has_no_dangling_tag_and_strips_c1_ansi(self):
        entries = [{"round": 1, "actor": "Alpha", "stance": "propose", "content": "hi \x9b31mred\x9d0;t\x9c ok"}]
        out_80 = format_discussion_context(entries, max_bytes=80)
        self.assertLessEqual(len(out_80.encode("utf-8")), 80)
        self.assertNotIn("<peer_output_", out_80)
        out_full = format_discussion_context(entries, max_bytes=4096)
        self.assertIn("hi red ok", out_full)
        self.assertNotIn("31m", out_full)

    def test_p2_studio_js_has_poll_in_flight_guard(self):
        js = (Path(__file__).resolve().parent / "studio.js").read_text(encoding="utf-8")
        self.assertIn("pollInFlight", js)
        self.assertIn("if(busy||pollInFlight)return", js)


if __name__ == "__main__":
    unittest.main()
