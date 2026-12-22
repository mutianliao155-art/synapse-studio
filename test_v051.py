"""Regression tests for v0.5.1 fixes from the v0.5.0 independent audit:
- P1-1: studio.js connectEvents() handles `connected` event version catch-up on reconnect.
- P1-2: install_mcp_config() rejects parent directory junction/symlink redirection.
- P2-1: Non-ASCII invalid SSE token returns HTTP 403 cleanly (never drops connection).
- P2-2: SSE HTTP handler sets close_connection=True so thread exits immediately on close.
- P2-3: Existing whitespace-only invalid JSON file is refused by install_mcp_config().
"""
import http.client
import os
import secrets
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import quote

from mcp_server import install_mcp_config
from station import Station
from studio import Handler, Server, Studio

ROOT = Path(__file__).resolve().parent


class TestV051AuditFixes(unittest.TestCase):
    def test_p1_1_studio_js_handles_connected_event_catchup(self):
        js = (ROOT / "studio.js").read_text(encoding="utf-8")
        self.assertIn("es.addEventListener('connected',onEv)", js)
        self.assertIn("es.addEventListener('state_changed',onEv)", js)

    def test_p1_2_parent_junction_or_symlink_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            station_dir = root / "st"
            Station.create(station_dir)
            real_dir = root / "real_target"
            real_dir.mkdir()
            link_dir = root / "linked_parent"
            if os.name == "nt":
                proc = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
            else:
                os.symlink(real_dir, link_dir)

            cfg_via_link = link_dir / "mcp.json"
            with self.assertRaises(ValueError):
                install_mcp_config(station_dir, config_path=cfg_via_link, apply=True)
            self.assertFalse((real_dir / "mcp.json").exists())

    def test_p2_1_and_p2_2_non_ascii_token_403_and_fast_sse_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = Server(("127.0.0.1", 0), Handler)
            srv.app = Studio(Path(tmp) / "home")
            srv.token = secrets.token_urlsafe(16)
            srv.address = f"127.0.0.1:{srv.server_port}"
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t.start()
            try:
                # P2-1: Non-ASCII wrong token returns 403 cleanly
                conn_bad = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=3)
                conn_bad.request("GET", f"/api/events?session={quote('错误令牌')}")
                resp_bad = conn_bad.getresponse()
                self.assertEqual(resp_bad.status, 403)
                resp_bad.read()
                conn_bad.close()

                # P2-2: SSE connection exits immediately on close() without ~2s keep-alive stall
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
                conn.request("GET", f"/api/events?session={srv.token}")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                # Read connected event
                while True:
                    line = resp.fp.readline()
                    if not line or line == b"\n":
                        break
                t0 = time.monotonic()
                srv.app.close()
                rest = resp.read()
                elapsed = time.monotonic() - t0
                self.assertEqual(rest, b"")
                self.assertLess(elapsed, 1.0, f"SSE close took {elapsed:.2f}s")
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(2)

    def test_p2_3_whitespace_only_existing_config_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            station_dir = Path(tmp) / "st"
            Station.create(station_dir)
            blank = Path(tmp) / "blank.json"
            blank.write_text("   \n\t  ", encoding="utf-8")
            with self.assertRaises(ValueError):
                install_mcp_config(station_dir, config_path=blank, apply=True)
            self.assertEqual(blank.read_text(encoding="utf-8"), "   \n\t  ")


if __name__ == "__main__":
    unittest.main()
