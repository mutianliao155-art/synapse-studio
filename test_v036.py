"""Regression test for v0.3.6: preparation-window TOCTOU race in bare Dispatcher.prepare_dispatch()."""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from adapters import CLI
from registry import Agent
from scheduler import DagDispatcher
from station import Station


class TestV036PrepareWindowRace(unittest.TestCase):
    def test_is_task_live_and_dag_during_prepare_window_do_not_prune_claim(self):
        """While bare prepare_dispatch() has registered its claim but has not yet committed
        relay.change(..., 'start'), concurrent is_task_live() / acquire_live() / DagDispatcher.start_parent()
        must NOT prune the preparing claim and must block concurrent execution."""
        in_prepare = threading.Event()
        resume_prepare = threading.Event()
        entered_send = threading.Event()
        release_send = threading.Event()
        active = 0
        peak = 0
        seen = []
        lock = threading.Lock()

        def blocking_runner(payload):
            nonlocal active, peak
            task = json.loads(payload)
            with lock:
                active += 1
                peak = max(peak, active)
                seen.append(task["dispatch_id"])
            entered_send.set()
            release_send.wait(timeout=5)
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
            key = object()
            root = Path(tmp) / "station"
            Station.create(root)
            st = Station(root, key)
            try:
                st.dispatcher.adapters["cli"] = CLI(blocking_runner)
                st.registry.add(Agent("Alpha", "cli", ["dev"], ["code"]))
                parent = st.relay.submit("Alpha", "demo", "Parent")
                st.relay.set_plan(
                    parent["id"],
                    {
                        "summary": "v036 race test",
                        "max_concurrent": 2,
                        "subtasks": [
                            {
                                "key": "t1",
                                "title": "Prepared window subtask",
                                "assignee": "Alpha",
                                "depends_on": [],
                                "acceptance": "pass",
                            }
                        ],
                    },
                )
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                sub_id = subs[0]["id"]
                st.relay.change(sub_id, "Alpha", "authorize", user_key=key)

                # Pause bare prepare_dispatch() right before relay.change(..., "start") commits
                orig_change = st.relay.change

                def hooked_change(tid, actor, action, **kwargs):
                    if tid == sub_id and action == "start":
                        in_prepare.set()
                        resume_prepare.wait(timeout=5)
                    return orig_change(tid, actor, action, **kwargs)

                st.relay.change = hooked_change

                result_box = {}

                def bare_worker():
                    adapter, task, dispatch_id, envelope = st.dispatcher.prepare_dispatch(
                        sub_id, "Alpha", user_key=key
                    )
                    result_box["dispatch_id"] = dispatch_id
                    res = adapter.send(envelope)
                    st.dispatcher.finalize_dispatch(sub_id, "Alpha", task, dispatch_id, res, user_key=key)

                th = threading.Thread(target=bare_worker)
                th.start()
                self.assertTrue(in_prepare.wait(timeout=3))

                # Subtask is STILL authorized (not running yet), yet claim MUST NOT be pruned
                self.assertEqual(st.relay.resume(resume_id=sub_id)["state"], "authorized")
                self.assertTrue(st.dispatcher.is_task_live(sub_id))
                self.assertTrue(st.dispatcher.is_task_live(sub_id))

                dag = DagDispatcher(st, key, max_concurrent=2)
                with self.assertRaises(ValueError):
                    dag.start_parent(parent["id"])
                with self.assertRaises(ValueError):
                    st.dispatcher.acquire_live(sub_id)
                with self.assertRaises(ValueError):
                    st.dispatcher.prepare_dispatch(sub_id, "Alpha", user_key=key)

                # Let prepare_dispatch() finish start + upgrade to ("prepared", dispatch_id)
                resume_prepare.set()
                self.assertTrue(entered_send.wait(timeout=3))

                # Still live and blocking DAG after upgrade
                self.assertTrue(st.dispatcher.is_task_live(sub_id))
                with self.assertRaises(ValueError):
                    dag.start_parent(parent["id"])

                release_send.set()
                th.join(timeout=5)
                self.assertFalse(st.dispatcher.is_task_live(sub_id))
                self.assertEqual(peak, 1)
                self.assertEqual(seen, [result_box["dispatch_id"]])
                dag.close()
            finally:
                st.close()


if __name__ == "__main__":
    unittest.main()
