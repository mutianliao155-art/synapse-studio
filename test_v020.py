import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cli import run_cli
from studio import Studio


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TestV020EvidenceAndMergeGate(unittest.TestCase):
    def _setup_file_task(self, tmp, title="产物校验任务"):
        app = Studio(Path(tmp) / "home")
        root = Path(tmp) / "station"
        app.run(dict(action="create", version=app.version, path=str(root), profile="minimal"))
        app.run(dict(action="add", version=app.version, name="文件员", adapter="file", roles=["执行"], capabilities=["开发"]))
        st = app.run(dict(action="submit", version=app.version, actor="文件员", project="P", title=title))
        tid = st["selected"]
        app.run(dict(action="authorize", version=app.version, id=tid))
        disp = app.run(dict(action="dispatch", version=app.version, id=tid))
        return app, root, tid, disp["receipt"]

    def test_verified_artifact_and_test_receipt_pass_merge_and_cli_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, root, tid, receipt = self._setup_file_task(tmp)
            try:
                art = root / "data" / "deliveries" / "output.txt"
                art.write_bytes(b"deliverable-v1")
                report = root / "data" / "deliveries" / "test_report.log"
                report.write_bytes(b"Ran 10 tests\nOK\n")

                payload = {
                    "task_id": tid,
                    "dispatch_id": receipt["dispatch_id"],
                    "outcome": "deliver",
                    "done": "完成功能并附可验证产物",
                    "artifacts": [
                        {"path": "data/deliveries/output.txt", "kind": "file", "sha256": _sha256("deliverable-v1")}
                    ],
                    "test_receipt": {
                        "command": "python -m unittest discover",
                        "exit_code": 0,
                        "passed": 10,
                        "failed": 0,
                        "report_path": "data/deliveries/test_report.log",
                        "report_sha256": _sha256("Ran 10 tests\nOK\n"),
                    },
                }
                Path(receipt["result_path"]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                collected = app.run(dict(action="collect", version=app.version, id=tid))
                task = next(t for t in collected["tasks"] if t["id"] == tid)
                self.assertEqual(task["state"], "awaiting_user")
                self.assertEqual(task["evidence"]["artifacts"][0]["status"], "verified")
                self.assertEqual(task["evidence"]["artifacts"][0]["sha256"], _sha256("deliverable-v1"))
                self.assertEqual(task["evidence"]["test_receipt"]["status"], "passed")

                # Read-only CLI status works concurrently while Studio is open and verifies live evidence
                cli_out = run_cli(["--station", str(root), "status", tid[:8]])
                self.assertTrue(cli_out["evidence_check"]["ok"])
                self.assertTrue(cli_out["evidence_check"]["has_verified_evidence"])
                self.assertIn("已验产物 1 项", cli_out["brief"])

                merged = app.run(dict(action="merge", version=collected["version"], id=tid, require_evidence=True))
                m_task = next(t for t in merged["tasks"] if t["id"] == tid)
                self.assertEqual(m_task["state"], "merged")
                self.assertTrue(m_task["merge_audit"]["has_verified_evidence"])
                self.assertEqual(m_task["merge_audit"]["verified_artifacts"], 1)
                self.assertEqual(m_task["merge_audit"]["test_status"], "passed")
            finally:
                app.close()

    def test_tampered_or_missing_artifact_blocks_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, root, tid, receipt = self._setup_file_task(tmp, "篡改拦截")
            try:
                art = root / "data" / "deliveries" / "patch.diff"
                art.write_text("original-diff", encoding="utf-8")
                payload = {
                    "task_id": tid,
                    "dispatch_id": receipt["dispatch_id"],
                    "outcome": "deliver",
                    "done": "已产出补丁",
                    "artifacts": [{"path": "data/deliveries/patch.diff", "kind": "patch"}],
                }
                Path(receipt["result_path"]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                collected = app.run(dict(action="collect", version=app.version, id=tid))

                # Tamper with the file after delivery
                art.write_text("tampered-diff", encoding="utf-8")
                cli_out = run_cli(["--station", str(root), "status", tid])
                self.assertFalse(cli_out["evidence_check"]["ok"])
                self.assertEqual(cli_out["evidence_check"]["artifacts"][0]["status"], "mismatch")

                with self.assertRaisesRegex(ValueError, "sha256 不匹配"):
                    app.run(dict(action="merge", version=collected["version"], id=tid))

                # Delete the file
                art.unlink()
                with self.assertRaisesRegex(ValueError, "产物缺失"):
                    app.run(dict(action="merge", version=collected["version"], id=tid))
            finally:
                app.close()

    def test_reject_failed_stale_or_tampered_test_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, root, tid, receipt = self._setup_file_task(tmp, "测试回执校验")
            try:
                # 1. Failing test_receipt rejected on deliver
                bad_fail = {
                    "task_id": tid,
                    "dispatch_id": receipt["dispatch_id"],
                    "outcome": "deliver",
                    "done": "假装通过",
                    "test_receipt": {"command": "pytest", "exit_code": 1, "passed": 5, "failed": 1},
                }
                Path(receipt["result_path"]).write_text(json.dumps(bad_fail, ensure_ascii=False), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "passing fresh test_receipt"):
                    app.run(dict(action="collect", version=app.version, id=tid))

                # 2. Stale test_receipt (before dispatched_at) rejected on deliver
                old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
                bad_stale = {
                    "task_id": tid,
                    "dispatch_id": receipt["dispatch_id"],
                    "outcome": "deliver",
                    "done": "拿旧报告顶替",
                    "test_receipt": {
                        "command": "pytest",
                        "exit_code": 0,
                        "passed": 5,
                        "failed": 0,
                        "finished_at": old_ts,
                    },
                }
                Path(receipt["result_path"]).write_text(json.dumps(bad_stale, ensure_ascii=False), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "stale"):
                    app.run(dict(action="collect", version=app.version, id=tid))

                # 3. Valid report tampered before merge blocks merge
                rep = root / "data" / "deliveries" / "ci.log"
                rep.write_text("ALL PASS", encoding="utf-8")
                good = {
                    "task_id": tid,
                    "dispatch_id": receipt["dispatch_id"],
                    "outcome": "deliver",
                    "done": "测试通过",
                    "test_receipt": {
                        "command": "pytest",
                        "exit_code": 0,
                        "passed": 5,
                        "failed": 0,
                        "report_path": "data/deliveries/ci.log",
                    },
                }
                Path(receipt["result_path"]).write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
                collected = app.run(dict(action="collect", version=app.version, id=tid))
                rep.write_text("EDITED AFTER DELIVERY", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "测试报告已被修改"):
                    app.run(dict(action="merge", version=collected["version"], id=tid))
            finally:
                app.close()

    def test_require_evidence_and_override_reason_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, root, tid, receipt = self._setup_file_task(tmp, "豁免审计")
            try:
                payload = {
                    "task_id": tid,
                    "dispatch_id": receipt["dispatch_id"],
                    "outcome": "deliver",
                    "done": "纯人工评审结论",
                }
                Path(receipt["result_path"]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                collected = app.run(dict(action="collect", version=app.version, id=tid))

                with self.assertRaisesRegex(ValueError, "override_reason"):
                    app.run(dict(action="merge", version=collected["version"], id=tid, require_evidence=True))

                merged = app.run(
                    dict(
                        action="merge",
                        version=collected["version"],
                        id=tid,
                        require_evidence=True,
                        override_reason="纯方案文档任务，无自动化测试产物",
                    )
                )
                task = next(t for t in merged["tasks"] if t["id"] == tid)
                self.assertEqual(task["state"], "merged")
                self.assertFalse(task["merge_audit"]["has_verified_evidence"])
                self.assertEqual(task["merge_audit"]["override_reason"], "纯方案文档任务，无自动化测试产物")
            finally:
                app.close()

    def test_reject_path_traversal_and_unc_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, root, tid, receipt = self._setup_file_task(tmp, "路径边界")
            try:
                outside = Path(tmp) / "secret.txt"
                outside.write_text("nope", encoding="utf-8")
                for bad_art in (
                    [{"path": "../secret.txt"}],
                    [{"path": str(outside)}],
                    [{"path": r"\\evil-server\share\file.txt"}],
                ):
                    payload = {
                        "task_id": tid,
                        "dispatch_id": receipt["dispatch_id"],
                        "outcome": "deliver",
                        "done": "尝试越界",
                        "artifacts": bad_art,
                    }
                    Path(receipt["result_path"]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        app.run(dict(action="collect", version=app.version, id=tid))
            finally:
                app.close()

    def test_pause_terminates_cli_and_blocks_redispatch_until_exit(self):
        import sys
        import threading
        import time
        from station import Station

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            root = Path(tmp) / "station"
            script = Path(tmp) / "sleeper.py"
            script.write_text(
                "import json, sys, time\n"
                "env = json.loads(sys.stdin.read())\n"
                "time.sleep(10)\n"
                "print(json.dumps({'task_id': env['id'], 'dispatch_id': env['dispatch_id'], 'outcome': 'deliver', 'done': 'done'}))\n",
                encoding="utf-8",
            )
            app = Studio(home)
            try:
                app.run(dict(action="create", version=app.version, path=str(root), profile="minimal"))
                app.run(dict(action="add", version=app.version, name="慢CLI", adapter="cli", roles=["exec"], capabilities=["code"]))
                allow = {"慢CLI": {"argv": [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(script)], "timeout": 15}}
                (root / "config" / "cli_allowlist.private.json").write_text(json.dumps(allow), encoding="utf-8")
                app.close()
                app.s = Station(root, app.key)

                st = app.run(dict(action="submit", version=app.version, actor="慢CLI", project="P", title="防重入测试"))
                tid = st["selected"]
                app.run(dict(action="authorize", version=app.version, id=tid))
                disp = app.run(dict(action="dispatch", version=app.version, id=tid))
                self.assertIn(tid, disp["async_tasks"])

                # Simulate an old worker still alive while trying to re-dispatch
                hold = threading.Event()
                app.run(dict(action="pause", version=app.version, id=tid, progress=10, done="暂停", next_step="等待退出"))
                # Wait for real subprocess to be terminated promptly (< 2s, not 10s)
                t0 = time.monotonic()
                while tid in app._live_workers and app._live_workers[tid]["thread"].is_alive():
                    self.assertLess(time.monotonic() - t0, 3.0)
                    time.sleep(0.05)

                # Now inject a still-alive worker stub to verify the hard re-dispatch gate
                stub_thread = threading.Thread(target=hold.wait, args=(5,), daemon=True)
                stub_thread.start()
                app._live_workers[tid] = {"dispatch_id": "old", "cancel": threading.Event(), "thread": stub_thread}
                app.run(dict(action="authorize", version=app.version, id=tid))
                with self.assertRaisesRegex(ValueError, "尚未退出"):
                    app.run(dict(action="dispatch", version=app.version, id=tid))
                hold.set()
                stub_thread.join(2)
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
