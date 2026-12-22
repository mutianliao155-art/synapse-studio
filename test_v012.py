import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from adapters import SubprocessRunner
from station import Agent, Station
from studio import Studio


class TestV012(unittest.TestCase):
    def _make_studio_with_cli(self, tmp, script_body):
        home = Path(tmp) / "home"
        root = Path(tmp) / "station"
        script = Path(tmp) / "worker.py"
        script.write_text(script_body, encoding="utf-8")

        app = Studio(home)
        app.run(dict(action="create", version=app.version, path=str(root), profile="minimal"))
        app.run(dict(action="add", version=app.version, name="CLI工", adapter="cli", roles=["exec"], capabilities=["code"]))
        allow = {
            "CLI工": {
                "argv": [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(script)],
                "timeout": 10,
            }
        }
        (root / "config" / "cli_allowlist.private.json").write_text(json.dumps(allow), encoding="utf-8")
        # Re-open station so CLI runner picks up allowlist
        app.close()
        app.s = Station(root, app.key)
        return app

    def _submit_and_authorize(self, app, title="测试任务"):
        st = app.run(dict(action="submit", version=app.version, actor="CLI工", project="P", title=title))
        tid = st["selected"]
        app.run(dict(action="authorize", version=app.version, id=tid))
        return tid

    def _wait_until_not_async(self, app, tid, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = app.run(dict(action="view", version=app.version))
            if tid not in st.get("async_tasks", []):
                return st
            time.sleep(0.05)
        self.fail("async task did not finish in time")

    def test_async_receipt_text_and_stale_version_after_completion(self):
        script = (
            "import json, sys, time\n"
            "env = json.loads(sys.stdin.read())\n"
            "time.sleep(0.2)\n"
            "print(json.dumps({'task_id': env['id'], 'dispatch_id': env['dispatch_id'], "
            "'actor': env['coordinator'], 'outcome': 'deliver', 'done': '已完成'}))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_studio_with_cli(tmp, script)
            try:
                tid = self._submit_and_authorize(app)
                res = app.run(dict(action="dispatch", version=app.version, id=tid))
                self.assertEqual(res["receipt"]["status"], "dispatched_async")
                self.assertIn("已提交后台 CLI", res["receipt"]["text"])
                self.assertIn(res["receipt"]["dispatch_id"], res["receipt"]["text"])
                self.assertIn(tid, res["async_tasks"])
                old_version = res["version"]

                st = self._wait_until_not_async(app, tid)
                self.assertGreater(st["version"], old_version)
                task = next(t for t in st["tasks"] if t["id"] == tid)
                self.assertEqual(task["state"], "awaiting_user")
                self.assertEqual(task["progress"], 100)

                with self.assertRaisesRegex(ValueError, "刷新页面"):
                    app.run(dict(action="merge", version=old_version, id=tid))

                merged = app.run(dict(action="merge", version=st["version"], id=tid))
                self.assertEqual(next(t for t in merged["tasks"] if t["id"] == tid)["state"], "merged")
            finally:
                app.close()

    def test_async_worker_invalid_receipt_and_pause_cancellation(self):
        script_bad = "print('not-json')\n"
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_studio_with_cli(tmp, script_bad)
            try:
                tid = self._submit_and_authorize(app, "非法输出")
                app.run(dict(action="dispatch", version=app.version, id=tid))
                st = self._wait_until_not_async(app, tid)
                task = next(t for t in st["tasks"] if t["id"] == tid)
                self.assertEqual(task["state"], "paused")
                self.assertIn("JSON", task["done"])
            finally:
                app.close()

        script_slow = (
            "import json, sys, time\n"
            "env = json.loads(sys.stdin.read())\n"
            "time.sleep(0.4)\n"
            "print(json.dumps({'task_id': env['id'], 'dispatch_id': env['dispatch_id'], "
            "'actor': env['coordinator'], 'outcome': 'deliver', 'done': '迟到结果'}))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_studio_with_cli(tmp, script_slow)
            try:
                tid = self._submit_and_authorize(app, "手动暂停")
                res = app.run(dict(action="dispatch", version=app.version, id=tid))
                self.assertIn(tid, res["async_tasks"])
                paused = app.run(
                    dict(action="pause", version=res["version"], id=tid, progress=10, done="取消", next_step="稍后重试")
                )
                self.assertNotIn(tid, paused["async_tasks"])
                time.sleep(0.6)
                after = app.run(dict(action="view", version=paused["version"]))
                task = next(t for t in after["tasks"] if t["id"] == tid)
                self.assertEqual(task["state"], "paused")
                self.assertEqual(task["done"], "取消")
            finally:
                app.close()

    def test_scan_runs_outside_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Studio(Path(tmp) / "home")
            entered = threading.Event()
            release = threading.Event()
            result = {}

            def slow_discover():
                entered.set()
                release.wait(2)
                return {"ok": True}

            def run_scan():
                result["scan"] = app.run(dict(action="scan", version=app.version))

            with mock.patch("studio.discover", side_effect=slow_discover):
                t = threading.Thread(target=run_scan)
                t.start()
                self.assertTrue(entered.wait(2))
                # view must succeed immediately without blocking on scan
                v = app.run(dict(action="view", version=app.version))
                self.assertEqual(v["version"], app.version)
                release.set()
                t.join(2)
            self.assertEqual(result["scan"]["report"], {"ok": True})

    def test_studio_js_handles_dispatched_async_and_polling(self):
        js = (Path(__file__).resolve().parent / "studio.js").read_text(encoding="utf-8")
        self.assertIn("dispatched_async", js)
        self.assertIn("syncPoll", js)
        self.assertIn("async_tasks", js)
        self.assertIn("暂停（放弃后台回执）", js)


if __name__ == "__main__":
    unittest.main()
