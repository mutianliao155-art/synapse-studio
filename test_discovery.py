import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import discovery
from studio import Studio


def tools(env):
    return {item["name"]: item for item in discovery.discover(env)["tools"]}


class Validation(unittest.TestCase):
    def test_invalid_syntax(self):
        for raw in ["", ".", "bin", "Z:bin", r"..\x", r"\\server\share", r"\\?\C:\foo",
                    r"C:\foo\..\dir", r"C:\a:b", r"C:\x\NUL"]:
            self.assertFalse(discovery.safe_absolute(raw),raw)

    def test_empty(self):
        with patch("os.lstat",side_effect=AssertionError):
            self.assertFalse(any("file" in t for t in tools({}).values()))

    def test_cli(self):
        report = subprocess.check_output([sys.executable,"-B","-E","-S","-X","utf8",
                                          Path(discovery.__file__)])
        self.assertEqual(json.loads(report),discovery.discover())


@unittest.skipUnless(os.name=="nt","Windows discovery")
class Windows(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name)
        self.bin=self.base/"王 小明"
        self.bin.mkdir()
        self.env={"PATH":str(self.bin)}

    def test_metadata_only(self):
        marker=self.base/"executed"
        (self.bin/"codex.cmd").write_text(f'echo BAD > "{marker}"')
        (self.bin/"ollama.exe").touch()
        (self.bin/"gemini.bat").touch()
        class Guard(dict):
            def get(self,key,default=None):
                if key not in ("PATH","SYNAPSE_AGENT_DIRS",*discovery.COMMON):
                    raise AssertionError(key)
                return super().get(key,default)
        with patch("subprocess.Popen",side_effect=AssertionError), patch("socket.socket",side_effect=AssertionError), \
             patch("os.system",side_effect=AssertionError),patch("builtins.open",side_effect=AssertionError), \
             patch("io.open",side_effect=AssertionError):
            hits=tools(Guard(self.env))
        for n in ("Codex","Ollama","Gemini CLI"):
            self.assertEqual(hits[n]["status"],"found")
        self.assertFalse(marker.exists())
        self.assertNotIn(str(self.bin),str(hits))
        self.assertEqual(hits["DSH"]["status"],"missing")

    def test_common(self):
        path=self.bin/"Programs"/"Antigravity"
        path.mkdir(parents=True)
        (path/"Antigravity.exe").touch()
        self.assertEqual(tools({"LOCALAPPDATA":str(self.bin)})["反重力"]["source"],"common")

    def test_extra(self):
        (self.bin/"DeepSeek Harness.exe").touch()
        (self.bin/"agy.exe").touch()
        env=dict(self.env,SYNAPSE_AGENT_DIRS=str(self.bin)+";"+str(self.bin))
        hits=tools(env)
        self.assertEqual(hits["DSH"]["source"],"SYNAPSE_AGENT_DIRS")
        self.assertEqual(hits["反重力"]["file"],"agy.exe")

    def test_skips(self):
        with patch("discovery.probe",side_effect=AssertionError),patch("discovery.local_drive",return_value=False):
            report=discovery.discover({"PATH":r";.;bin;\\remote\share;Z:\mapped"})
            self.assertTrue(all(t["status"]=="unknown" for t in report["tools"]))
            self.assertEqual(report["skipped"],4)

    def test_cwd(self):
        (self.bin/"codex.cmd").touch()
        with patch("discovery.Path.cwd",return_value=self.bin):
            self.assertEqual(tools(self.env)["Codex"]["status"],"unknown")

    def test_denied_and_redirect(self):
        real=os.lstat
        def fake(path):
            if path==self.bin/"codex.cmd":
                raise PermissionError
            if path==self.bin/"ollama.exe":
                from types import SimpleNamespace
                return SimpleNamespace(st_mode=0,st_file_attributes=0x400)
            return real(path)
        with patch("os.lstat",side_effect=fake):
            result=tools(self.env)
        self.assertEqual(result["Codex"]["status"],"unknown")
        self.assertEqual(result["Ollama"]["status"],"unknown")
        self.assertEqual(result["Cursor"]["status"],"missing")

    def test_directory_redirect(self):
        real=discovery.probe
        def fake(path):
            if path==self.base:
                return "blocked"
            assert self.base not in path.parents
            return real(path)
        with patch("discovery.probe",side_effect=fake):
            self.assertEqual(tools(self.env)["Codex"]["status"],"unknown")

    def test_local_junction_allowed(self):
        real_dir=self.base/"nvm_node"
        real_dir.mkdir()
        (real_dir/"node.exe").touch()
        (real_dir/"codex.cmd").write_text("echo BAD")
        link_dir=self.base/"nodejs_junction"
        subprocess.check_call(["cmd","/c","mklink","/J",str(link_dir),str(real_dir)],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        report=discovery.discover({"PATH":str(link_dir)})
        hits={item["name"]: item for item in report["tools"]}
        self.assertEqual(report["skipped"],0)
        self.assertEqual(hits["Node.js"]["status"],"found")
        self.assertEqual(hits["Codex"]["status"],"found")
        self.assertEqual(hits["Cursor"]["status"],"missing")

    def test_reparse_to_unc_or_mapped_blocked(self):
        real_lstat=os.lstat
        (self.bin/"codex.cmd").touch()
        (self.bin/"ollama.exe").touch()
        def fake_lstat(path):
            if path in (self.bin/"codex.cmd", self.bin/"ollama.exe"):
                from types import SimpleNamespace
                return SimpleNamespace(st_mode=0,st_file_attributes=0x400)
            return real_lstat(path)
        def fake_realpath(path,strict=False):
            if Path(path)==self.bin/"codex.cmd":
                return r"\\evil\share\codex.cmd"
            if Path(path)==self.bin/"ollama.exe":
                return r"Z:\mapped\ollama.exe"
            return os.path.abspath(path)
        real_local=discovery.local_drive
        def fake_local(drive):
            return False if drive.upper()=="Z:" else real_local(drive)
        with patch("os.lstat",side_effect=fake_lstat), \
             patch("os.path.realpath",side_effect=fake_realpath), \
             patch("discovery.local_drive",side_effect=fake_local):
            hits=tools(self.env)
        self.assertEqual(hits["Codex"]["status"],"unknown")
        self.assertEqual(hits["Ollama"]["status"],"unknown")
        self.assertEqual(hits["Cursor"]["status"],"missing")

    def test_isolation(self):
        app=Studio(self.base/"studio")
        self.addCleanup(app.close)
        for name in ("个人","办公"):
            app.run(dict(action="create",version=app.version,path=str(self.base/name),profile="minimal"))
            def snapshot():
                return {p:p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
            before=snapshot()
            original=app.state()
            for _ in range(2):
                result=app.run(dict(action="scan",version=app.version,path="ignored"))
                self.assertEqual(result,{"report":discovery.discover()})
            self.assertEqual(app.state(),original)
            self.assertEqual(snapshot(),before)

