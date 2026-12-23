"""Tests for v1.2.4: contract freeze guards, pyproject.toml, 1-minute demo, and deterministic portable ZIP packaging."""
import hashlib
import json
import subprocess
import sys
import tomllib
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from build_release import build_portable_zip
from demo import run_demo
from install import FILES
from mcp_server import FORBIDDEN_TOOLS, PROTOCOL_VERSION, SERVER_NAME, SERVER_VERSION, handle_request
from station import Station

ROOT = Path(__file__).resolve().parent


class TestV100ContractFreezeAndPackaging(unittest.TestCase):
    def test_version_consistency_across_release_surfaces(self):
        self.assertEqual(SERVER_VERSION, "1.2.4")
        meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(meta["project"]["name"], "synapse-studio")
        self.assertEqual(meta["project"]["version"], "1.2.4")
        self.assertEqual(meta["project"]["dependencies"], [])
        scripts = meta["project"]["scripts"]
        self.assertEqual(scripts["synapse-studio"], "studio:main")
        self.assertEqual(scripts["synapse-cli"], "cli:main")
        self.assertEqual(scripts["synapse-demo"], "demo:main")

        self.assertIn("v1.2.4", (ROOT / "index.html").read_text(encoding="utf-8"))
        self.assertIn("v1.2.4", (ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertIn("v1.2.4", (ROOT / "README.en.md").read_text(encoding="utf-8"))
        self.assertIn("## v1.2.4", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))
        self.assertTrue((ROOT / "CONTRACTS.md").is_file())
        self.assertIn("demo.py", FILES)
        self.assertIn("CONTRACTS.md", FILES)

    def test_frozen_mcp_and_cli_contracts(self):
        self.assertEqual(PROTOCOL_VERSION, "2024-11-05")
        self.assertEqual(SERVER_NAME, "synapse-studio")

        expected_tools = {
            "list_tasks", "get_task", "get_discussion", "get_subtasks",
            "append_discussion", "submit_receipt", "apply_workflow_template",
        }
        expected_forbidden = {
            "approve_plan", "authorize", "merge", "merge_strict", "abort", "abort_plan",
            "pause_plan", "recover", "dispatch", "set_plan", "delete", "exec", "shell",
            "compact_ledger", "export_audit", "switch_station",
        }
        self.assertEqual(set(FORBIDDEN_TOOLS), expected_forbidden)

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "st"
            Station.create(root)
            t_resp = handle_request(root, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            r_resp = handle_request(root, {"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}})
            rt_resp = handle_request(root, {"jsonrpc": "2.0", "id": 3, "method": "resources/templates/list", "params": {}})
            p_resp = handle_request(root, {"jsonrpc": "2.0", "id": 4, "method": "prompts/list", "params": {}})

            self.assertEqual({t["name"] for t in t_resp["result"]["tools"]}, expected_tools)
            self.assertEqual(
                {r["uri"] for r in r_resp["result"]["resources"]},
                {
                    "synapse://station/summary",
                    "synapse://tasks/pending_approval",
                    "synapse://tasks/active",
                    "synapse://workflows/catalog",
                    "synapse://station/health",
                },
            )
            self.assertEqual(
                {r["uriTemplate"] for r in rt_resp["result"]["resourceTemplates"]},
                {"synapse://task/{task_id}/brief", "synapse://task/{task_id}/audit"},
            )
            self.assertEqual(
                {p["name"] for p in p_resp["result"]["prompts"]},
                {"handoff_brief", "readonly_review"},
            )

        cli_help = subprocess.run(
            [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(ROOT / "cli.py"), "--help"],
            capture_output=True, text=True, encoding="utf-8", check=True,
        ).stdout
        for cmd in (
            "list", "status", "discuss", "subtasks", "resume", "handoff", "recover",
            "mcp-server", "mcp-config", "mcp-install", "workflow-list", "workflow-apply",
            "audit-export", "health", "compact",
        ):
            self.assertIn(cmd, cli_help, f"missing frozen CLI subcommand: {cmd}")

    def test_isolated_demo_runs_and_returns_healthy_summary(self):
        summary = run_demo()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["version"], "1.2.4")
        self.assertEqual(summary["plan_status"], "approved")
        self.assertEqual(summary["subtask_count"], 3)
        self.assertTrue(summary["health"]["ok"])
        self.assertEqual(summary["health"]["broken_evidence"], 0)
        self.assertEqual(summary["health"]["backups_healthy"], 1)

        proc = subprocess.run(
            [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(ROOT / "demo.py"), "--json"],
            capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
        )
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["version"], "1.2.4")

    def test_portable_zip_build_is_deterministic_and_runnable(self):
        with TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "build1"
            out2 = Path(tmp) / "build2"
            r1 = build_portable_zip(out1, version="1.2.4")
            r2 = build_portable_zip(out2, version="1.2.4")

            # Deterministic build: identical bytes & SHA-256 across runs
            self.assertEqual(r1["sha256"], r2["sha256"])
            self.assertEqual(r1["bytes"], r2["bytes"])
            sha_line = Path(r1["sha256_path"]).read_text(encoding="utf-8").strip()
            self.assertTrue(sha_line.startswith(r1["sha256"] + "  "))

            # Extract portable ZIP into a fresh directory and smoke-test demo + CLI + discovery
            extract_dir = Path(tmp) / "extracted"
            with zipfile.ZipFile(r1["zip_path"], "r") as zf:
                zf.extractall(extract_dir)
            app_dir = extract_dir / "synapse-studio-v1.2.4"
            self.assertTrue((app_dir / "Start.cmd").is_file())
            self.assertTrue((app_dir / "CONTRACTS.md").is_file())
            self.assertTrue((app_dir / "pyproject.toml").is_file())

            proc = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(app_dir / "demo.py"), "--json"],
                capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
            )
            self.assertTrue(json.loads(proc.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
