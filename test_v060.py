"""Tests for v0.6.0: reusable multi-agent workflow templates across Engine, CLI, Studio, and MCP."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cli import run_cli
from install import FILES, install
from mcp_server import FORBIDDEN_TOOLS, handle_request
from registry import Agent
from station import Station
from studio import Studio
from workflows import get_workflow, list_workflows, render_workflow_plan

ROOT = Path(__file__).resolve().parent


def _mk_station(root: Path):
    Station.create(root)
    key = object()
    st = Station(root, key)
    st.registry.add(Agent("Dev", "mock", ["dev"], ["code"]))
    st.registry.add(Agent("Rev", "mock", ["review"], ["audit"]))
    st.registry.add(Agent("Aud", "mock", ["signoff"], ["verify"]))
    st.registry.add(Agent("PausedAgent", "mock", ["dev"], ["code"], state="paused"))
    return st, key


class TestV060WorkflowTemplates(unittest.TestCase):
    def test_catalog_and_all_three_templates_render_valid_dags(self):
        wfs = list_workflows()
        ids = [w["id"] for w in wfs]
        self.assertEqual(ids, ["dev-review-signoff", "parallel-audit", "roundtable-plan"])
        # Deep-copy isolation: mutating returned catalog must not affect built-ins
        wfs[0]["title"] = "MUTATED"
        self.assertNotEqual(get_workflow("dev-review-signoff")["title"], "MUTATED")

        active = {"Dev", "Rev", "Aud"}

        p1 = render_workflow_plan(
            "dev-review-signoff",
            goal="实现登录限流",
            role_map={"developer": "Dev", "reviewer": "Rev", "auditor": "Aud"},
            active_members=active,
        )
        self.assertEqual(p1["max_concurrent"], 1)
        self.assertEqual([s["key"] for s in p1["subtasks"]], ["implement", "pre_review", "signoff"])
        self.assertEqual(p1["subtasks"][1]["depends_on"], ["implement"])
        self.assertEqual(p1["subtasks"][2]["depends_on"], ["pre_review"])

        p2 = render_workflow_plan(
            "parallel-audit",
            goal="发布前独立审计",
            role_map={"security": "Rev", "quality": "Aud", "lead": "Dev"},
            active_members=active,
        )
        self.assertEqual(p2["max_concurrent"], 2)
        self.assertEqual(p2["subtasks"][0]["depends_on"], [])
        self.assertEqual(p2["subtasks"][1]["depends_on"], [])
        self.assertEqual(p2["subtasks"][2]["depends_on"], ["audit_security", "audit_quality"])

        p3 = render_workflow_plan(
            "roundtable-plan",
            goal="重构存储层",
            role_map={"architect": "Dev", "challenger": "Rev", "coordinator": "Aud"},
            active_members=active,
            max_concurrent=3,
        )
        self.assertEqual(p3["max_concurrent"], 3)
        self.assertEqual([s["key"] for s in p3["subtasks"]], ["propose", "critique", "converge"])

    def test_negative_controls_for_roles_agents_goal_and_concurrency(self):
        active = {"Dev", "Rev", "Aud"}
        base_map = {"developer": "Dev", "reviewer": "Rev", "auditor": "Aud"}

        # Unknown template
        with self.assertRaises(ValueError):
            render_workflow_plan("nonexistent", goal="x", role_map=base_map, active_members=active)
        # Missing role
        with self.assertRaises(ValueError):
            render_workflow_plan("dev-review-signoff", goal="x", role_map={"developer": "Dev"}, active_members=active)
        # Extra unknown role and mixed-type role_map keys
        with self.assertRaises(ValueError):
            render_workflow_plan(
                "dev-review-signoff",
                goal="x",
                role_map=dict(base_map, extra="Dev"),
                active_members=active,
            )
        with self.assertRaises(ValueError):
            render_workflow_plan(
                "dev-review-signoff",
                goal="x",
                role_map={1: "Dev", "developer": "Dev", "reviewer": "Rev", "auditor": "Aud"},
                active_members=active,
            )
        # Agent name with ANSI / control chars / newline rejected
        with self.assertRaises(ValueError):
            render_workflow_plan(
                "dev-review-signoff",
                goal="x",
                role_map={"developer": "Dev\nEvil", "reviewer": "Rev", "auditor": "Aud"},
                active_members=active,
            )
        # Inactive / nonexistent agent
        with self.assertRaises(ValueError):
            render_workflow_plan(
                "dev-review-signoff",
                goal="x",
                role_map={"developer": "Dev", "reviewer": "PausedAgent", "auditor": "Aud"},
                active_members=active,
            )
        # Empty, non-string, too-long, NUL, and lone-surrogate goals
        for bad_goal in ("", "   ", 123, "a" * 141, "bad\x00goal", "bad\ud800goal"):
            with self.assertRaises(ValueError):
                render_workflow_plan("dev-review-signoff", goal=bad_goal, role_map=base_map, active_members=active)
        # Invalid max_concurrent (including bool)
        for bad_conc in (0, 5, True, "2"):
            with self.assertRaises(ValueError):
                render_workflow_plan(
                    "dev-review-signoff", goal="ok", role_map=base_map, active_members=active, max_concurrent=bad_conc
                )

    def test_cli_workflow_list_dry_run_apply_and_locked_plan_guard(self):
        # workflow-list needs no --station
        listed = run_cli(["workflow-list"])
        self.assertEqual(len(listed["workflows"]), 3)
        self.assertIn("dev-review-signoff", listed["brief"])

        with tempfile.TemporaryDirectory() as tmp:
            st_dir = Path(tmp) / "st"
            st, key = _mk_station(st_dir)
            try:
                task = st.relay.submit("Dev", "proj", "CLI 模板测试")
                tid = task["id"]
            finally:
                st.close()

            # --dry-run must NOT mutate the task
            dry = run_cli([
                "--station", str(st_dir), "workflow-apply", tid,
                "--template", "parallel-audit",
                "--role", "security=Rev", "--role", "quality=Aud", "--role", "lead=Dev",
                "--dry-run",
            ])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(len(dry["plan"]["subtasks"]), 3)
            after_dry = run_cli(["--station", str(st_dir), "status", tid])
            self.assertEqual(after_dry["task"].get("plan_status", "none"), "none")

            # Duplicate --role rejected
            with self.assertRaises(ValueError):
                run_cli([
                    "--station", str(st_dir), "workflow-apply", tid,
                    "--template", "parallel-audit",
                    "--role", "security=Rev", "--role", "security=Aud", "--role", "lead=Dev",
                ])

            # Apply writes DRAFT plan only (never auto-approves or dispatches)
            applied = run_cli([
                "--station", str(st_dir), "workflow-apply", tid[:8],
                "--template", "dev-review-signoff",
                "--role", "developer=Dev", "--role", "reviewer=Rev", "--role", "auditor=Aud",
                "--goal", "实现新特性",
            ])
            self.assertFalse(applied["dry_run"])
            self.assertEqual(applied["plan_status"], "draft")
            self.assertTrue(applied["plan_sha256"])

            # Approve plan -> now locked; subsequent workflow-apply must fail
            st2 = Station(st_dir, key)
            try:
                st2.relay.approve_plan(tid, user_key=key)
            finally:
                st2.close()
            with self.assertRaises(ValueError):
                run_cli([
                    "--station", str(st_dir), "workflow-apply", tid,
                    "--template", "roundtable-plan",
                    "--role", "architect=Dev", "--role", "challenger=Rev", "--role", "coordinator=Aud",
                ])

    def test_studio_api_apply_workflow_version_lock_and_draft_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Studio(Path(tmp))
            try:
                st_dir = Path(tmp) / "workstation"
                v = app.state()["version"]
                st_state = app.run({"action": "create", "path": str(st_dir), "profile": "personal", "version": v})
                self.assertEqual(len(st_state["workflows"]), 3)
                sub = app.run({"action": "submit", "actor": "开发者", "project": "P", "title": "UI模板测试", "version": st_state["version"]})
                tid = sub["selected"]
                ver = sub["version"]

                # Stale version rejected
                with self.assertRaises(ValueError):
                    app.run({
                        "action": "apply_workflow", "id": tid, "template": "parallel-audit",
                        "role_map": {"security": "复核员", "quality": "设计师", "lead": "开发者"},
                        "version": ver - 1,
                    })

                # Invalid non-string goal rejected
                with self.assertRaises(ValueError):
                    app.run({
                        "action": "apply_workflow", "id": tid, "template": "parallel-audit",
                        "role_map": {"security": "复核员", "quality": "设计师", "lead": "开发者"},
                        "goal": 999,
                        "version": ver,
                    })

                # Valid apply_workflow writes draft plan & bumps version
                res = app.run({
                    "action": "apply_workflow", "id": tid, "template": "parallel-audit",
                    "role_map": {"security": "复核员", "quality": "设计师", "lead": "开发者"},
                    "goal": "",
                    "version": ver,
                })
                self.assertGreater(res["version"], ver)
                t = next(x for x in res["tasks"] if x["id"] == tid)
                self.assertEqual(t["plan_status"], "draft")
                self.assertEqual(len(t["plan"]["subtasks"]), 3)
                # No subtasks materialized before human approval
                self.assertEqual([x for x in res["tasks"] if x.get("parent_id") == tid], [])
            finally:
                app.close()

    def test_mcp_workflow_resource_and_draft_tool_online_and_security(self):
        with tempfile.TemporaryDirectory() as tmp:
            st_dir = Path(tmp) / "st"
            st, key = _mk_station(st_dir)
            try:
                task = st.relay.submit("Dev", "proj", "MCP 模板任务")
                tid = task["id"]

                # Online while Station is actively open: read catalog resource
                cat_resp = handle_request(st_dir, {
                    "jsonrpc": "2.0", "id": 1, "method": "resources/read",
                    "params": {"uri": "synapse://workflows/catalog"},
                })
                cat = json.loads(cat_resp["result"]["contents"][0]["text"])
                self.assertEqual(cat["count"], 3)

                # Apply workflow template via MCP -> draft only, never approves/dispatches
                call_resp = handle_request(st_dir, {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {
                        "name": "apply_workflow_template",
                        "arguments": {
                            "task_id": tid[:8],
                            "template": "roundtable-plan",
                            "role_map": {"architect": "Dev", "challenger": "Rev", "coordinator": "Aud"},
                        },
                    },
                })
                self.assertFalse(call_resp["result"]["isError"], call_resp)
                payload = json.loads(call_resp["result"]["content"][0]["text"])
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["plan_status"], "draft")
                self.assertEqual(payload["subtask_count"], 3)

                # Verify task still pending & unapproved, zero children
                cur = st.relay.resume(resume_id=tid)
                self.assertEqual(cur["state"], "pending")
                self.assertEqual(cur["plan_status"], "draft")

                # Lone surrogate rejected at protocol level (-32600)
                surr_resp = handle_request(st_dir, {
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {
                        "name": "apply_workflow_template",
                        "arguments": {
                            "task_id": tid,
                            "template": "roundtable-plan",
                            "role_map": {"architect": "Dev", "challenger": "Rev", "coordinator": "Aud"},
                            "goal": "bad\ud800surrogate",
                        },
                    },
                })
                self.assertEqual(surr_resp["error"]["code"], -32600)

                # Approve plan -> MCP apply_workflow_template must now return isError=True
                _, children = st.relay.approve_plan(tid, user_key=key)
                locked_resp = handle_request(st_dir, {
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {
                        "name": "apply_workflow_template",
                        "arguments": {
                            "task_id": tid,
                            "template": "parallel-audit",
                            "role_map": {"security": "Rev", "quality": "Aud", "lead": "Dev"},
                        },
                    },
                })
                self.assertTrue(locked_resp["result"]["isError"])

                # Applying workflow to a child subtask must also be rejected
                child_id = children[0]["id"]
                child_resp = handle_request(st_dir, {
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {
                        "name": "apply_workflow_template",
                        "arguments": {
                            "task_id": child_id,
                            "template": "parallel-audit",
                            "role_map": {"security": "Rev", "quality": "Aud", "lead": "Dev"},
                        },
                    },
                })
                self.assertTrue(child_resp["result"]["isError"])

                # All 13 forbidden human-gate tools remain blocked
                self.assertGreaterEqual(len(FORBIDDEN_TOOLS), 13)
                for bad in ("approve_plan", "authorize", "dispatch", "set_plan", "merge"):
                    r = handle_request(st_dir, {
                        "jsonrpc": "2.0", "id": 99, "method": "tools/call",
                        "params": {"name": bad, "arguments": {"task_id": tid}},
                    })
                    self.assertEqual(r["error"]["code"], -32601)
            finally:
                st.close()

    def test_installer_bundles_workflows_py(self):
        self.assertIn("workflows.py", FILES)
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = install(Path(tmp) / "installed").parent
            self.assertTrue((app_dir / "workflows.py").is_file())
            proc = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(app_dir / "cli.py"), "workflow-list"],
                capture_output=True, text=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(len(out["workflows"]), 3)


if __name__ == "__main__":
    unittest.main()
