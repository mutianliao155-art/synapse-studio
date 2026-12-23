"""Tests for v1.0.1: contract-to-code alignment, pip/wheel share asset fallback, and CLI error/brief contracts."""
import http.client
import json
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from station import Station
from studio import Handler, Server, Studio

ROOT = Path(__file__).resolve().parent


class TestV101ContractAlignmentAndWheelLayout(unittest.TestCase):
    def test_p1_contracts_match_real_storage_schema_and_live_sse_route(self):
        contracts = (ROOT / "CONTRACTS.md").read_text(encoding="utf-8")
        self.assertIn("config/station.json", contracts)
        self.assertIn("`relay_tasks` and `station`", contracts)
        self.assertIn("GET /api/events", contracts)
        self.assertIn("?session=<token>", contracts)

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "st"
            Station.create(root)
            cfg_path = root / "config" / "station.json"
            self.assertTrue(cfg_path.is_file())
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(sorted(cfg.keys()), ["agents", "id", "retired", "version"])
            self.assertEqual(cfg["version"], 1)

            with closing(sqlite3.connect(root / "data" / "tasks.sqlite")) as db:
                tables = [
                    r[0]
                    for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                    ).fetchall()
                ]
            self.assertEqual(tables, ["relay_tasks", "station"])

            # Verify live HTTP/SSE route matches CONTRACTS.md (GET /api/events?session=<token>)
            home = Path(tmp).resolve() / "home"
            srv = Server(("127.0.0.1", 0), Handler)
            srv.app = Studio(home)
            srv.token = secrets.token_urlsafe(16)
            srv.address = f"127.0.0.1:{srv.server_port}"
            srv.timeout = 0.1
            th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=3)
                conn.request("GET", "/events", headers={"Host": srv.address})
                self.assertEqual(conn.getresponse().status, 404)
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=3)
                conn.request("GET", "/api/events?session=wrong", headers={"Host": srv.address})
                self.assertEqual(conn.getresponse().status, 403)
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=3)
                conn.request("GET", f"/api/events?session={srv.token}", headers={"Host": srv.address})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
                first_line = resp.readline().decode("utf-8")
                self.assertIn("event: connected", first_line)
                conn.close()
            finally:
                srv.app.quit = True
                srv.shutdown()
                srv.server_close()
                srv.app.close()
                th.join(timeout=3)

    def test_p1_wheel_share_fallback_resolves_profiles_and_static_assets(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            fake_site = base / "site"
            fake_site.mkdir()
            fake_prefix = base / "prefix"
            share_dir = fake_prefix / "share" / "synapse-studio"
            (share_dir / "profiles").mkdir(parents=True)

            # Copy only .py modules into fake_site (no profiles/ or index.html next to modules)
            for mod in (
                "adapters.py", "audit.py", "cli.py", "context_pack.py", "demo.py", "discovery.py",
                "evidence.py", "mcp_server.py", "registry.py", "relay.py",
                "roundtable.py", "scheduler.py", "station.py", "stream_ledger.py", "studio.py", "workflows.py", "worktree.py",
            ):
                shutil.copyfile(ROOT / mod, fake_site / mod)

            for asset in ("index.html", "logo.svg", "studio.css", "studio.js", "discover.js"):
                shutil.copyfile(ROOT / asset, share_dir / asset)
            for prof in ("minimal.example.json", "personal.example.json", "office.example.json"):
                shutil.copyfile(ROOT / "profiles" / prof, share_dir / "profiles" / prof)

            # Run a clean subprocess with sys.prefix pointed at fake_prefix and sys.path at fake_site
            probe = "\n".join([
                "import json, sys, tempfile",
                "from pathlib import Path",
                f"sys.prefix = {str(fake_prefix)!r}",
                f"sys.path.insert(0, {str(fake_site)!r})",
                "import station, studio, demo",
                "assert station.PROFILES.is_dir(), station.PROFILES",
                "assert (studio.HERE / 'index.html').is_file(), studio.HERE",
                "res = demo.run_demo()",
                "assert res['ok']",
                "with tempfile.TemporaryDirectory() as h:",
                "    app = studio.Studio(Path(h))",
                "    st = app.run({'action': 'demo', 'version': app.version})",
                "    app.close()",
                "    assert st.get('demo') is True and bool(st.get('root')) and len(st.get('agents', [])) >= 2, list(st.keys())",
                "print(json.dumps({'ok': True, 'profiles': str(station.PROFILES)}))",
            ])
            proc = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", "-c", probe],
                cwd=str(base),
                capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
            )
            out = json.loads(proc.stdout.strip())
            self.assertTrue(out["ok"])
            self.assertEqual(Path(out["profiles"]).resolve(), (share_dir / "profiles").resolve())

    def test_p2_cli_error_codes_and_brief_fallback_contract(self):
        # Runtime error -> exit code 1 + JSON {"error": ...} on stderr
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nonexistent_station"
            p_rt = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(ROOT / "cli.py"), "--station", str(missing), "list"],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_rt.returncode, 1)
            err_obj = json.loads(p_rt.stderr.strip())
            self.assertIn("error", err_obj)

            # Argparse syntax error -> exit code 2 on stderr
            p_arg = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(ROOT / "cli.py"), "not-a-valid-cmd"],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_arg.returncode, 2)
            self.assertTrue(p_arg.stderr.strip())

            # mcp-config --brief falls back to valid JSON as documented in CONTRACTS.md
            st_dir = Path(tmp) / "st"
            Station.create(st_dir)
            p_cfg = subprocess.run(
                [
                    sys.executable, "-B", "-E", "-S", "-X", "utf8",
                    str(ROOT / "cli.py"), "--station", str(st_dir), "--brief", "mcp-config",
                ],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            parsed = json.loads(p_cfg.stdout)
            self.assertIn("mcpServers", parsed)


if __name__ == "__main__":
    unittest.main()
