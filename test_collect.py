import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from adapters import CLI, Dispatcher, File, Manual, Mock
from registry import Agent, Registry
from relay import Relay
from studio import Studio

PROFILES = Path(__file__).parent / "profiles"


class CollectTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.out = self.base / "deliveries"
        self.key = object()
        self.reg = Registry.load(PROFILES / "minimal.example.json")
        self.reg.add(Agent("文件员", "file", ["执行"], ["开发"]))
        self.reg.add(Agent("手动员", "manual", ["执行"], ["开发"]))
        self.reg.add(Agent("命令员", "cli", ["执行"], ["开发"]))
        self.r = Relay(self.reg, self.key)
        self.addCleanup(self.r.close)
        self.d = Dispatcher(
            self.r,
            dict(
                mock=Mock(),
                manual=Manual(),
                file=File(self.out),
                cli=CLI(lambda payload: {"status": "completed", "echo": json.loads(payload)["dispatch_id"]}),
            ),
        )

    def _start(self, actor, title="实现适配器回收"):
        tid = self.r.submit(actor, "SYNAPSE-OSS", title)["id"]
        self.r.change(tid, actor, "authorize", user_key=self.key)
        receipt = self.d.dispatch(tid, actor, user_key=self.key)
        return tid, receipt

    def test_file_roundtrip_pause_and_deliver(self):
        tid, receipt = self._start("文件员")
        did = receipt["dispatch_id"]
        self.assertTrue(did)
        self.assertTrue(Path(receipt["path"]).name.endswith(".task.json"))
        res_path = Path(receipt["result_path"])
        res_path.write_text(
            json.dumps(
                {
                    "task_id": tid,
                    "dispatch_id": did,
                    "actor": "文件员",
                    "outcome": "pause",
                    "progress": 60,
                    "done": "完成结果文件协议初版",
                    "next_step": "补齐异常校验与交付测试",
                    "artifacts": ["adapters.py"],
                },
                ensure_ascii=False,
            ),
            encoding="utf8",
        )
        out = self.d.collect(tid, "文件员", user_key=self.key)
        self.assertEqual(out["task"]["state"], "paused")
        self.assertEqual(out["task"]["progress"], 60)
        self.assertIsNone(out["task"]["active_dispatch"])
        self.assertEqual(out["receipt"]["artifacts"], ["adapters.py"])

        # Re-authorize, re-dispatch, and deliver 100%
        self.r.change(tid, "文件员", "authorize", user_key=self.key)
        receipt2 = self.d.dispatch(tid, "文件员", user_key=self.key)
        did2 = receipt2["dispatch_id"]
        self.assertNotEqual(did, did2)
        Path(receipt2["result_path"]).write_text(
            json.dumps(
                {
                    "task_id": tid,
                    "dispatch_id": did2,
                    "outcome": "deliver",
                    "done": "全部单测通过",
                },
                ensure_ascii=False,
            ),
            encoding="utf8",
        )
        out2 = self.d.collect(tid, "文件员", user_key=self.key)
        self.assertEqual(out2["task"]["state"], "awaiting_user")
        self.assertEqual(out2["task"]["progress"], 100)

    def test_reject_stale_dispatch_id(self):
        tid, r1 = self._start("文件员")
        old_did = r1["dispatch_id"]
        self.r.change(tid, "文件员", "pause", progress=20, done="中断1", next_step="继续")
        self.r.change(tid, "文件员", "authorize", user_key=self.key)
        r2 = self.d.dispatch(tid, "文件员", user_key=self.key)
        # Write stale dispatch_id into new result file
        Path(r2["result_path"]).write_text(
            json.dumps(
                {
                    "task_id": tid,
                    "dispatch_id": old_did,
                    "outcome": "deliver",
                    "done": "旧回执",
                }
            ),
            encoding="utf8",
        )
        with self.assertRaisesRegex(ValueError, "stale or mismatched dispatch_id"):
            self.d.collect(tid, "文件员", user_key=self.key)
        self.assertEqual(self.r.resume(resume_id=tid)["state"], "running")

    def test_manual_and_failed_outcome(self):
        tid, r = self._start("手动员")
        self.assertEqual(r["adapter"], "manual")
        self.assertEqual(json.loads(r["text"])["dispatch_id"], r["dispatch_id"])
        # Failed outcome pauses at current progress without auto-retry
        out = self.d.collect(
            tid,
            "手动员",
            result=json.dumps({"outcome": "failed", "done": "远端执行超时"}),
            user_key=self.key,
        )
        self.assertEqual(out["task"]["state"], "paused")
        self.assertEqual(out["task"]["progress"], 0)
        self.assertIn("超时", out["task"]["done"])
        self.assertTrue(out["task"]["next_step"])

    def test_reject_path_traversal_and_missing_key(self):
        tid, r = self._start("文件员")
        outside = self.base / "escape.json"
        outside.write_text(
            json.dumps({"task_id": tid, "dispatch_id": r["dispatch_id"], "outcome": "deliver", "done": "x"}),
            encoding="utf8",
        )
        with self.assertRaises(PermissionError):
            self.d.collect(tid, "文件员")
        with self.assertRaises(ValueError):
            self.d.collect(tid, "文件员", result_path=str(outside), user_key=self.key)

    def test_cli_envelope_and_studio_collect(self):
        tid, r = self._start("命令员")
        self.assertEqual(r["adapter"], "cli")
        self.assertEqual(r["echo"], r["dispatch_id"])

        app = Studio(self.base / "studio_home")
        self.addCleanup(app.close)
        st = app.run(dict(action="create", version=app.version, path=str(self.base / "st1"), profile="minimal"))
        st = app.run(dict(action="add", version=st["version"], name="F", adapter="file", roles=["执行"], capabilities=["开发"]))
        st = app.run(dict(action="submit", version=st["version"], actor="F", project="P", title="验证回收接口"))
        task_id = st["selected"]
        st = app.run(dict(action="authorize", version=st["version"], id=task_id))
        st = app.run(dict(action="dispatch", version=st["version"], id=task_id))
        did = st["receipt"]["dispatch_id"]
        Path(st["receipt"]["result_path"]).write_text(
            json.dumps({"task_id": task_id, "dispatch_id": did, "outcome": "deliver", "done": "回收完成"}),
            encoding="utf8",
        )
        st = app.run(dict(action="collect", version=st["version"], id=task_id))
        self.assertEqual(st["receipt"]["outcome"], "deliver")
        t = next(x for x in st["tasks"] if x["id"] == task_id)
        self.assertEqual(t["state"], "awaiting_user")
        self.assertEqual(t["progress"], 100)
