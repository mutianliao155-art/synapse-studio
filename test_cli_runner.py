import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from adapters import CLI, Dispatcher, File, Manual, Mock, SubprocessRunner
from registry import Agent, Registry
from relay import Relay
from station import Station

PROFILES = Path(__file__).parent / "profiles"

WORKER_SCRIPT = r"""
import json, sys, time
mode = sys.argv[1]
env = json.loads(sys.stdin.read())
if mode == "deliver":
    print(json.dumps({
        "task_id": env["id"],
        "dispatch_id": env["dispatch_id"],
        "actor": env["coordinator"],
        "outcome": "deliver",
        "done": "CLI 自动完成：" + env["title"],
        "artifacts": ["output.txt"],
    }, ensure_ascii=False))
elif mode == "pause":
    print(json.dumps({
        "task_id": env["id"],
        "dispatch_id": env["dispatch_id"],
        "outcome": "pause",
        "progress": 55,
        "done": "完成前半段",
        "next_step": "继续后半段",
    }, ensure_ascii=False))
elif mode == "sleep":
    time.sleep(5)
elif mode == "fail":
    sys.stderr.write("boom detail\n")
    sys.exit(7)
elif mode == "bad_dispatch":
    print(json.dumps({
        "task_id": env["id"],
        "dispatch_id": "0" * 32,
        "outcome": "deliver",
        "done": "伪造回执",
    }))
elif mode == "not_json":
    print("hello plain text")
"""


class ControlledCLITests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.worker = self.base / "worker.py"
        self.worker.write_text(WORKER_SCRIPT, encoding="utf8")
        self.key = object()

    def _make_dispatcher(self, allowlist):
        reg = Registry.load(PROFILES / "minimal.example.json")
        reg.add(Agent("外部CLI", "cli", ["执行"], ["开发"]))
        reg.add(Agent("未授权CLI", "cli", ["执行"], ["开发"]))
        relay = Relay(reg, self.key)
        self.addCleanup(relay.close)
        runner = SubprocessRunner(allowlist)
        disp = Dispatcher(
            relay,
            dict(mock=Mock(), manual=Manual(), file=File(self.base / "out"), cli=CLI(runner)),
        )
        return relay, disp

    def test_deliver_and_no_shell_injection(self):
        marker = self.base / "pwned.txt"
        relay, disp = self._make_dispatcher({
            "外部CLI": {"argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), "deliver"], "timeout": 15}
        })
        title = f'测试 & echo PWNED > "{marker}" | calc'
        tid = relay.submit("外部CLI", "SYNAPSE-OSS", title)["id"]
        relay.change(tid, "外部CLI", "authorize", user_key=self.key)
        res = disp.dispatch(tid, "外部CLI", user_key=self.key)
        self.assertEqual(res["status"], "collected")
        self.assertEqual(res["outcome"], "deliver")
        self.assertEqual(res["artifacts"], ["output.txt"])
        t = relay.resume(resume_id=tid)
        self.assertEqual(t["state"], "awaiting_user")
        self.assertEqual(t["progress"], 100)
        self.assertIsNone(t["active_dispatch"])
        self.assertFalse(marker.exists())

    def test_pause_auto_collect(self):
        relay, disp = self._make_dispatcher({
            "外部CLI": {"argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), "pause"], "timeout": 15}
        })
        tid = relay.submit("外部CLI", "SYNAPSE-OSS", "分段执行")["id"]
        relay.change(tid, "外部CLI", "authorize", user_key=self.key)
        res = disp.dispatch(tid, "外部CLI", user_key=self.key)
        self.assertEqual(res["outcome"], "pause")
        t = relay.resume(resume_id=tid)
        self.assertEqual((t["state"], t["progress"], t["next_step"]), ("paused", 55, "继续后半段"))

    def test_timeout_abort(self):
        relay, disp = self._make_dispatcher({
            "外部CLI": {"argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), "sleep"], "timeout": 0.4}
        })
        tid = relay.submit("外部CLI", "SYNAPSE-OSS", "超时任务")["id"]
        relay.change(tid, "外部CLI", "authorize", user_key=self.key)
        res = disp.dispatch(tid, "外部CLI", user_key=self.key)
        self.assertEqual(res["outcome"], "failed")
        t = relay.resume(resume_id=tid)
        self.assertEqual(t["state"], "paused")
        self.assertIn("超时", t["done"])

    def test_nonzero_exit_and_invalid_receipt(self):
        for mode, expect_text in [("fail", "退出码 7"), ("bad_dispatch", "dispatch_id"), ("not_json", "合法 JSON")]:
            relay, disp = self._make_dispatcher({
                "外部CLI": {"argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), mode], "timeout": 15}
            })
            tid = relay.submit("外部CLI", "SYNAPSE-OSS", f"异常-{mode}")["id"]
            relay.change(tid, "外部CLI", "authorize", user_key=self.key)
            res = disp.dispatch(tid, "外部CLI", user_key=self.key)
            self.assertEqual(res["outcome"], "failed")
            t = relay.resume(resume_id=tid)
            self.assertEqual(t["state"], "paused")
            self.assertEqual(t["progress"], 0)
            self.assertIn(expect_text, t["done"])

    def test_allowlist_validation_and_unlisted_agent(self):
        fake_cmd = self.base / "tool.cmd"
        fake_cmd.write_text("@echo off\n", encoding="utf8")
        for bad in [
            {},
            {"*": {"argv": [sys.executable]}},
            {"A": {"argv": f"{sys.executable} -V"}},
            {"A": {"argv": ["python", "-V"]}},
            {"A": {"argv": [r"\\evil\share\tool.exe"]}},
            {"A": {"argv": [str(fake_cmd), "a&b"]}},
            {"A": {"argv": [sys.executable], "timeout": 9999}},
        ]:
            with self.assertRaises(ValueError):
                SubprocessRunner(bad)

        relay, disp = self._make_dispatcher({
            "外部CLI": {"argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), "deliver"]}
        })
        tid = relay.submit("未授权CLI", "SYNAPSE-OSS", "未登记命令")["id"]
        relay.change(tid, "未授权CLI", "authorize", user_key=self.key)
        with self.assertRaises(PermissionError):
            disp.dispatch(tid, "未授权CLI", user_key=self.key)
        self.assertEqual(relay.resume(resume_id=tid)["state"], "paused")

    def test_station_private_allowlist_and_export_isolation(self):
        root = Station.create(self.base / "st_cli")
        allow_path = root / "config/cli_allowlist.private.json"
        allow_path.write_text(
            json.dumps({
                "本地CLI": {
                    "argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), "deliver"],
                    "timeout": 15,
                    "cwd": str(self.base),
                }
            }),
            encoding="utf8",
        )
        with Station(root, self.key) as st:
            st.registry.add(Agent("本地CLI", "cli", ["执行"], ["开发"]))
            tid = st.relay.submit("本地CLI", "P63", "站点集成")["id"]
            st.relay.change(tid, "本地CLI", "authorize", user_key=self.key)
            res = st.dispatcher.dispatch(tid, "本地CLI", user_key=self.key)
            self.assertEqual(res["outcome"], "deliver")
            self.assertEqual(st.relay.resume(resume_id=tid)["state"], "awaiting_user")
            exported = json.loads(st.export().read_text(encoding="utf8"))
            self.assertNotIn("cli_allowlist", json.dumps(exported))
            self.assertNotIn(str(self.worker), json.dumps(exported))
