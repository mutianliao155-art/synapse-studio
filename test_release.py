import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from install import FILES, install

ROOT = Path(__file__).resolve().parent
FORBIDDEN_PERSONAL = (
    "x" + "os", "desk" + "top-", "dafei" + "yu", "tar" + "kov", "co" + "r3", "zr" + "ok",
    "31" + "80", "01-" + "\u534f\u540c\u7cfb\u7edf", "\u5f00\u6e90" + "\u51c6\u5907",
    "d:" + "\\ai", "d:" + "\\gemini", "c:" + "\\users\\",
)


class ReleaseAuditTests(unittest.TestCase):
    def test_no_personal_data_or_private_files(self):
        for p in sorted(ROOT.rglob("*")):
            if ".git" in p.parts or "__pycache__" in p.parts or not p.is_file():
                continue
            self.assertFalse(p.name.endswith(".private.json"), f"private file in repo: {p}")
            self.assertFalse(p.suffix in (".sqlite", ".db"), f"database file in repo: {p}")
            low = p.read_text(encoding="utf-8", errors="replace").lower()
            hits = [k for k in FORBIDDEN_PERSONAL if k in low]
            self.assertFalse(hits, f"personal/host string {hits} found in {p.name}")

    def test_clean_install_and_cli_smoke(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "中文 目录 App"
            start_cmd = install(target)
            self.assertTrue(start_cmd.is_file())
            for name in FILES:
                self.assertTrue((target / name).is_file(), f"missing installed file: {name}")
            # Installed discovery.py and cli.py run cleanly in isolation
            disc = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(target / "discovery.py")],
                capture_output=True, text=True, encoding="utf8", check=True,
            )
            self.assertIn('"runtime"', disc.stdout)
            cli_help = subprocess.run(
                [sys.executable, "-B", "-E", "-S", "-X", "utf8", str(target / "cli.py"), "--help"],
                capture_output=True, text=True, encoding="utf8", check=True,
            )
            self.assertIn("resume", cli_help.stdout)
