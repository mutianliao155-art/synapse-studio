"""Regression tests for v0.4.2 residual edge-case fixes from the v0.4.1 audit:
- P1-2 residual: lone Unicode surrogate in request id/params must return JSON-RPC -32600
  error (never silently rewrite id to "" and return success) while keeping stdio alive.
- P2-1 residual: studio.js planOf() must guard Array.isArray(st.depends_on) so string
  depends_on="X" does not throw TypeError on .join() and break the task detail modal.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mcp_server import handle_request
from station import Station

ROOT = Path(__file__).resolve().parent


class TestV042ResidualFixes(unittest.TestCase):
    def test_lone_surrogate_id_and_params_rejected_with_error(self):
        """Direct handle_request() and real Stdio subprocess both return -32600 for lone
        surrogates in id or params, and subsequent ping succeeds."""
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            Station.create(station_dir)

            # Direct call checks
            resp_id = handle_request(station_dir, {"jsonrpc": "2.0", "id": "\ud800", "method": "ping"})
            self.assertIn("error", resp_id)
            self.assertNotIn("result", resp_id)
            self.assertEqual(resp_id["error"]["code"], -32600)
            self.assertIsNone(resp_id["id"])

            resp_param = handle_request(
                station_dir,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "list_tasks", "arguments": {"project": "bad\udfff"}},
                },
            )
            self.assertIn("error", resp_param)
            self.assertEqual(resp_param["error"]["code"], -32600)
            self.assertIsNone(resp_param["id"])

            # Real Stdio subprocess check with exact v0.4.1 probe
            lines = [
                '{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}',
                '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_tasks","arguments":{"project":"\\udc00"}}}',
                '{"jsonrpc":"2.0","id":3,"method":"ping"}',
            ]
            proc = subprocess.run(
                [sys.executable, str(ROOT / "cli.py"), "--station", str(station_dir), "mcp-server"],
                input=("\n".join(lines) + "\n").encode("utf-8"),
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            out_lines = [l for l in proc.stdout.decode("utf-8").splitlines() if l.strip()]
            self.assertEqual(len(out_lines), 3, out_lines)
            r0, r1, r2 = [json.loads(l) for l in out_lines]
            self.assertIn("error", r0)
            self.assertNotIn("result", r0)
            self.assertEqual(r0["error"]["code"], -32600)
            self.assertIsNone(r0["id"])
            self.assertIn("error", r1)
            self.assertEqual(r1["error"]["code"], -32600)
            self.assertIsNone(r1["id"])
            self.assertEqual(r2.get("id"), 3)
            self.assertEqual(r2.get("result"), {})

    def test_studio_js_planof_guards_non_array_depends_on(self):
        """planOf() must check Array.isArray(st.depends_on) before calling .join()."""
        js = (ROOT / "studio.js").read_text(encoding="utf-8")
        self.assertIn("Array.isArray(plan.subtasks)", js)
        self.assertIn("Array.isArray(st.depends_on)&&st.depends_on.length", js)
        self.assertNotIn("st.depends_on?.length?", js)


if __name__ == "__main__":
    unittest.main()
