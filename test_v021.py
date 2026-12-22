import json
import sys
import tempfile
import unittest
from pathlib import Path

from cli import run_cli
from station import Agent, Station
from studio import Studio

REPO = Path(__file__).resolve().parent
BRIDGE = REPO / "examples" / "cli_bridge.py"
EXAMPLE_ALLOWLIST = REPO / "examples" / "cli_allowlist.example.json"


class TestV021BridgeArchiveStrictUI(unittest.TestCase):
    def test_example_allowlist_has_three_providers(self):
        data = json.loads(EXAMPLE_ALLOWLIST.read_text(encoding="utf-8"))
        for name in ("Codex", "Claude Code", "Gemini CLI"):
            self.assertIn(name, data)
            self.assertIsInstance(data[name]["argv"], list)
            self.assertIn("env_passthrough", data[name])

    def test_cli_bridge_dry_run_with_artifact_and_test_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Station.create(Path(tmp) / "station")
            art = root / "data" / "deliveries" / "deliverable.md"
            art.write_bytes(b"# Release Notes\nAll good.\n")
            report = root / "data" / "deliveries" / "verify.log"
            allow = {
                "Codex": {
                    "argv": [
                        sys.executable, "-B", "-E", "-S", "-X", "utf8", str(BRIDGE),
                        "--provider", "codex",
                        "--dry-run",
                        "--artifact", "data/deliveries/deliverable.md",
                        "--test-cmd", f"{sys.executable} -c \"print('PASS')\"",
                        "--report-path", "data/deliveries/verify.log",
                    ],
                    "timeout": 15,
                    "cwd": str(root),
                }
            }
            (root / "config" / "cli_allowlist.private.json").write_text(json.dumps(allow), encoding="utf-8")
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("Codex", "cli", ["exec"], ["code"]))
                tid = st.relay.submit("Codex", "P", "桥接冒烟")["id"]
                st.relay.change(tid, "Codex", "authorize", user_key=key)
                res = st.dispatcher.dispatch(tid, "Codex", user_key=key)
                self.assertEqual(res["status"], "collected")
                self.assertEqual(res["outcome"], "deliver")
                task = st.relay.resume(resume_id=tid)
                self.assertEqual(task["state"], "awaiting_user")
                self.assertEqual(task["evidence"]["artifacts"][0]["status"], "verified")
                self.assertEqual(task["evidence"]["test_receipt"]["status"], "passed")
                self.assertTrue(report.is_file())

                merged, check = st.merge(tid, "Codex", user_key=key, require_evidence=True)
                self.assertEqual(merged["state"], "merged")
                self.assertTrue(check["ok"])
                self.assertTrue(merged["merge_audit"]["has_verified_evidence"])

    def test_cli_bridge_custom_provider_and_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Station.create(Path(tmp) / "station")
            ok_tool = Path(tmp) / "fake_ok.py"
            ok_tool.write_text("import sys; _=sys.stdin.read(); print('custom cli done')", encoding="utf-8")
            fail_tool = Path(tmp) / "fake_fail.py"
            fail_tool.write_text("import sys; sys.stderr.write('boom'); sys.exit(3)", encoding="utf-8")

            allow = {
                "OKCli": {
                    "argv": [
                        sys.executable, "-B", "-E", "-S", "-X", "utf8", str(BRIDGE),
                        "--provider", "custom",
                        "--bin", sys.executable,
                        "--extra-arg", str(ok_tool),
                    ],
                    "timeout": 15,
                    "cwd": str(root),
                },
                "FailCli": {
                    "argv": [
                        sys.executable, "-B", "-E", "-S", "-X", "utf8", str(BRIDGE),
                        "--provider", "custom",
                        "--bin", sys.executable,
                        "--extra-arg", str(fail_tool),
                    ],
                    "timeout": 15,
                    "cwd": str(root),
                },
            }
            (root / "config" / "cli_allowlist.private.json").write_text(json.dumps(allow), encoding="utf-8")
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("OKCli", "cli", ["exec"], ["code"]))
                st.registry.add(Agent("FailCli", "cli", ["exec"], ["code"]))

                t1 = st.relay.submit("OKCli", "P", "正常执行")["id"]
                st.relay.change(t1, "OKCli", "authorize", user_key=key)
                r1 = st.dispatcher.dispatch(t1, "OKCli", user_key=key)
                self.assertEqual(r1["outcome"], "deliver")
                self.assertIn("custom cli done", r1["done"])

                t2 = st.relay.submit("FailCli", "P", "失败回退")["id"]
                st.relay.change(t2, "FailCli", "authorize", user_key=key)
                r2 = st.dispatcher.dispatch(t2, "FailCli", user_key=key)
                self.assertEqual(r2["outcome"], "failed")
                self.assertEqual(st.relay.resume(resume_id=t2)["state"], "paused")

    def test_archive_unarchive_and_cli_list_filtering(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Studio(Path(tmp) / "home")
            root = Path(tmp) / "station"
            try:
                app.run(dict(action="create", version=app.version, path=str(root), profile="minimal"))
                st = app.run(dict(action="submit", version=app.version, actor="A", project="P", title="归档任务"))
                tid = st["selected"]

                # Cannot archive before merged
                with self.assertRaises(ValueError):
                    app.run(dict(action="archive", version=app.version, id=tid))

                app.run(dict(action="authorize", version=app.version, id=tid))
                app.run(dict(action="dispatch", version=app.version, id=tid))
                app.run(dict(action="deliver", version=app.version, id=tid, progress=100, done="完成"))
                app.run(dict(action="merge", version=app.version, id=tid))

                archived = app.run(dict(action="archive", version=app.version, id=tid))
                self.assertTrue(next(t for t in archived["tasks"] if t["id"] == tid)["archived"])

                # CLI list hides archived by default, shows with --include-archived
                listed = run_cli(["--station", str(root), "list"])
                self.assertEqual(listed["count"], 0)
                listed_all = run_cli(["--station", str(root), "list", "--include-archived"])
                self.assertEqual(listed_all["count"], 1)

                unarchived = app.run(dict(action="unarchive", version=archived["version"], id=tid))
                self.assertFalse(next(t for t in unarchived["tasks"] if t["id"] == tid)["archived"])
            finally:
                app.close()

    def test_studio_js_has_strict_merge_and_archive_ui(self):
        js = (REPO / "studio.js").read_text(encoding="utf-8")
        for token in ("merge_strict", "require_evidence", "override_reason", "toggle_archived", "归档任务", "取消归档"):
            self.assertIn(token, js)


if __name__ == "__main__":
    unittest.main()
