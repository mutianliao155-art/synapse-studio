import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import cli
from station import Station

PROFILES = Path(__file__).parent / "profiles"


class CrossEntryCLITests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = Station.create(self.base / "station_p64", PROFILES / "minimal.example.json")
        key = object()
        with Station(self.root, key) as st:
            self.t1 = st.relay.submit("A", "SYNAPSE-OSS", "实现跨入口接力 CLI")["id"]
            self.t2 = st.relay.submit("B", "SYNAPSE-OSS", "实现跨入口文档说明")["id"]
            st.relay.change(self.t1, "A", "authorize", user_key=key)
            st.dispatcher.dispatch(self.t1, "A", user_key=key)

    def test_readonly_list_status_resume_do_not_mutate(self):
        db_path = self.root / "data/tasks.sqlite"
        before_bytes = db_path.read_bytes()

        listed = cli.run_cli(["--station", str(self.root), "list", "--project", "SYNAPSE-OSS"])
        self.assertEqual(listed["count"], 2)

        detail = cli.run_cli(["--station", str(self.root), "status", self.t1])
        self.assertEqual(detail["task"]["state"], "running")

        # Unique resume by Chinese phrase + exact ID
        r_phrase = cli.run_cli(["--station", str(self.root), "resume", "继续 接力 CLI"])
        self.assertTrue(r_phrase["matched"])
        self.assertEqual(r_phrase["task"]["id"], self.t1)

        r_id = cli.run_cli(["--station", str(self.root), "resume", f"继续 {self.t2}"])
        self.assertTrue(r_id["matched"])
        self.assertEqual(r_id["task"]["id"], self.t2)

        # Ambiguous phrase -> needs_clarification, never creates or guesses
        amb = cli.run_cli(["--station", str(self.root), "resume", "继续 跨入口"])
        self.assertFalse(amb["matched"])
        self.assertEqual(amb["state"], "needs_clarification")
        self.assertEqual(len(amb["candidates"]), 2)

        # Missing phrase -> not_found
        miss = cli.run_cli(["--station", str(self.root), "resume", "继续 不存在任务"])
        self.assertFalse(miss["matched"])
        self.assertEqual(miss["state"], "not_found")

        # Zero DB mutation after all read-only calls
        self.assertEqual(db_path.read_bytes(), before_bytes)

    def test_handoff_and_recover(self):
        # Handoff paused/pending task t2 from B -> A
        out = cli.run_cli([
            "--station", str(self.root), "handoff", self.t2,
            "--from", "B", "--to", "A", "--reason", "B 额度用尽，交由 A 接续",
        ])
        self.assertEqual(out["task"]["coordinator"], "A")
        self.assertEqual(out["task"]["state"], "pending")
        self.assertEqual(len(out["task"]["coordinator_history"]), 1)

        # Wrong actor rejected
        with self.assertRaises(PermissionError):
            cli.run_cli([
                "--station", str(self.root), "handoff", self.t2,
                "--from", "B", "--to", "A", "--reason", "重复交接",
            ])

        # Mark A unavailable and recover t1 -> B (requires --confirm)
        with Station(self.root, object()) as st:
            st.registry.set_state("A", "unavailable")
        with self.assertRaises(PermissionError):
            cli.run_cli([
                "--station", str(self.root), "recover", self.t1,
                "--to", "B", "--reason", "A 离线",
            ])
        rec = cli.run_cli([
            "--station", str(self.root), "recover", self.t1,
            "--to", "B", "--reason", "A 离线", "--confirm",
        ])
        self.assertEqual((rec["task"]["coordinator"], rec["task"]["state"]), ("B", "pending"))

    def test_subprocess_env_station_and_brief(self):
        env = dict(os.environ, SYNAPSE_STATION_DIR=str(self.root))
        out = subprocess.check_output(
            [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(Path(cli.__file__)), "resume", self.t2],
            env=env, text=True, encoding="utf8",
        )
        data = json.loads(out)
        self.assertTrue(data["matched"])
        self.assertEqual(data["task"]["id"], self.t2)

        brief = subprocess.check_output(
            [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(Path(cli.__file__)), "--brief", "status", self.t2],
            env=env, text=True, encoding="utf8",
        )
        self.assertIn("SYNAPSE-OSS", brief)
        self.assertIn("实现跨入口文档说明", brief)
