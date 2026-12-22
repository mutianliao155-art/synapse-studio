import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import cli
from adapters import SubprocessRunner
from registry import Agent
from station import Station
from studio import Studio

SLOW_WORKER = r"""
import json, os, sys, time
mode = sys.argv[1]
env = json.loads(sys.stdin.read())
if mode == "slow_deliver":
    time.sleep(0.5)
    print(json.dumps({
        "task_id": env["id"],
        "dispatch_id": env["dispatch_id"],
        "outcome": "deliver",
        "done": "异步 CLI 完成",
    }, ensure_ascii=False))
elif mode == "echo_env":
    print(json.dumps({
        "task_id": env["id"],
        "dispatch_id": env["dispatch_id"],
        "outcome": "deliver",
        "done": "SECRET=" + os.environ.get("SYNAPSE_SECRET_TEST", "NONE"),
    }, ensure_ascii=False))
"""


class V011FixesTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.worker = self.base / "worker.py"
        self.worker.write_text(SLOW_WORKER, encoding="utf8")

    def test_readonly_cli_works_while_studio_holds_write_lock(self):
        app = Studio(self.base / "home")
        self.addCleanup(app.close)
        root = self.base / "st_live"
        st = app.run(dict(action="create", version=app.version, path=str(root), profile="minimal"))
        st = app.run(dict(action="submit", version=st["version"], actor="A", project="LIVE", title="并发只读检查"))
        tid = st["selected"]

        # Read-only CLI succeeds while Studio holds the exclusive write lock
        listed = cli.run_cli(["--station", str(root), "list", "--project", "LIVE"])
        self.assertEqual(listed["count"], 1)
        by_prefix = cli.run_cli(["--station", str(root), "status", tid[:8]])
        self.assertEqual(by_prefix["task"]["id"], tid)
        resumed = cli.run_cli(["--station", str(root), "resume", "继续 并发只读"])
        self.assertTrue(resumed["matched"])
        self.assertEqual(resumed["task"]["id"], tid)

        # Second write-lock open is still blocked
        with self.assertRaises(sqlite3.OperationalError):
            Station(root, object())

    def test_async_cli_dispatch_non_blocking_and_auto_collect(self):
        root = Station.create(self.base / "st_async")
        (root / "config/cli_allowlist.private.json").write_text(
            json.dumps({
                "异步CLI": {
                    "argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), "slow_deliver"],
                    "timeout": 10,
                }
            }),
            encoding="utf8",
        )
        app = Studio(self.base / "home_async")
        self.addCleanup(app.close)
        st = app.run(dict(action="open", version=app.version, path=str(root)))
        st = app.run(dict(action="add", version=st["version"], name="异步CLI", adapter="cli", roles=["执行"], capabilities=["开发"]))
        st = app.run(dict(action="submit", version=st["version"], actor="异步CLI", project="ASYNC", title="慢任务"))
        tid = st["selected"]
        st = app.run(dict(action="authorize", version=st["version"], id=tid))

        t0 = time.monotonic()
        disp = app.run(dict(action="dispatch", version=st["version"], id=tid))
        elapsed = time.monotonic() - t0
        self.assertEqual(disp["receipt"]["status"], "dispatched_async")
        self.assertLess(elapsed, 0.35)

        # UI view responds immediately while worker is still running
        snap = app.run(dict(action="view"))
        self.assertEqual(snap["tasks"][0]["state"], "running")

        # Wait for background auto-collection
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = app.state()["tasks"][0]
            if cur["state"] == "awaiting_user":
                break
            time.sleep(0.05)
        self.assertEqual(cur["state"], "awaiting_user")
        self.assertEqual(cur["progress"], 100)
        self.assertIn("异步 CLI 完成", cur["done"])

    def test_failed_run_does_not_bump_version(self):
        app = Studio(self.base / "home_ver")
        self.addCleanup(app.close)
        st = app.run(dict(action="create", version=app.version, path=str(self.base / "st_ver"), profile="minimal"))
        st = app.run(dict(action="submit", version=st["version"], actor="A", project="VER", title="版本测试"))
        v_before = st["version"]
        with self.assertRaises(ValueError):
            app.run(dict(action="unknown_action", version=v_before, id=st["selected"]))
        self.assertEqual(app.state()["version"], v_before)

    def test_minimal_env_and_cmd_quote_rejected(self):
        fake_cmd = self.base / "tool.cmd"
        fake_cmd.write_text("@echo off\n", encoding="utf8")
        with self.assertRaises(ValueError):
            SubprocessRunner({"A": {"argv": [str(fake_cmd), 'arg"quote']}})

        with patch.dict(os.environ, {"SYNAPSE_SECRET_TEST": "TOP_SECRET_VALUE"}):
            runner = SubprocessRunner({
                "A": {"argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), "echo_env"], "timeout": 10}
            })
            payload = json.dumps({"id": "t1", "dispatch_id": "d1", "coordinator": "A"})
            res = runner(payload)
            self.assertEqual(res["auto_result"]["done"], "SECRET=NONE")

            runner_pass = SubprocessRunner({
                "A": {
                    "argv": [sys.executable, "-B", "-X", "utf8", str(self.worker), "echo_env"],
                    "timeout": 10,
                    "env_passthrough": ["SYNAPSE_SECRET_TEST"],
                }
            })
            res2 = runner_pass(payload)
            self.assertEqual(res2["auto_result"]["done"], "SECRET=TOP_SECRET_VALUE")
