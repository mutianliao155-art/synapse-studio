"""Tests for v0.7.0: audit timeline & evidence-chain export, station health/backup self-check, and human-confirmed ledger compaction."""
import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from audit import build_audit_report, compact_station_ledger, export_audit_bundle, render_audit_markdown, station_health_check
from cli import run_cli
from install import FILES, install
from mcp_server import FORBIDDEN_TOOLS, handle_request
from registry import Agent
from station import Station
from studio import Studio

ROOT = Path(__file__).resolve().parent


def _snapshot_tree(root: Path) -> dict:
    snap = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file():
            st = p.stat()
            snap[rel] = (st.st_size, st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        elif p.is_dir():
            snap[rel + "/"] = ("dir",)
    return snap


def _build_rich_station(root: Path):
    """Create a station with:
    - a merged task with verified artifact + discussion + handoff + merge_audit
    - a parent task with an approved plan & child subtask
    - a healthy backup snapshot
    """
    Station.create(root)
    key = object()
    with Station(root, key) as st:
        st.registry.add(Agent("Dev", "manual", ["dev"], ["code"]))
        st.registry.add(Agent("Rev", "manual", ["review"], ["audit"]))
        st.registry.add(Agent("Aud", "manual", ["signoff"], ["verify"]))

        # Task 1: handoff + discussion + artifact + verified merge
        t1 = st.relay.submit("Dev", "AlphaProj", "实现审计导出模块")
        st.relay.append_discussion(t1["id"], {
            "round": 1, "actor": "Rev", "stance": "approve", "content": "边界清晰，同意方案",
        })
        st.relay.change(t1["id"], "Dev", "handoff", target="Rev", reason="转交复核")
        st.relay.change(t1["id"], "Rev", "authorize", user_key=key)
        st.dispatcher.dispatch(t1["id"], "Rev", user_key=key)
        cur = st.relay.resume(resume_id=t1["id"])
        art_file = st.root / "data/deliveries/proof.txt"
        art_file.write_text("verified-content-v070\n", encoding="utf-8")
        art_sha = hashlib.sha256(art_file.read_bytes()).hexdigest()
        st.dispatcher.collect(
            t1["id"],
            "Rev",
            {
                "task_id": t1["id"],
                "actor": "Rev",
                "dispatch_id": cur["active_dispatch"],
                "outcome": "deliver",
                "progress": 100,
                "done": "完成并附带产物校验",
                "artifacts": [{"path": "data/deliveries/proof.txt", "sha256": art_sha}],
            },
            require_dispatch_id=True,
            user_key=key,
        )
        st.merge(t1["id"], "Rev", user_key=key, require_evidence=True)

        # Task 2: parent with approved plan -> child subtask
        t2 = st.relay.submit("Dev", "AlphaProj", "主线拆单任务")
        plan = {
            "summary": "two step",
            "max_concurrent": 1,
            "subtasks": [
                {"key": "s1", "title": "步骤一", "assignee": "Dev", "depends_on": []},
                {"key": "s2", "title": "步骤二", "assignee": "Aud", "depends_on": ["s1"]},
            ],
        }
        up2 = st.relay.set_plan(t2["id"], plan)
        _, subs = st.relay.approve_plan(t2["id"], user_key=key, expected_sha256=up2["plan_sha256"])

        backup_dir = st.backup()
        return t1["id"], t2["id"], subs[0]["id"], art_file, backup_dir


class TestV070AuditHealthAndCompact(unittest.TestCase):
    def test_audit_report_timeline_markdown_json_and_zero_write_cli(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            t1_id, t2_id, sub_id, _, _ = _build_rich_station(root)

            # Closed station snapshot BEFORE read-only CLI calls
            before = _snapshot_tree(root)

            # 1. CLI audit-export (markdown stdout) — strictly zero-write
            md_res = run_cli(["--station", str(root), "audit-export", "--format", "markdown"])
            self.assertFalse(md_res["saved"])
            self.assertIn("Synapse Studio 审计与证据链报告", md_res["markdown"])
            self.assertIn("data/deliveries/proof.txt", md_res["markdown"])
            self.assertIn("handoff", md_res["markdown"])
            self.assertIn("discussion", md_res["markdown"])
            self.assertIn("merge_audit", md_res["markdown"])
            self.assertEqual(_snapshot_tree(root), before)

            # 2. CLI audit-export (single parent task JSON) includes child subtasks & zero-write
            j_res = run_cli(["--station", str(root), "audit-export", "--task", t2_id[:8], "--format", "json"])
            ids = [t["id"] for t in j_res["report"]["tasks"]]
            self.assertIn(t2_id, ids)
            self.assertIn(sub_id, ids)
            self.assertEqual(_snapshot_tree(root), before)

            # 3. CLI health — strictly zero-write (even while checking backups!)
            h_res = run_cli(["--station", str(root), "health"])
            self.assertTrue(h_res["ok"])
            self.assertTrue(h_res["sqlite_integrity"])
            self.assertTrue(h_res["identity_match"])
            self.assertEqual(h_res["backups"]["healthy"], 1)
            self.assertEqual(h_res["backups"]["unhealthy"], 0)
            self.assertEqual(_snapshot_tree(root), before)

            # 4. CLI audit-export --save writes ONLY to exports/ with verified sha256, zero SQLite mutation
            saved = run_cli(["--station", str(root), "audit-export", "--format", "markdown", "--save"])
            self.assertTrue(saved["saved"])
            out_path = Path(saved["path"])
            self.assertTrue(out_path.is_file())
            self.assertEqual(out_path.parent, (root / "exports").resolve())
            self.assertEqual(hashlib.sha256(out_path.read_bytes()).hexdigest(), saved["sha256"])
            self.assertFalse((root / "data/tasks.sqlite-wal").exists())
            self.assertFalse((root / "data/tasks.sqlite-shm").exists())

    def test_health_detects_tampered_artifact_and_corrupted_backup(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            _, _, _, art_file, backup_dir = _build_rich_station(root)

            # Tamper artifact AND corrupt backup sqlite
            art_file.write_text("tampered-content!\n", encoding="utf-8")
            (backup_dir / "tasks.sqlite").write_bytes(b"not-a-valid-sqlite-file")

            before = _snapshot_tree(root)
            h_res = run_cli(["--station", str(root), "health"])
            self.assertFalse(h_res["ok"])
            self.assertEqual(len(h_res["broken_evidence_tasks"]), 1)
            self.assertEqual(h_res["backups"]["unhealthy"], 1)
            self.assertEqual(h_res["backups"]["healthy"], 0)
            # Still strictly zero-write!
            self.assertEqual(_snapshot_tree(root), before)

    def test_compact_requires_confirm_blocks_running_and_preserves_data(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            t1_id, t2_id, sub_id, _, _ = _build_rich_station(root)

            # 1. Missing --confirm MUST fail
            with self.assertRaises(PermissionError):
                run_cli(["--station", str(root), "compact"])

            # 2. Authorize & dispatch a subtask -> compact --confirm MUST refuse WITHOUT resetting it
            key = object()
            with Station(root, key, skip_reset=True) as st:
                st.relay.change(sub_id, "Dev", "authorize", user_key=key)
                st.dispatcher.dispatch(sub_id, "Dev", user_key=key)
                disp_id = st.relay.resume(resume_id=sub_id)["active_dispatch"]

            with self.assertRaises(ValueError):
                run_cli(["--station", str(root), "compact", "--confirm"])

            # Confirm the running subtask & active_dispatch were NOT reset!
            after_refuse = run_cli(["--station", str(root), "status", sub_id])
            self.assertEqual(after_refuse["task"]["state"], "running")
            self.assertEqual(after_refuse["task"]["active_dispatch"], disp_id)

            # 3. Pause the running subtask & approved parent plan -> compact --confirm succeeds & preserves all tasks
            with Station(root, key, skip_reset=True) as st:
                st.relay.change(sub_id, "Dev", "pause", progress=50, done="暂停以维护", next_step="稍后继续")
                st.relay.pause_plan(t2_id, reason="维护前暂停计划")

            c_res = run_cli(["--station", str(root), "compact", "--confirm"])
            self.assertTrue(c_res["ok"])
            self.assertTrue(c_res["integrity_ok"])
            self.assertGreaterEqual(c_res["task_count"], 4)
            # Original merged task + evidence still intact
            t1_after = run_cli(["--station", str(root), "status", t1_id])
            self.assertEqual(t1_after["task"]["state"], "merged")
            self.assertTrue(t1_after["evidence_check"]["ok"])

    def test_mcp_health_and_task_audit_resources_and_forbidden_tools(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "station"
            t1_id, _, _, _, _ = _build_rich_station(root)

            # New maintenance/export tools remain strictly forbidden in MCP
            for tool in ("compact_ledger", "export_audit", "switch_station"):
                self.assertIn(tool, FORBIDDEN_TOOLS)
                resp = handle_request(root, {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": tool, "arguments": {}},
                })
                self.assertTrue("error" in resp or resp.get("result", {}).get("isError"))

            before = _snapshot_tree(root)
            # Read-only resources work over real Stdio subprocess
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/templates/list", "params": {}},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "synapse://station/health"}},
                {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": f"synapse://task/{t1_id[:8]}/audit"}},
            ]
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "cli.py"), "--station", str(root), "mcp-server"],
                input="\n".join(json.dumps(r) for r in reqs) + "\n",
                text=True, capture_output=True, timeout=20, check=True, encoding="utf-8",
            )
            by_id = {json.loads(line)["id"]: json.loads(line) for line in proc.stdout.strip().splitlines()}
            uris = [r["uri"] for r in by_id[2]["result"]["resources"]]
            self.assertIn("synapse://station/health", uris)
            tpls = [r["uriTemplate"] for r in by_id[3]["result"]["resourceTemplates"]]
            self.assertIn("synapse://task/{task_id}/audit", tpls)

            health_body = json.loads(by_id[4]["result"]["contents"][0]["text"])
            self.assertTrue(health_body["ok"])
            audit_body = json.loads(by_id[5]["result"]["contents"][0]["text"])
            self.assertEqual(audit_body["target_task_id"], t1_id)
            self.assertEqual(audit_body["summary"]["verified_artifacts"], 1)
            # Zero-write guarantee over MCP resources too!
            self.assertEqual(_snapshot_tree(root), before)

    def test_studio_api_health_audit_export_compact_and_install_bundle(self):
        self.assertIn("audit.py", FILES)
        with TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "installed_app"
            install(app_dir)
            self.assertTrue((app_dir / "audit.py").is_file())

            home = Path(tmp) / "studio_home"
            s1_dir = Path(tmp) / "st1"
            s2_dir = Path(tmp) / "st2"
            t1_id, _, _, _, _ = _build_rich_station(s1_dir)
            Station.create(s2_dir)

            studio = Studio(home)
            try:
                st = studio.run({"action": "open", "path": str(s1_dir), "version": 0})
                ver = st["version"]

                # Health check does NOT bump version
                h = studio.run({"action": "health", "version": ver})
                self.assertTrue(h["health"]["ok"])
                self.assertEqual(h["version"], ver)

                # Audit export does NOT bump version and writes file to exports/
                ae = studio.run({"action": "audit_export", "format": "json", "id": t1_id, "version": ver})
                self.assertEqual(ae["version"], ver)
                self.assertTrue(Path(ae["output"]).is_file())
                self.assertEqual(ae["audit_export"]["format"], "json")

                # Compact succeeds when no active/authorized tasks and bumps version
                cp = studio.run({"action": "compact", "version": ver})
                self.assertTrue(cp["compact"]["ok"])
                self.assertEqual(cp["version"], ver + 1)

                # Multi-station switch to s2 and back to s1 via recent
                s2 = studio.run({"action": "open", "path": str(s2_dir), "version": cp["version"]})
                self.assertEqual(Path(s2["root"]), s2_dir.resolve())
                back = studio.run({"action": "recent", "path": str(s1_dir.resolve()), "version": s2["version"]})
                self.assertEqual(Path(back["root"]), s1_dir.resolve())
            finally:
                studio.close()


if __name__ == "__main__":
    unittest.main()
