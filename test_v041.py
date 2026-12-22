"""Regression tests for v0.4.1 fixes from the v0.4.0 independent audit:
- P1-1: Concurrent MCP append_discussion & submit_receipt succeed while Station/Studio holds lock.sqlite.
- P1-2: Stdio MCP server survives lone Unicode surrogates and deeply nested JSON (~40KB) and still answers ping.
- P1-3: Strict schema validation rejects progress=null, artifacts=null, bool-as-int without mutating the ledger.
- P2-1: studio.js dagSvgOf() guards Array.isArray(n.deps) and typeof d === 'string'.
- P2-2: Oversized Stdio requests are rejected via streaming readline + bounded discard without full-line buffering.
"""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mcp_server import MAX_LINE_BYTES, handle_request, serve_stdio
from registry import Agent
from station import Station

ROOT = Path(__file__).resolve().parent


def _mk_station(root: Path):
    Station.create(root)
    key = object()
    st = Station(root, key)
    st.registry.add(Agent("Alpha", "mock", ["lead"], ["plan", "code"]))
    return st, key


class TestV041AuditFixes(unittest.TestCase):
    def test_p1_1_mcp_writes_succeed_while_station_is_online(self):
        """While a primary Station session is actively open (holding lock.sqlite),
        MCP append_discussion and submit_receipt must succeed without 'database is locked'
        and must not reset unrelated running tasks."""
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, key = _mk_station(station_dir)
            try:
                task = st.relay.submit("Alpha", "demo", "Online MCP Task")
                tid = task["id"]
                st.relay.change(tid, "Alpha", "authorize", user_key=key)
                st.dispatcher.prepare_dispatch(tid, "Alpha", user_key=key)
                did = st.relay.resume(resume_id=tid)["active_dispatch"]

                # Online append_discussion
                r_disc = handle_request(station_dir, {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "append_discussion", "arguments": {
                        "task_id": tid, "actor": "Alpha", "round": 1,
                        "stance": "propose", "content": "online discussion ok",
                    }},
                })
                self.assertFalse(r_disc["result"]["isError"], r_disc)

                # Online submit_receipt
                r_rec = handle_request(station_dir, {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "submit_receipt", "arguments": {
                        "task_id": tid, "actor": "Alpha", "dispatch_id": did,
                        "outcome": "deliver", "progress": 100, "done": "online receipt ok",
                    }},
                })
                self.assertFalse(r_rec["result"]["isError"], r_rec)
                payload = json.loads(r_rec["result"]["content"][0]["text"])
                self.assertEqual(payload["state"], "awaiting_user")

                # Verify primary Station sees the updated state immediately
                self.assertEqual(st.relay.resume(resume_id=tid)["state"], "awaiting_user")
            finally:
                st.close()

    def test_p1_2_stdio_survives_lone_surrogates_and_deep_nested_json(self):
        """Lone Unicode surrogates and ~40KB deeply nested JSON must return errors cleanly
        and NEVER kill the Stdio server before subsequent ping."""
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, _ = _mk_station(station_dir)
            st.close()

            deep = "[" * 20000 + "0" + "]" * 20000
            surrogate_line = '{"jsonrpc":"2.0","id":10,"method":"\\ud800bad"}'
            ping_line = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"})
            payload = "\n".join([surrogate_line, deep, ping_line]) + "\n"

            proc = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(ROOT / "cli.py"), "--station", str(station_dir), "mcp-server"],
                input=payload,
                text=True,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            resps = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(len(resps), 3)
            self.assertIn("error", resps[0])
            self.assertIn("error", resps[1])
            self.assertEqual(resps[2], {"jsonrpc": "2.0", "id": 99, "result": {}})

    def test_p1_3_strict_schema_rejects_null_and_bad_types_without_mutation(self):
        """progress=null, artifacts=null, progress=True, progress=101 must fail before touching ledger."""
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, key = _mk_station(station_dir)
            try:
                task = st.relay.submit("Alpha", "demo", "Schema Guard Task")
                tid = task["id"]
                st.relay.change(tid, "Alpha", "authorize", user_key=key)
                st.dispatcher.prepare_dispatch(tid, "Alpha", user_key=key)
                did = st.relay.resume(resume_id=tid)["active_dispatch"]

                bad_cases = [
                    {"progress": None},
                    {"progress": True},
                    {"progress": 101},
                    {"artifacts": None},
                    {"artifacts": [123]},
                    {"test_receipt": None},
                    {"outcome": "auto_merge"},
                ]
                for idx, patch in enumerate(bad_cases, start=1):
                    args = {
                        "task_id": tid, "actor": "Alpha", "dispatch_id": did,
                        "outcome": "deliver", "progress": 100, "done": "bad",
                    }
                    args.update(patch)
                    resp = handle_request(station_dir, {
                        "jsonrpc": "2.0", "id": idx, "method": "tools/call",
                        "params": {"name": "submit_receipt", "arguments": args},
                    })
                    self.assertTrue(resp["result"]["isError"], f"case {patch} must fail")
                    self.assertEqual(st.relay.resume(resume_id=tid)["state"], "running", f"case {patch} mutated state!")
            finally:
                st.close()

    def test_p2_1_studio_js_guards_malformed_deps_type(self):
        js = (ROOT / "studio.js").read_text(encoding="utf-8")
        self.assertIn("Array.isArray(n.deps)", js)
        self.assertIn("typeof d!=='string'", js)

    def test_p2_2_oversized_request_stream_discarded_and_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            st, _ = _mk_station(station_dir)
            st.close()

            huge = ("x" * (MAX_LINE_BYTES + 2048)) + "\n"
            ping = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}) + "\n"
            inp = io.StringIO(huge + ping)
            out = io.StringIO()
            rc = serve_stdio(station_dir, stdin=inp, stdout=out)
            self.assertEqual(rc, 0)
            resps = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(resps), 2)
            self.assertEqual(resps[0]["error"]["code"], -32600)
            self.assertEqual(resps[1], {"jsonrpc": "2.0", "id": 7, "result": {}})


if __name__ == "__main__":
    unittest.main()
