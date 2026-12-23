"""Tests for v0.5.0: zero-dependency SSE EventBus, MCP resources/prompts, and safe mcp-install."""
import http.client
import json
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from cli import run_cli
from mcp_server import handle_request, install_mcp_config
from registry import Agent
from station import Station
from studio import EventBus, Handler, Server, Studio

ROOT = Path(__file__).resolve().parent


def _mk_station(root: Path):
    Station.create(root)
    key = object()
    st = Station(root, key)
    st.registry.add(Agent("Alpha", "mock", ["lead"], ["plan", "code"]))
    st.registry.add(Agent("Beta", "mock", ["dev"], ["code"]))
    return st, key


class TestV050EventBusAndSse(unittest.TestCase):
    def test_event_bus_bounds_and_clean_close(self):
        bus = EventBus()
        subs = [bus.subscribe() for _ in range(EventBus.MAX_SUBSCRIBERS)]
        self.assertTrue(all(q is not None for q in subs))
        # Exceeding cap returns None
        self.assertIsNone(bus.subscribe())
        # Publishing more than QUEUE_MAXSIZE drops oldest without blocking
        for i in range(EventBus.QUEUE_MAXSIZE + 5):
            bus.publish({"type": "state_changed", "version": i})
        bus.close()
        # Closed bus rejects new subscribers and delivers None sentinel
        self.assertIsNone(bus.subscribe())
        for q in subs:
            drained = []
            while not q.empty():
                drained.append(q.get_nowait())
            self.assertIn(None, drained)

    def test_sse_auth_broadcast_and_server_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            srv = Server(("127.0.0.1", 0), Handler)
            srv.app = Studio(home)
            srv.token = secrets.token_urlsafe(16)
            srv.address = f"127.0.0.1:{srv.server_port}"
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            t.start()
            try:
                # 1. Unauthenticated SSE -> 403
                conn_bad = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=3)
                conn_bad.request("GET", "/api/events")
                self.assertEqual(conn_bad.getresponse().status, 403)
                conn_bad.close()

                # 2. Authenticated SSE receives connected + state_changed on mutation
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
                conn.request("GET", f"/api/events?session={srv.token}")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))

                def read_event():
                    ev_name, data_line = "", ""
                    while True:
                        line = resp.fp.readline().decode("utf-8")
                        if not line or line == "\n":
                            if ev_name or data_line:
                                return ev_name, json.loads(data_line) if data_line else {}
                            continue
                        if line.startswith("event:"):
                            ev_name = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            data_line = line.split(":", 1)[1].strip()

                ev0, d0 = read_event()
                self.assertEqual(ev0, "connected")
                self.assertEqual(d0["version"], 0)

                # Trigger state mutation via demo switch
                srv.app.run({"action": "demo", "version": 0})
                ev1, d1 = read_event()
                self.assertEqual(ev1, "state_changed")
                self.assertEqual(d1["reason"], "demo")
                self.assertGreaterEqual(d1["version"], 1)
                self.assertGreaterEqual(d1["attention"], 1)

                # Closing app wakes SSE cleanly without hanging
                srv.app.close()
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(2)


