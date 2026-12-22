"""Regression tests for v0.3.2 Dot + DSH extended-negative audit fixes."""
import json
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from registry import Agent
from roundtable import format_discussion_context, sanitize_peer_content
from scheduler import DagDispatcher
from station import Station


def _mk_station(root: Path, agents=None):
    Station.create(root)
    st = Station(root, object())
    if agents is None:
        agents = [
            Agent("Alpha", "mock", ["lead"], ["plan"]),
            Agent("Beta", "mock", ["dev"], ["code"]),
            Agent("Gamma", "file", ["qa"], ["test"]),
        ]
    for ag in agents:
        st.registry.add(ag)
    return st


class TestV032AuditFixes(unittest.TestCase):
    def test_p1_a_rejects_mismatched_legacy_ledger_on_approve(self):
        with TemporaryDirectory() as tmp:
            st = _mk_station(Path(tmp) / "st")
            try:
                key = st.relay._key
                parent = st.relay.submit("Alpha", "proj", "legacy mismatch")
                plan_v1 = {
                    "summary": "v1",
                    "max_concurrent": 2,
                    "subtasks": [
                        {"key": "t1", "title": "old step", "assignee": "Alpha", "depends_on": []},
                    ],
                }
                st.relay.set_plan(parent["id"], plan_v1)
                st.relay.approve_plan(parent["id"], user_key=key)
                st.relay.pause_plan(parent["id"], reason="pause")
                # Simulate a pre-v0.3.1 corrupted/migrated ledger where plan was replaced after materialization
                t = st.relay.resume(resume_id=parent["id"])
                t["plan"] = {
                    "summary": "v2",
                    "max_concurrent": 2,
                    "subtasks": [
                        {"key": "t2", "title": "new step", "assignee": "Beta", "depends_on": []},
                    ],
                }
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), parent["id"]))
                st.relay.db.commit()
                with self.assertRaisesRegex(ValueError, "do not match current plan"):
                    st.relay.approve_plan(parent["id"], user_key=key)
            finally:
                st.close()

    def test_p1_b_pause_and_reapprove_never_leaves_orphaned_running_subtask(self):
        with TemporaryDirectory() as tmp:
            st = _mk_station(Path(tmp) / "st")
            try:
                key = st.relay._key
                parent = st.relay.submit("Alpha", "proj", "orphan running")
                plan = {
                    "summary": "two tasks",
                    "max_concurrent": 2,
                    "subtasks": [
                        {"key": "t1", "title": "step one", "assignee": "Alpha", "depends_on": []},
                        {"key": "t2", "title": "step two", "assignee": "Beta", "depends_on": ["t1"]},
                    ],
                }
                st.relay.set_plan(parent["id"], plan)
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                sub1 = next(s for s in subs if s["plan_key"] == "t1")
                # Simulate paused plan with a leftover running CLI/Mock subtask whose thread already exited
                sub1_row = st.relay.resume(resume_id=sub1["id"])
                sub1_row["state"] = "running"
                sub1_row["active_dispatch"] = "dead-dispatch-id"
                st.relay.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(sub1_row), sub1["id"]))
                st.relay.db.commit()
                st.relay.pause_plan(parent["id"], reason="paused")

                # Re-approve and start DAG: orphaned running Mock subtask must be reclaimed and completed
                st.relay.approve_plan(parent["id"], user_key=key)
                dag = DagDispatcher(st, key, max_concurrent=2)
                try:
                    dag.start_parent(parent["id"])
                    deadline = time.time() + 5.0
                    while time.time() < deadline:
                        p = st.relay.resume(resume_id=parent["id"])
                        if p.get("plan_status") == "completed":
                            break
                        time.sleep(0.05)
                    self.assertEqual(st.relay.resume(resume_id=parent["id"]).get("plan_status"), "completed")
                finally:
                    dag.close()
            finally:
                st.close()

    def test_p1_c_direct_authorize_and_dispatch_cannot_bypass_dag_gates(self):
        with TemporaryDirectory() as tmp:
            st = _mk_station(Path(tmp) / "st")
            try:
                key = st.relay._key
                parent = st.relay.submit("Alpha", "proj", "dag gate")
                plan = {
                    "summary": "gated dag",
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "a", "title": "first", "assignee": "Gamma", "depends_on": []},
                        {"key": "b", "title": "second", "assignee": "Alpha", "depends_on": []},
                        {"key": "c", "title": "dependent", "assignee": "Beta", "depends_on": ["a"]},
                    ],
                }
                st.relay.set_plan(parent["id"], plan)
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                by_key = {s["plan_key"]: s for s in subs}

                # 1. Cannot authorize dependent subtask before dependency 'a' is merged
                with self.assertRaisesRegex(ValueError, "dependencies not yet merged"):
                    st.relay.change(by_key["c"]["id"], "Beta", "authorize", user_key=key)

                # 2. Claim 'a' (now 1 running == max_concurrent=1), then 'b' cannot bypass concurrency limit
                claimed, _ = st.relay.claim_next_ready_subtask(parent["id"], user_key=key)
                self.assertIsNotNone(claimed)
                other_key = "b" if claimed["plan_key"] == "a" else "a"
                other_actor = by_key[other_key]["coordinator"]
                with self.assertRaisesRegex(ValueError, "max_concurrent limit reached"):
                    st.relay.change(by_key[other_key]["id"], other_actor, "authorize", user_key=key)

                # 3. Abort parent -> no subtask can be authorized or dispatched afterward
                st.relay.abort_plan(parent["id"], user_key=key)
                with self.assertRaisesRegex(ValueError, "while parent plan is aborted"):
                    st.relay.change(by_key[other_key]["id"], other_actor, "authorize", user_key=key)
            finally:
                st.close()

    def test_p2_roundtable_tiny_budget_negative_budget_surrogates_and_c1_ansi(self):
        # Negative and zero max_bytes in sanitize_peer_content
        self.assertEqual(sanitize_peer_content("hello world", max_bytes=-5), "")
        self.assertEqual(sanitize_peer_content("hello world", max_bytes=0), "")
        # 8-bit C1 CSI/OSC payloads completely stripped
        cleaned = sanitize_peer_content("ok \x9b31mred\x9d0;title\x9c done")
        self.assertEqual(cleaned, "ok red done")
        # Direct format_discussion_context with lone surrogate + tiny budget never raises or exceeds max_bytes
        entries = [{"round": 1, "actor": "Alpha", "stance": "propose", "content": "hi \ud800 surrogate"}]
        for budget in (-10, 0, 1, 20, 80, 180):
            out = format_discussion_context(entries, max_bytes=budget)
            self.assertLessEqual(len(out.encode("utf-8")), max(0, budget))

    def test_p2_studio_js_has_poll_sequence_guard(self):
        js = (Path(__file__).resolve().parent / "studio.js").read_text(encoding="utf-8")
        self.assertIn("pollSeq", js)
        self.assertIn("mySeq!==pollSeq", js)
        self.assertIn("r.version===s.version", js)


if __name__ == "__main__":
    unittest.main()
