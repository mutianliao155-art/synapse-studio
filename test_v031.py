"""Regression tests for Synapse Studio v0.3.1 (DSH + Dot independent audit P1/P2 fixes)."""
import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from install import FILES as INSTALL_FILES
from relay import Relay
from roundtable import check_convergence, format_discussion_context, sanitize_peer_content
from scheduler import DagDispatcher
from station import Station
from studio import Studio


def _two_step_plan(a="研发", b="测试"):
    return {
        "max_concurrent": 1,
        "subtasks": [
            {"key": "s1", "title": "步骤一", "assignee": a, "depends_on": [], "acceptance": "ok1"},
            {"key": "s2", "title": "步骤二", "assignee": b, "depends_on": ["s1"], "acceptance": "ok2"},
        ],
    }


class TestV031AuditFixes(unittest.TestCase):
    def test_p1_1_cannot_replace_plan_after_pause_or_materialization(self):
        key = object()
        r = Relay(["研发", "测试"], key)
        try:
            p = r.submit("研发", "P", "换计划防护")
            r.set_plan(p["id"], _two_step_plan())
            r.approve_plan(p["id"], user_key=key)
            r.pause_plan(p["id"], reason="暂停测试")

            new_plan = {
                "max_concurrent": 1,
                "subtasks": [{"key": "n1", "title": "新单", "assignee": "研发", "depends_on": [], "acceptance": "ok"}],
            }
            with self.assertRaises(ValueError):
                r.set_plan(p["id"], new_plan)
            with self.assertRaises(ValueError):
                r.append_discussion(p["id"], {
                    "round": 1, "actor": "研发", "stance": "revise", "content": "尝试换计划", "proposed_plan": new_plan,
                })
        finally:
            r.close()

    def test_p1_2_cannot_abort_completed_or_already_aborted_plan(self):
        key = object()
        r = Relay(["研发", "测试"], key)
        try:
            p = r.submit("研发", "P", "完成不可中止")
            plan = {"max_concurrent": 1, "subtasks": [
                {"key": "s1", "title": "唯一子单", "assignee": "研发", "depends_on": [], "acceptance": "ok"},
            ]}
            r.set_plan(p["id"], plan)
            _, subs = r.approve_plan(p["id"], user_key=key)
            sub, _ = r.claim_next_ready_subtask(p["id"], user_key=key)
            r.change(sub["id"], "研发", "deliver", progress=100, done="done")
            r.change(sub["id"], "研发", "merge", user_key=key)
            self.assertTrue(r.complete_parent_if_ready(p["id"]))

            with self.assertRaises(ValueError):
                r.abort_plan(p["id"], user_key=key)

            # Also verify double abort is rejected
            p2 = r.submit("研发", "P", "重复中止防护")
            r.set_plan(p2["id"], plan)
            r.approve_plan(p2["id"], user_key=key)
            r.abort_plan(p2["id"], user_key=key)
            with self.assertRaises(ValueError):
                r.abort_plan(p2["id"], user_key=key)
        finally:
            r.close()

    def test_p1_3_and_p1_4_manual_subtasks_respect_concurrency_and_advance_on_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            root = Path(tmp).resolve() / "st"
            prof = Path(tmp).resolve() / "prof.json"
            prof.write_text(json.dumps({
                "agents": [
                    {"name": "研发", "adapter": "manual", "roles": ["dev"], "capabilities": ["code"], "state": "active"},
                    {"name": "测试", "adapter": "manual", "roles": ["qa"], "capabilities": ["test"], "state": "active"},
                ]
            }, ensure_ascii=False), encoding="utf-8")
            Station.create(root, prof)
            app = Studio(home)
            try:
                v = app.state()["version"]
                r = app.run({"action": "open", "path": str(root), "version": v})
                v = r["version"]
                r = app.run({"action": "submit", "actor": "研发", "project": "P", "title": "手工DAG闭环", "version": v})
                pid, v = r["selected"], r["version"]

                # 2 parallel roots (s1, s2) + 1 downstream (s3) with max_concurrent=1
                plan = {
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "s1", "title": "根1", "assignee": "研发", "depends_on": [], "acceptance": "ok"},
                        {"key": "s2", "title": "根2", "assignee": "测试", "depends_on": [], "acceptance": "ok"},
                        {"key": "s3", "title": "收尾", "assignee": "研发", "depends_on": ["s1", "s2"], "acceptance": "ok"},
                    ],
                }
                r = app.run({"action": "set_plan", "id": pid, "plan": plan, "version": v})
                v = r["version"]
                r = app.run({"action": "approve_plan", "id": pid, "version": v})
                v = r["version"]

                # Wait briefly for worker thread of s1 to finish Manual.send and exit
                time.sleep(0.15)
                subs = {s["plan_key"]: s for s in app.s.relay.get_subtasks(pid)}
                # P1-3: Only 1 subtask must be running (s1); s2 must stay pending while s1 awaits manual collect
                self.assertEqual(subs["s1"]["state"], "running")
                self.assertEqual(subs["s2"]["state"], "pending")
                self.assertEqual(subs["s3"]["state"], "pending")

                # Deliver & merge s1 via Studio -> P1-4: must automatically schedule s2!
                v = app.state()["version"]
                r = app.run({"action": "deliver", "id": subs["s1"]["id"], "progress": 100, "done": "s1完成", "version": v})
                v = r["version"]
                r = app.run({"action": "merge", "id": subs["s1"]["id"], "version": v})
                v = r["version"]
                time.sleep(0.15)

                subs = {s["plan_key"]: s for s in app.s.relay.get_subtasks(pid)}
                self.assertEqual(subs["s1"]["state"], "merged")
                self.assertEqual(subs["s2"]["state"], "running")
                self.assertEqual(subs["s3"]["state"], "pending")

                # Deliver & merge s2 -> must automatically schedule s3!
                v = app.state()["version"]
                r = app.run({"action": "deliver", "id": subs["s2"]["id"], "progress": 100, "done": "s2完成", "version": v})
                v = r["version"]
                r = app.run({"action": "merge", "id": subs["s2"]["id"], "version": v})
                v = r["version"]
                time.sleep(0.15)

                subs = {s["plan_key"]: s for s in app.s.relay.get_subtasks(pid)}
                self.assertEqual(subs["s3"]["state"], "running")

                # Deliver & merge s3 -> parent must advance to completed / awaiting_user!
                v = app.state()["version"]
                r = app.run({"action": "deliver", "id": subs["s3"]["id"], "progress": 100, "done": "s3完成", "version": v})
                v = r["version"]
                r = app.run({"action": "merge", "id": subs["s3"]["id"], "version": v})
                parent = app.s.relay.resume(resume_id=pid)
                self.assertEqual(parent["plan_status"], "completed")
                self.assertEqual(parent["state"], "awaiting_user")
                self.assertEqual(parent["progress"], 100)
            finally:
                app.close()

    def test_p1_5_thread_start_failure_rolls_back_and_close_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "st"
            prof = Path(tmp).resolve() / "prof.json"
            prof.write_text(json.dumps({
                "agents": [
                    {"name": "研发", "adapter": "mock", "roles": ["dev"], "capabilities": ["code"], "state": "active"},
                    {"name": "测试", "adapter": "mock", "roles": ["qa"], "capabilities": ["test"], "state": "active"},
                ]
            }, ensure_ascii=False), encoding="utf-8")
            Station.create(root, prof)
            key = object()
            st = Station(root, key)
            try:
                p = st.relay.submit("研发", "P", "线程启动失败")
                st.relay.set_plan(p["id"], _two_step_plan())
                st.relay.approve_plan(p["id"], user_key=key)
                dag = DagDispatcher(st, key, max_concurrent=1)
                with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread limit")):
                    with self.assertRaises(RuntimeError):
                        dag.start_parent(p["id"])
                # Subtask must be rolled back to paused (not stranded in running) and parent paused
                subs = st.relay.get_subtasks(p["id"])
                self.assertEqual(subs[0]["state"], "paused")
                self.assertEqual(st.relay.resume(resume_id=p["id"])["plan_status"], "paused")
                # close() must NOT raise RuntimeError on unstarted thread
                dag.close()
            finally:
                st.close()

    def test_p1_6_critique_resets_prior_approvals(self):
        entries = [
            {"round": 1, "actor": "A", "stance": "propose", "content": "方案1"},
            {"round": 1, "actor": "B", "stance": "approve", "content": "同意"},
            {"round": 2, "actor": "A", "stance": "critique", "content": "发现新风险"},
            {"round": 2, "actor": "A", "stance": "approve", "content": "A同意"},
        ]
        # B's approval was BEFORE A's critique, so it must NOT converge
        ok, by = check_convergence(entries, ["A", "B"], max_rounds=4)
        self.assertFalse(ok)
        self.assertIsNone(by)

        entries.append({"round": 2, "actor": "B", "stance": "approve", "content": "B重新确认"})
        ok2, by2 = check_convergence(entries, ["A", "B"], max_rounds=4)
        self.assertTrue(ok2)
        self.assertEqual(by2, "unanimous")

    def test_p1_7_truncation_keeps_closing_nonce_tag_and_sanitizes_control_chars(self):
        entries = [
            {"round": 1, "actor": "A\nFAKE_HEADER", "stance": "critique", "content": "B" * 2000}
        ]
        ctx = format_discussion_context(entries, max_bytes=450)
        m = re.search(r"<peer_output_([0-9a-f]{8})>", ctx)
        self.assertIsNotNone(m)
        nonce = m.group(1)
        open_tag = f"<peer_output_{nonce}>"
        close_tag = f"</peer_output_{nonce}>"
        # Header mentions open/close once, plus 1 wrapped block -> equal counts
        self.assertEqual(ctx.count(open_tag), ctx.count(close_tag))
        self.assertTrue(ctx.rstrip().endswith(close_tag))
        self.assertNotIn("A\nFAKE_HEADER", ctx)

        # OSC escape & lone surrogate handling
        dirty = "\x1b]0;evil-title\x07hello\ud800world"
        clean = sanitize_peer_content(dirty, max_bytes=20)
        self.assertEqual(clean, "helloworld")

    def test_p2_ui_version_monotonic_and_readme_en_installed(self):
        here = Path(__file__).resolve().parent
        js = (here / "studio.js").read_text(encoding="utf-8")
        self.assertIn("if(r.version>s.version)", js)
        self.assertIn("README.en.md", INSTALL_FILES)


if __name__ == "__main__":
    unittest.main()
