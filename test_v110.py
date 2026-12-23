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

    def test_v111_process_tree_termination_on_timeout(self):
        import os
        import subprocess
        from adapters import SubprocessRunner

        self.assertFalse(is_failover_eligible("timeout", status="timeout", process_tree_terminated=False))
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            pid_file = base / "grandchild.pid"
            child_script = base / "spawn_nested.py"
            child_script.write_text(
                "import os, subprocess, sys, time\n"
                "sys.stdin.read()\n"
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                f"open(r'{pid_file}', 'w', encoding='utf-8').write(str(p.pid))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            runner = SubprocessRunner({
                "claude": {"argv": [sys.executable, str(child_script)], "timeout": 0.6},
            })
            payload = json.dumps({"id": "t1", "dispatch_id": "d1", "coordinator": "claude"})
            res = runner(payload)
            self.assertEqual(res["status"], "timeout")
            self.assertTrue(res["process_tree_terminated"])
            self.assertTrue(pid_file.exists(), "grandchild should have been spawned before timeout")
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Verify grandchild process is already dead immediately after runner returns
            if os.name == "nt":
                import ctypes
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                h = k32.OpenProcess(0x1000, False, gc_pid)  # PROCESS_QUERY_LIMITED_INFORMATION
                if h:
                    code = ctypes.c_uint32()
                    k32.GetExitCodeProcess(h, ctypes.byref(code))
                    k32.CloseHandle(h)
                    self.assertNotEqual(code.value, 259, "grandchild process must not remain STILL_ACTIVE")
            else:
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)

    def test_v111_wrong_receipt_identity_blocks_failover(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "st"
            self._create_three_agent_station(
                root,
                fallback_pools={"codex": ["claude", "gemini"]},
                cli_agents={"codex", "claude", "gemini"},
            )
            calls = []

            def bad_identity_runner(payload_json, *, cancel_event=None):
                env = json.loads(payload_json)
                calls.append(env["coordinator"])
                return {
                    "status": "failed",
                    "returncode": 1,
                    "auto_result": {
                        "task_id": "wrong-task-id",
                        "dispatch_id": "stale-dispatch-id",
                        "actor": "unrelated-actor",
                        "outcome": "failed",
                        "done": "HTTP 429 Too Many Requests",
                        "next_step": "retry",
                    },
                }

            key = object()
            with Station(root, key) as st:
                st.dispatcher.adapters["cli"] = CLI(bad_identity_runner)
                parent = st.relay.submit("codex", "demo", "错误身份回执阻断切换验证")
                plan = {
                    "summary": "单步身份校验",
                    "max_concurrent": 1,
                    "subtasks": [
                        {"key": "impl", "title": "实现", "assignee": "codex", "depends_on": [], "acceptance": {"checks": ["通过"]}},
                    ],
                }
                st.relay.set_plan(parent["id"], plan, status="converged")
                st.relay.approve_plan(parent["id"], user_key=key)

                dag = DagDispatcher(st, key)
                try:
                    dag.start_parent(parent["id"])
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        if st.relay.resume(resume_id=parent["id"]).get("plan_status") in ("completed", "paused"):
                            break
                        time.sleep(0.05)
                finally:
                    dag.close()

                self.assertEqual(calls, ["codex"])
                self.assertEqual(st.relay.resume(resume_id=parent["id"])["plan_status"], "paused")
                subs = st.relay.get_subtasks(parent["id"])
                self.assertEqual(subs[0]["coordinator"], "codex")
                self.assertEqual(subs[0].get("failover_history") or [], [])

    def test_v111_roundtable_rejects_failed_cli_and_exhausted_script(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "st"
            self._create_three_agent_station(root, cli_agents={"codex", "claude"})
            fail_cli = base / "fail_429.py"
            fail_cli.write_text("import sys; sys.stdin.read(); sys.stderr.write('HTTP 429\\n'); sys.exit(1)\n", encoding="utf-8")
            (root / "config/cli_allowlist.private.json").write_text(
                json.dumps({
                    "codex": {"argv": [sys.executable, str(fail_cli)], "timeout": 10},
                    "claude": {"argv": [sys.executable, str(fail_cli)], "timeout": 10},
                }),
                encoding="utf-8",
            )
            created = run_cli([
                "--station", str(root),
                "create", "--project", "demo", "--title", "圆桌失败负控", "--assignee", "codex",
            ])
            tid = created["task"]["id"]
            draft_plan = {
                "summary": "初始草案",
                "max_concurrent": 1,
                "subtasks": [{"key": "a", "title": "步骤A", "assignee": "codex", "depends_on": [], "acceptance": {"checks": ["ok"]}}],
            }
            plan_file = base / "draft.json"
            plan_file.write_text(json.dumps(draft_plan, ensure_ascii=False), encoding="utf-8")
            run_cli(["--station", str(root), "plan-set", tid, "--plan-file", str(plan_file)])

            # Failed CLI must interrupt roundtable without fake approve or converged plan
            with self.assertRaises(RuntimeError):
                run_cli(["--station", str(root), "roundtable", tid, "--participants", "codex,claude", "--max-rounds", "2"])
            st_after = run_cli(["--station", str(root), "status", tid])["task"]
            self.assertEqual(st_after["plan_status"], "draft")
            self.assertEqual(len(st_after.get("discussion") or []), 0)

            # Exhausted script must not fabricate approve votes, while preserving valid recorded turns
            short_script = base / "short_script.json"
            short_script.write_text(json.dumps([
                {"actor": "codex", "stance": "propose", "content": "先出第一版方案"},
            ], ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                run_cli([
                    "--station", str(root), "roundtable", tid,
                    "--participants", "codex,claude", "--max-rounds", "2", "--script", str(short_script),
                ])
            st_after2 = run_cli(["--station", str(root), "status", tid])["task"]
            self.assertEqual(st_after2["plan_status"], "draft")
            self.assertEqual(len(st_after2.get("discussion") or []), 1)
            self.assertEqual(st_after2["discussion"][0]["stance"], "propose")

    def test_v111_internal_junction_rejected_and_tampered_excerpt_redacted(self):
        import os
        import subprocess
        from mcp_server import SERVER_VERSION

        contracts_txt = (ROOT / "CONTRACTS.md").read_text(encoding="utf-8")
        self.assertIn(f'"version": "{SERVER_VERSION}"', contracts_txt)

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "st"
            self._create_three_agent_station(root)
            real_dir = root / "specs/real"
            real_dir.mkdir(parents=True, exist_ok=True)
            spec_file = real_dir / "s.md"
            spec_file.write_text("# Real Spec\nSecret line\n", encoding="utf-8")

            if os.name == "nt":
                junc_dir = root / "specs/junc_inside"
                r = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(junc_dir), str(real_dir)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
                if r.returncode == 0:
                    with self.assertRaises(ValueError):
                        load_spec_context(root, "specs/junc_inside/s.md")
                    with self.assertRaises(ValueError):
                        load_spec_context(root, str(junc_dir / "s.md"))

            created = run_cli([
                "--station", str(root),
                "create", "--project", "demo", "--title", "篡改脱敏验证", "--assignee", "codex",
                "--spec", "specs/real/s.md",
            ])
            tid = created["task"]["id"]
            spec_file.write_text("# TAMPERED PAYLOAD\n", encoding="utf-8")
            with Station(root, object()) as st:
                t = st.relay.resume(resume_id=tid)
                tb = build_takeover_brief(st, t, [t])
                self.assertEqual(tb["spec"]["integrity"], "tampered")
                self.assertEqual(tb["spec"]["excerpt"], "")

    def test_v112_non_timeout_429_kills_background_child_and_toctou_junction_swap_blocked(self):
        import os
        import subprocess
        from unittest import mock
        from adapters import SubprocessRunner

        # 1. Non-timeout HTTP 429 exit must terminate spawned background child before returning
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            pid_file = base / "bg.pid"
            script = base / "fail_with_bg.py"
            script.write_text(
                "import subprocess, sys\n"
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                f"open(r'{pid_file}', 'w', encoding='utf-8').write(str(p.pid))\n"
                "sys.stdin.read()\n"
                "sys.stderr.write('HTTP 429 Too Many Requests\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            runner = SubprocessRunner({
                "codex": {"argv": [sys.executable, str(script)], "timeout": 10.0},
            })
            res = runner(json.dumps({"id": "t2", "dispatch_id": "d2", "coordinator": "codex"}))
            self.assertEqual(res["status"], "failed")
            self.assertTrue(res["process_tree_terminated"])
            self.assertTrue(pid_file.exists())
            bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if os.name == "nt":
                import ctypes
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                h = k32.OpenProcess(0x1000, False, bg_pid)
                if h:
                    code = ctypes.c_uint32()
                    k32.GetExitCodeProcess(h, ctypes.byref(code))
                    k32.CloseHandle(h)
                    self.assertNotEqual(code.value, 259, "background child must not survive non-timeout 429 failure")
            else:
                with self.assertRaises(ProcessLookupError):
                    os.kill(bg_pid, 0)

        # 2. TOCTOU directory-junction swap right before os.open must be rejected by handle path verification
        if os.name == "nt":
            with TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                root = base / "st"
                self._create_three_agent_station(root)
                docs_dir = root / "docs"
                docs_dir.mkdir(parents=True, exist_ok=True)
                (docs_dir / "spec.md").write_text("# Safe In-Station Spec\n", encoding="utf-8")

                outside_dir = base / "outside"
                outside_dir.mkdir(parents=True, exist_ok=True)
                (outside_dir / "spec.md").write_text("SYNTHETIC_OUTSIDE_SENTINEL", encoding="utf-8")

                real_os_open = os.open
                swapped = {"done": False}

                def _swap_before_open(path, flags, *args, **kwargs):
                    if not swapped["done"] and str(path).endswith("spec.md"):
                        swapped["done"] = True
                        docs_dir.rename(root / "docs_orig")
                        subprocess.run(
                            ["cmd", "/c", "mklink", "/J", str(docs_dir), str(outside_dir)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                        )
                    return real_os_open(path, flags, *args, **kwargs)

                with mock.patch("context_pack.os.open", side_effect=_swap_before_open):
                    with self.assertRaises(ValueError):
                        load_spec_context(root, "docs/spec.md")


if __name__ == "__main__":
    unittest.main()
