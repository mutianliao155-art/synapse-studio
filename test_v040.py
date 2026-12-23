"""Tests for v0.4.0: zero-dependency Stdio MCP Server and lightweight SVG DAG topology."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from install import FILES, install
from mcp_server import FORBIDDEN_TOOLS, TOOL_DEFS, TOOL_MAP, build_mcp_config, handle_request
from registry import Agent
from station import Station

ROOT = Path(__file__).resolve().parent


def _mk_station(root: Path):
    Station.create(root)
    key = object()
    st = Station(root, key)
    st.registry.add(Agent("Alpha", "mock", ["lead"], ["plan", "code"]))
    st.registry.add(Agent("Beta", "mock", ["dev"], ["code"]))
    return st, key


class TestV040McpServerProtocolAndSecurity(unittest.TestCase):
    def test_stdio_subprocess_full_lifecycle_and_error_resilience(self):
        """Real Stdio subprocess running `cli.py mcp-server` completes initialize -> tools/list ->
        tools/call, survives malformed JSON / unknown method / invalid params without crashing."""
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, key = _mk_station(station_dir)
            try:
                parent = st.relay.submit("Alpha", "demo", "MCP Parent")
                st.relay.set_plan(
                    parent["id"],
                    {
                        "summary": "mcp plan",
                        "max_concurrent": 2,
                        "subtasks": [
                            {"key": "a", "title": "First", "assignee": "Alpha", "depends_on": []},
                            {"key": "b", "title": "Second", "assignee": "Beta", "depends_on": ["a"]},
                        ],
                    },
                )
                parent_id = parent["id"]
            finally:
                st.close()

            requests = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_tasks", "arguments": {}}}),
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_subtasks", "arguments": {"parent_id": parent_id}}}),
                "{malformed json",
                json.dumps({"jsonrpc": "2.0", "id": 6, "method": "nonexistent/method"}),
                json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "approve_plan", "arguments": {"task_id": parent_id}}}),
            ]
            proc = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(ROOT / "cli.py"), "--station", str(station_dir), "mcp-server"],
                input="\n".join(requests) + "\n",
                text=True,
                capture_output=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(len(responses), 8)  # notification emits no response

            by_id = {r["id"]: r for r in responses if r.get("id") is not None}
            self.assertEqual(by_id[1]["result"]["serverInfo"]["version"], "1.1.0")
            self.assertEqual(by_id[2]["result"], {})
            tool_names = [t["name"] for t in by_id[3]["result"]["tools"]]
            self.assertEqual(
                tool_names,
                [
                    "list_tasks", "get_task", "get_discussion", "get_subtasks",
                    "append_discussion", "submit_receipt", "apply_workflow_template",
                ],
            )
            listed = json.loads(by_id[4]["result"]["content"][0]["text"])
            self.assertEqual(listed["count"], 1)
            subs_info = json.loads(by_id[5]["result"]["content"][0]["text"])
            self.assertEqual(subs_info["parent_id"], parent_id)
            self.assertEqual(subs_info["plan_status"], "draft")
            # Malformed JSON -> -32700 parse error
            parse_err = [r for r in responses if r.get("id") is None][0]
            self.assertEqual(parse_err["error"]["code"], -32700)
            # Unknown method -> -32601
            self.assertEqual(by_id[6]["error"]["code"], -32601)
            # Forbidden human-approval tool -> -32601
            self.assertEqual(by_id[7]["error"]["code"], -32601)

    def test_no_human_gate_tools_exposed_or_callable(self):
        names = {t["name"] for t in TOOL_DEFS}
        self.assertTrue(names.isdisjoint(FORBIDDEN_TOOLS))
        self.assertEqual(names, set(TOOL_MAP))
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, _ = _mk_station(station_dir)
            st.close()
            for forbidden in ("approve_plan", "authorize", "merge", "abort", "abort_plan", "pause_plan", "recover", "dispatch", "set_plan"):
                resp = handle_request(station_dir, {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": forbidden, "arguments": {}},
                })
                self.assertIn("error", resp, f"{forbidden} must be rejected")
                self.assertEqual(resp["error"]["code"], -32601)

    def test_append_discussion_sanitizes_and_blocks_locked_plan_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, key = _mk_station(station_dir)
            try:
                task = st.relay.submit("Alpha", "demo", "Discuss MCP")
                task_id = task["id"]
                plan = {
                    "summary": "locked plan",
                    "max_concurrent": 1,
                    "subtasks": [{"key": "s1", "title": "Step 1", "assignee": "Alpha", "depends_on": []}],
                }
                st.relay.set_plan(task_id, plan)
                st.relay.approve_plan(task_id, user_key=key)
            finally:
                st.close()

            # Normal sanitized discussion entry with C1 ANSI & control chars succeeds and strips escapes
            resp = handle_request(station_dir, {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "append_discussion",
                    "arguments": {
                        "task_id": task_id,
                        "actor": "Alpha",
                        "round": 1,
                        "stance": "critique",
                        "content": "\x9b31mcheck\x1b[0m\x00 ok",
                    },
                },
            })
            self.assertFalse(resp["result"]["isError"])
            with Station(station_dir, object(), inspect_only=True) as ro:
                disc = json.loads(ro.reader.execute("SELECT body FROM relay_tasks WHERE id=?", (task_id,)).fetchone()[0])["discussion"]
                self.assertEqual(disc[0]["content"], "check ok")

            # Attempting to replace locked/approved plan via proposed_plan MUST fail
            resp2 = handle_request(station_dir, {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "append_discussion",
                    "arguments": {
                        "task_id": task_id,
                        "actor": "Alpha",
                        "round": 2,
                        "stance": "revise",
                        "content": "replace plan",
                        "proposed_plan": {
                            "summary": "evil",
                            "max_concurrent": 1,
                            "subtasks": [{"key": "x", "title": "Tamper", "assignee": "Alpha", "depends_on": []}],
                        },
                    },
                },
            })
            self.assertTrue(resp2["result"]["isError"])

    def test_submit_receipt_security_negative_controls_and_no_auto_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, key = _mk_station(station_dir)
            try:
                task = st.relay.submit("Alpha", "demo", "Receipt MCP")
                task_id = task["id"]
                st.relay.change(task_id, "Alpha", "authorize", user_key=key)
                st.dispatcher.prepare_dispatch(task_id, "Alpha", user_key=key)
                active_dispatch = st.relay.resume(resume_id=task_id)["active_dispatch"]
            finally:
                st.close()

            # 1. Wrong dispatch_id rejected
            r_stale = handle_request(station_dir, {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "submit_receipt", "arguments": {
                    "task_id": task_id, "actor": "Alpha", "dispatch_id": "deadbeef",
                    "outcome": "deliver", "progress": 100, "done": "nope",
                }},
            })
            self.assertTrue(r_stale["result"]["isError"])

            # 2. Wrong actor rejected
            r_actor = handle_request(station_dir, {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "submit_receipt", "arguments": {
                    "task_id": task_id, "actor": "Beta", "dispatch_id": active_dispatch,
                    "outcome": "deliver", "progress": 100, "done": "nope",
                }},
            })
            self.assertTrue(r_actor["result"]["isError"])

            # 3. Path traversal artifact rejected
            r_trav = handle_request(station_dir, {
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "submit_receipt", "arguments": {
                    "task_id": task_id, "actor": "Alpha", "dispatch_id": active_dispatch,
                    "outcome": "deliver", "progress": 100, "done": "escape",
                    "artifacts": ["../../secret.txt"],
                }},
            })
            self.assertTrue(r_trav["result"]["isError"])

            # 4. Valid receipt moves task to awaiting_user (NEVER merged)
            r_ok = handle_request(station_dir, {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "submit_receipt", "arguments": {
                    "task_id": task_id, "actor": "Alpha", "dispatch_id": active_dispatch,
                    "outcome": "deliver", "progress": 100, "done": "ready for review",
                }},
            })
            self.assertFalse(r_ok["result"]["isError"])
            payload = json.loads(r_ok["result"]["content"][0]["text"])
            self.assertEqual(payload["state"], "awaiting_user")

    def test_mcp_config_and_installer_bundle(self):
        cfg = build_mcp_config(ROOT)
        self.assertIn("mcpServers", cfg)
        entry = cfg["mcpServers"]["synapse-studio"]
        self.assertEqual(entry["args"][-1], "mcp-server")
        self.assertIn("mcp_server.py", FILES)

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "app"
            install(dest)
            self.assertTrue((dest / "mcp_server.py").is_file())

        proc = subprocess.run(
            [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(ROOT / "cli.py"), "mcp-config"],
            text=True, capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertIn("synapse-studio", parsed["mcpServers"])

    def test_studio_js_svg_dag_hooks(self):
        js = (ROOT / "studio.js").read_text(encoding="utf-8")
        css = (ROOT / "studio.css").read_text(encoding="utf-8")
        self.assertIn("function dagSvgOf(", js)
        self.assertIn("dag_focus", js)
        self.assertIn(".dag-svg", css)
        self.assertIn(".dag-edge.is-active", css)


if __name__ == "__main__":
    unittest.main()
