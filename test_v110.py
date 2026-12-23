"""Tests for v1.1.0: rich spec context, 429/timeout fallback pools, CLI roundtable/plan-set, live hot takeover, and enriched MCP brief."""
import json
import sys
import time
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from adapters import CLI
from cli import run_cli
from context_pack import build_takeover_brief, is_failover_eligible, load_spec_context
from examples.cli_bridge import _build_prompt
from install import FILES
from mcp_server import handle_request
from scheduler import DagDispatcher
from station import Station

ROOT = Path(__file__).resolve().parent


class TestV110AutonomyFoundations(unittest.TestCase):
    def _create_three_agent_station(self, root: Path, *, fallback_pools: dict | None = None, cli_agents: set[str] | None = None):
        cli_agents = cli_agents or set()
        profile = root.parent / "profile.json"
        profile.write_text(json.dumps({
            "agents": [
                {"name": "codex", "adapter": "cli" if "codex" in cli_agents else "mock", "capabilities": ["code"]},
                {"name": "claude", "adapter": "cli" if "claude" in cli_agents else "mock", "capabilities": ["code"]},
                {"name": "gemini", "adapter": "cli" if "gemini" in cli_agents else "mock", "capabilities": ["review"]},
            ]
        }, ensure_ascii=False), encoding="utf-8")
        Station.create(root, profile=profile)
        if fallback_pools is not None:
            cfg_path = root / "config/station.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["fallback_pools"] = fallback_pools
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def test_spec_context_security_and_dispatch_injection(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "st"
            self._create_three_agent_station(root)

            # Valid spec inside station
            spec_file = root / "specs/order_feature.md"
            spec_file.parent.mkdir(parents=True, exist_ok=True)
            spec_file.write_text("# Order Feature Spec\n- Support 8/16/32 channels\n- Emit verified CSV\n", encoding="utf-8")

            # Negative controls: outside station, binary NUL, oversized
            outside = base / "outside.md"
            outside.write_text("secret", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_spec_context(root, str(outside))
            with self.assertRaises(ValueError):
                load_spec_context(root, "../outside.md")

            bin_file = root / "specs/bad.bin"
            bin_file.write_bytes(b"abc\x00def")
            with self.assertRaises(ValueError):
                load_spec_context(root, "specs/bad.bin")

            big_file = root / "specs/big.md"
            big_file.write_bytes(b"a" * 70000)
            with self.assertRaises(ValueError):
                load_spec_context(root, "specs/big.md")

            # Create task via CLI with --spec
            created = run_cli([
                "--station", str(root),
                "create",
                "--project", "demo",
                "--title", "实现多通道导出",
                "--assignee", "codex",
                "--spec", "specs/order_feature.md",
                "--next-step", "先出方案",
            ])
            task = created["task"]
            self.assertEqual(task["spec_path"], "specs/order_feature.md")
            self.assertTrue(len(task["spec_sha256"]) == 64)

            # Verify dispatch enrichment + cli_bridge prompt injection
            key = object()
            with Station(root, key) as st:
                st.relay.append_discussion(task["id"], {
                    "round": 1, "actor": "codex", "stance": "propose", "content": "建议拆分解析与校验两步",
                })
                env = st.dispatcher.enrich_envelope(st.relay.resume(resume_id=task["id"]).copy(), dispatch_id="d1")
                self.assertIn("Support 8/16/32 channels", env["spec_excerpt"])
                self.assertIn("建议拆分解析与校验两步", env["discussion_excerpt"])
                prompt = _build_prompt(env)
                self.assertIn("Task Specification", prompt)
                self.assertIn("Roundtable Consensus Context", prompt)

                # Tamper detection on spec file
                spec_file.write_text("# TAMPERED\n", encoding="utf-8")
                tb = build_takeover_brief(st, st.relay.resume(resume_id=task["id"]), [st.relay.resume(resume_id=task["id"])])
                self.assertEqual(tb["spec"]["integrity"], "tampered")
                env2 = st.dispatcher.enrich_envelope(st.relay.resume(resume_id=task["id"]).copy(), dispatch_id="d2")
                self.assertNotIn("spec_excerpt", env2)

    def test_fallback_pool_chained_429_timeout_failover_and_negative_controls(self):
        self.assertTrue(is_failover_eligible("HTTP 429 Too Many Requests"))
        self.assertTrue(is_failover_eligible("insufficient_quota on provider"))
        self.assertTrue(is_failover_eligible("anything", status="timeout"))
        self.assertFalse(is_failover_eligible("bad json", status="invalid_output"))
        self.assertFalse(is_failover_eligible("429 in test log", test_receipt={"exit_code": 1}))

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "st"
            self._create_three_agent_station(
                root,
                fallback_pools={"codex": ["claude", "gemini"]},
                cli_agents={"codex", "claude", "gemini"},
            )

            # Fake CLI runner: codex -> 429, claude -> timeout, gemini -> deliver
            calls = []

            def fake_runner(payload_json, *, cancel_event=None):
                env = json.loads(payload_json)
                actor = env["coordinator"]
                calls.append(actor)
                if actor == "codex":
                    return {
                        "status": "failed",
                        "returncode": 1,
                        "auto_result": {
                            "task_id": env["id"],
                            "dispatch_id": env["dispatch_id"],
                            "actor": actor,
                            "outcome": "failed",
                            "done": "CLI 退出码 1：Error 429 Too Many Requests (quota exceeded)",
                            "next_step": "retry",
                        },
                    }
                if actor == "claude":
                    return {
                        "status": "timeout",
                        "auto_result": {
                            "task_id": env["id"],
                            "dispatch_id": env["dispatch_id"],
                            "actor": actor,
                            "outcome": "failed",
                            "done": "CLI 执行超时（30s），已中止进程",
                            "next_step": "retry",
                        },
                    }
                return {
                    "status": "completed",
                    "returncode": 0,
                    "auto_result": {
                        "task_id": env["id"],
                        "dispatch_id": env["dispatch_id"],
                        "actor": actor,
                        "outcome": "deliver",
                        "done": "gemini 接棒完成全部工作",
                        "next_step": "",
                    },
                }

            key = object()
            with Station(root, key) as st:
                st.dispatcher.adapters["cli"] = CLI(fake_runner)
                parent = st.relay.submit("codex", "demo", "自动故障切换验证")
                plan = {
                    "summary": "单步验证链路切换",
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "impl", "title": "核心实现", "assignee": "codex", "depends_on": [], "acceptance": {"checks": ["通过"]}},
                    ],
                }
                st.relay.set_plan(parent["id"], plan, status="converged")
                st.relay.approve_plan(parent["id"], user_key=key)

                dag = DagDispatcher(st, key)
                try:
                    dag.start_parent(parent["id"])
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        p_now = st.relay.resume(resume_id=parent["id"])
                        if p_now.get("plan_status") in ("completed", "paused"):
                            break
                        time.sleep(0.05)
                finally:
                    dag.close()

                self.assertEqual(calls, ["codex", "claude", "gemini"])
                p_final = st.relay.resume(resume_id=parent["id"])
                self.assertEqual(p_final["plan_status"], "completed")
                subs = st.relay.get_subtasks(parent["id"])
                self.assertEqual(len(subs), 1)
                self.assertEqual(subs[0]["coordinator"], "gemini")
                self.assertEqual(subs[0]["state"], "merged")
                self.assertEqual(len(subs[0]["failover_history"]), 2)
                self.assertEqual(subs[0]["failover_history"][0]["from"], "codex")
                self.assertEqual(subs[0]["failover_history"][0]["to"], "claude")
                self.assertEqual(subs[0]["failover_history"][1]["from"], "claude")
                self.assertEqual(subs[0]["failover_history"][1]["to"], "gemini")

            # Negative control: test_receipt failure must NOT failover (trips breaker immediately)
            calls2 = []

            def test_fail_runner(payload_json, *, cancel_event=None):
                env = json.loads(payload_json)
                actor = env["coordinator"]
                calls2.append(actor)
                return {
                    "status": "completed",
                    "returncode": 0,
                    "auto_result": {
                        "task_id": env["id"],
                        "dispatch_id": env["dispatch_id"],
                        "actor": actor,
                        "outcome": "failed",
                        "done": "单元测试未通过（含 429 关键词但属于测试失败）",
                        "next_step": "修复代码",
                        "test_receipt": {"command": "pytest", "exit_code": 1, "passed": 0, "failed": 1},
                    },
                }

            with Station(root, key) as st:
                st.dispatcher.adapters["cli"] = CLI(test_fail_runner)
                parent2 = st.relay.submit("codex", "demo", "测试失败不切换验证")
                plan2 = {
                    "summary": "测试失败应熔断",
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "impl", "title": "核心实现", "assignee": "codex", "depends_on": [], "acceptance": {"checks": ["通过"]}},
                    ],
                }
                st.relay.set_plan(parent2["id"], plan2, status="converged")
                st.relay.approve_plan(parent2["id"], user_key=key)

                dag2 = DagDispatcher(st, key)
                try:
                    dag2.start_parent(parent2["id"])
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        p_now = st.relay.resume(resume_id=parent2["id"])
                        if p_now.get("plan_status") in ("completed", "paused"):
                            break
                        time.sleep(0.05)
                finally:
                    dag2.close()

                self.assertEqual(calls2, ["codex"])
                self.assertEqual(st.relay.resume(resume_id=parent2["id"])["plan_status"], "paused")

    def test_cli_roundtable_custom_plan_and_locked_plan_guard(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "st"
            self._create_three_agent_station(root)

            created = run_cli([
                "--station", str(root),
                "create", "--project", "demo", "--title", "圆桌自定义拆单", "--assignee", "codex",
            ])
            tid = created["task"]["id"]

            custom_plan = {
                "summary": "两步自定义分工",
                "max_concurrent": 2,
                "subtasks": [
                    {"key": "arch", "title": "接口设计", "assignee": "claude", "depends_on": [], "acceptance": {"checks": ["接口文档齐全"]}},
                    {"key": "impl", "title": "代码实现", "assignee": "codex", "depends_on": ["arch"], "acceptance": {"checks": ["单测通过"]}},
                ],
            }
            script_path = base / "rt_script.json"
            script_path.write_text(json.dumps([
                {"actor": "codex", "stance": "propose", "content": "建议拆成接口设计与实现两步", "plan": custom_plan},
                {"actor": "claude", "stance": "approve", "content": "同意两步方案"},
                {"actor": "codex", "stance": "approve", "content": "确认最终方案"},
            ], ensure_ascii=False), encoding="utf-8")

            rt = run_cli([
                "--station", str(root),
                "roundtable", tid,
                "--participants", "codex,claude",
                "--max-rounds", "3",
                "--script", str(script_path),
            ])
            self.assertTrue(rt["converged"])
            self.assertEqual(rt["converged_by"], "unanimous")
            self.assertEqual(rt["plan_status"], "converged")
            self.assertEqual(len(rt["plan"]["subtasks"]), 2)

            # Custom plan-set dry-run & write on a fresh task
            created2 = run_cli([
                "--station", str(root),
                "create", "--project", "demo", "--title", "直接自定义计划", "--assignee", "codex",
            ])
            tid2 = created2["task"]["id"]
            plan_file = base / "plan.json"
            plan_file.write_text(json.dumps(custom_plan, ensure_ascii=False), encoding="utf-8")

            dry = run_cli(["--station", str(root), "plan-set", tid2, "--plan-file", str(plan_file), "--dry-run"])
            self.assertTrue(dry["dry_run"])
            st_before = run_cli(["--station", str(root), "status", tid2])
            self.assertEqual(st_before["task"]["plan_status"], "none")

            applied = run_cli(["--station", str(root), "plan-set", tid2, "--plan-file", str(plan_file)])
            self.assertEqual(applied["plan_status"], "draft")

            # After approval, plan-set must be rejected
            key = object()
            with Station(root, key) as st:
                st.relay.approve_plan(tid2, user_key=key)
            with self.assertRaises(ValueError):
                run_cli(["--station", str(root), "plan-set", tid2, "--plan-file", str(plan_file)])

    def test_live_hot_takeover_coexists_with_open_studio_and_mcp_enriched_brief(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "st"
            self._create_three_agent_station(root)

            spec_file = root / "specs/live.md"
            spec_file.parent.mkdir(parents=True, exist_ok=True)
            spec_file.write_text("# Live Spec\nKeep Studio running during takeover.\n", encoding="utf-8")

            # Hold open Station (simulating live Studio holding lock.sqlite)
            key = object()
            with Station(root, key) as live_st:
                created = run_cli([
                    "--station", str(root),
                    "create", "--project", "demo", "--title", "在线热交接任务", "--assignee", "codex",
                    "--spec", "specs/live.md",
                ])
                tid = created["task"]["id"]

                # Read-only brief works while Studio is open
                brief_res = run_cli(["--station", str(root), "brief", tid])
                self.assertEqual(brief_res["spec"]["integrity"], "verified")
                self.assertIn("Keep Studio running during takeover", brief_res["brief_markdown"])

                # Hot takeover works while Studio is open!
                taken = run_cli([
                    "--station", str(root),
                    "takeover", tid,
                    "--from", "codex",
                    "--to", "claude",
                    "--reason", "codex 额度不足，claude 热接手",
                ])
                self.assertEqual(taken["task"]["coordinator"], "claude")
                self.assertEqual(taken["takeover_brief"]["coordinator"], "claude")
                self.assertIn("接手简报", taken["brief"])

                # Running task with active_dispatch must be rejected by takeover
                live_st.relay.change(tid, "claude", "authorize", user_key=key)
                live_st.relay.change(tid, "claude", "start", dispatch_id="live-disp-1")
                with self.assertRaises(RuntimeError):
                    run_cli([
                        "--station", str(root),
                        "takeover", tid,
                        "--to", "gemini",
                        "--reason", "尝试抢占运行中任务",
                        "--confirm",
                    ])

            # Enriched MCP resource synapse://task/{task_id}/brief includes takeover_brief
            resp = handle_request(root, {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "resources/read",
                "params": {"uri": f"synapse://task/{tid}/brief"},
            })
            payload = json.loads(resp["result"]["contents"][0]["text"])
            self.assertIn("takeover_brief", payload)
            self.assertEqual(payload["takeover_brief"]["spec"]["integrity"], "verified")
            self.assertIn("Keep Studio running during takeover", payload["takeover_brief"]["brief_markdown"])

    def test_packaging_includes_context_pack(self):
        self.assertIn("context_pack.py", FILES)
        meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("context_pack", meta["tool"]["setuptools"]["py-modules"])


if __name__ == "__main__":
    unittest.main()
