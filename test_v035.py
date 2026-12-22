"""Regression tests for v0.3.5: bare Dispatcher.prepare_dispatch() live claim binding."""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from adapters import CLI
from registry import Agent
from scheduler import DagDispatcher
from station import Station


def _make_station(tmp, *, runner):
    key = object()
    root = Path(tmp) / "station"
    Station.create(root)
    st = Station(root, key)
    st.dispatcher.adapters["cli"] = CLI(runner)
    st.registry.add(Agent("Alpha", "cli", ["dev"], ["code"]))
    return st, key


def _make_plan():
    return {
        "summary": "v035 bare prepare test",
        "max_concurrent": 2,
        "subtasks": [
            {
                "key": "t1",
                "title": "Bare prepared subtask",
                "assignee": "Alpha",
                "depends_on": [],
                "acceptance": "tests pass",
            },
        ],
    }


class TestV035BarePrepareLiveClaim(unittest.TestCase):
    def test_bare_prepare_dispatch_blocks_dag_reclaim_and_double_run(self):
        """Calling prepare_dispatch() directly (without live_token) must register a live claim
        that blocks DagDispatcher.start_parent(), second prepare_dispatch(), and dispatch(),
        and release cleanly on finalize_dispatch()."""
        entered = threading.Event()
        release = threading.Event()
        active = 0
        peak = 0
        seen_dispatches = []
        lock = threading.Lock()

        def blocking_runner(payload):
            nonlocal active, peak
            task = json.loads(payload)
            with lock:
                active += 1
                peak = max(peak, active)
                seen_dispatches.append(task["dispatch_id"])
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
                    "done": "bare ok",
                    "next_step": "",
                }
            }

        with tempfile.TemporaryDirectory() as tmp:
            st, key = _make_station(tmp, runner=blocking_runner)
            try:
                parent = st.relay.submit("Alpha", "demo", "Parent")
                st.relay.set_plan(parent["id"], _make_plan())
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                sub_id = subs[0]["id"]
                st.relay.change(sub_id, "Alpha", "authorize", user_key=key)

                # Bare prepare_dispatch() without live_token
                adapter, task, dispatch_id, envelope = st.dispatcher.prepare_dispatch(
                    sub_id, "Alpha", user_key=key
                )
                self.assertTrue(st.dispatcher.is_task_live(sub_id))

                def run_bare():
                    res = adapter.send(envelope)
                    st.dispatcher.finalize_dispatch(sub_id, "Alpha", task, dispatch_id, res, user_key=key)

                th = threading.Thread(target=run_bare)
                th.start()
                self.assertTrue(entered.wait(timeout=3))

                # DAG start_parent, second prepare_dispatch, and dispatch must ALL be blocked
                dag = DagDispatcher(st, key, max_concurrent=2)
                with self.assertRaises(ValueError):
                    dag.start_parent(parent["id"])
                with self.assertRaises(ValueError):
                    st.dispatcher.prepare_dispatch(sub_id, "Alpha", user_key=key)
                with self.assertRaises(ValueError):
                    st.dispatcher.dispatch(sub_id, "Alpha", user_key=key)

                release.set()
                th.join(timeout=5)
                self.assertFalse(st.dispatcher.is_task_live(sub_id))
                self.assertEqual(peak, 1)
                self.assertEqual(seen_dispatches, [dispatch_id])
                dag.close()
            finally:
                st.close()

    def test_bare_prepare_rollback_and_external_pause_prune(self):
        """Failed bare prepare_dispatch() must roll back its live claim, and external pause
        leaving running state must auto-prune the prepared claim without leaking a lock."""
        def ok_runner(payload):
            task = json.loads(payload)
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
            st, key = _make_station(tmp, runner=ok_runner)
            try:
                parent = st.relay.submit("Alpha", "demo", "Parent")
                st.relay.set_plan(parent["id"], _make_plan())
                _, subs = st.relay.approve_plan(parent["id"], user_key=key)
                sub_id = subs[0]["id"]

                # 1. Failed bare prepare_dispatch (not authorized yet) rolls back live claim
                with self.assertRaises(ValueError):
                    st.dispatcher.prepare_dispatch(sub_id, "Alpha", user_key=key)
                self.assertFalse(st.dispatcher.is_task_live(sub_id))

                # 2. Failed bare prepare_dispatch (wrong user_key) rolls back live claim
                st.relay.change(sub_id, "Alpha", "authorize", user_key=key)
                with self.assertRaises(PermissionError):
                    st.dispatcher.prepare_dispatch(sub_id, "Alpha", user_key=object())
                self.assertFalse(st.dispatcher.is_task_live(sub_id))

                # 3. Bare prepare_dispatch followed by external pause auto-prunes stale prepared claim
                st.dispatcher.prepare_dispatch(sub_id, "Alpha", user_key=key)
                self.assertTrue(st.dispatcher.is_task_live(sub_id))
                st.relay.change(sub_id, "Alpha", "pause", progress=10, done="paused", next_step="retry")
                self.assertFalse(st.dispatcher.is_task_live(sub_id))

                # Subsequent DAG start_parent succeeds cleanly
                dag = DagDispatcher(st, key, max_concurrent=2)
                dag.start_parent(parent["id"])
                dag.close()
            finally:
                st.close()


if __name__ == "__main__":
    unittest.main()