class TestV050McpResourcesPromptsAndInstall(unittest.TestCase):
    def test_mcp_resources_and_prompts_stdio_and_negative_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, key = _mk_station(station_dir)
            try:
                t1 = st.relay.submit("Alpha", "demo", "Wait Approval")
                st.relay.change(t1["id"], "Alpha", "authorize", user_key=key)
                st.relay.change(t1["id"], "Alpha", "start")
                st.relay.change(t1["id"], "Alpha", "deliver", progress=100, done="ready")
                tid = t1["id"]
            finally:
                st.close()

            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "resources/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/templates/list"},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "synapse://station/summary"}},
                {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "synapse://tasks/pending_approval"}},
                {"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": f"synapse://task/{tid}/brief"}},
                {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "file:///etc/passwd"}},
                {"jsonrpc": "2.0", "id": 8, "method": "prompts/list"},
                {"jsonrpc": "2.0", "id": 9, "method": "prompts/get", "params": {"name": "handoff_brief", "arguments": {"task_id": tid}}},
                {"jsonrpc": "2.0", "id": 10, "method": "prompts/get", "params": {"name": "readonly_review", "arguments": {"task_id": tid}}},
                {"jsonrpc": "2.0", "id": 11, "method": "prompts/get", "params": {"name": "unknown_prompt", "arguments": {"task_id": tid}}},
            ]
            proc = subprocess.run(
                [sys.executable, str(ROOT / "cli.py"), "--station", str(station_dir), "mcp-server"],
                input=("\n".join(json.dumps(r) for r in reqs) + "\n").encode("utf-8"),
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            by_id = {json.loads(line)["id"]: json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()}

            caps = by_id[1]["result"]["capabilities"]
            self.assertIn("resources", caps)
            self.assertIn("prompts", caps)
            self.assertGreaterEqual(len(by_id[2]["result"]["resources"]), 3)
            self.assertGreaterEqual(len(by_id[3]["result"]["resourceTemplates"]), 1)

            summary = json.loads(by_id[4]["result"]["contents"][0]["text"])
            self.assertEqual(summary["pending_approval_count"], 1)
            pending = json.loads(by_id[5]["result"]["contents"][0]["text"])
            self.assertEqual(pending["count"], 1)
            self.assertEqual(pending["tasks"][0]["id"], tid)
            brief = json.loads(by_id[6]["result"]["contents"][0]["text"])
            self.assertEqual(brief["task"]["id"], tid)

            # Unsupported URI rejected with -32602
            self.assertEqual(by_id[7]["error"]["code"], -32602)

            self.assertEqual({p["name"] for p in by_id[8]["result"]["prompts"]}, {"handoff_brief", "readonly_review"})
            self.assertIn(tid, by_id[9]["result"]["messages"][0]["content"]["text"])
            self.assertIn("read-only", by_id[10]["result"]["messages"][0]["content"]["text"].lower())
            self.assertEqual(by_id[11]["error"]["code"], -32602)

            # Lone surrogate in prompts/get still rejected with -32600
            bad = handle_request(
                station_dir,
                {"jsonrpc": "2.0", "id": 99, "method": "prompts/get", "params": {"name": "handoff_brief", "arguments": {"task_id": "\ud800"}}},
            )
            self.assertEqual(bad["error"]["code"], -32600)

    def test_mcp_install_dry_run_apply_backup_and_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            Station.create(station_dir)
            cfg_file = Path(tmp) / "client_mcp.json"
            cfg_file.write_text(
                json.dumps({"mcpServers": {"other-tool": {"command": "node", "args": ["srv.js"]}}, "theme": "dark"}),
                encoding="utf-8",
            )

            # Dry-run must NOT modify file
            dry = run_cli(["--station", str(station_dir), "mcp-install", "--config-path", str(cfg_file)])
            self.assertFalse(dry["applied"])
            self.assertIsNone(dry["backup_path"])
            self.assertEqual(dry["preserved_servers"], ["other-tool"])
            self.assertNotIn("synapse-studio", json.loads(cfg_file.read_text(encoding="utf-8"))["mcpServers"])

            # Apply creates backup, preserves existing servers & top-level keys
            applied = run_cli(["--station", str(station_dir), "mcp-install", "--config-path", str(cfg_file), "--apply"])
            self.assertTrue(applied["applied"])
            self.assertTrue(Path(applied["backup_path"]).is_file())
            written = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(written["theme"], "dark")
            self.assertIn("other-tool", written["mcpServers"])
            self.assertIn("synapse-studio", written["mcpServers"])

            # Second apply within the same second produces a distinct backup file
            applied2 = run_cli(["--station", str(station_dir), "mcp-install", "--config-path", str(cfg_file), "--apply"])
            self.assertNotEqual(applied["backup_path"], applied2["backup_path"])
            self.assertTrue(Path(applied2["backup_path"]).is_file())

            # Corrupted JSON refused without overwriting
            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(ValueError):
                install_mcp_config(station_dir, config_path=corrupt, apply=True)
            self.assertEqual(corrupt.read_text(encoding="utf-8"), "{broken json")

            # Path traversal refused
            with self.assertRaises(ValueError):
                install_mcp_config(station_dir, config_path=str(Path(tmp) / ".." / "escape.json"), apply=False)


if __name__ == "__main__":
    unittest.main()
