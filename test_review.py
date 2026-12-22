from tempfile import TemporaryDirectory
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
from studio import Studio
from station import Station

class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name).resolve()/"王 小明"
        self.app=Studio(self.home)
        self.addCleanup(self.app.close)

    def call(self,action,**kwargs):
        return self.app.run(dict(action=action,version=self.app.version,**kwargs))

    def create(self,name):
        return self.call("create",path=str(self.home/name),profile="minimal")

    def test_move(self):
        station=self.create("客户站点")
        self.app.close()
        self.assertNotIn(str(self.home),self.app.history.read_text(encoding="utf8"))
        self.home=self.home.rename(self.home.parent/"Client 02")
        self.app=Studio(self.home)
        self.addCleanup(self.app.close)
        self.assertEqual(self.call("recent",path=self.app.recent[0])["identity"],station["identity"])

    def test_identity_change(self):
        a=self.create("A")
        self.create("B")
        (self.home/"A").rename(self.home/"original")
        Station.create(a["root"])
        with self.assertRaises(ValueError):
            self.call("recent",path=a["root"])
        self.assertEqual(self.app.s.root,self.home/"B")

    def test_history_failure(self):
        self.create("A")
        with patch("studio.write_json",side_effect=OSError):
            b=self.create("B")
        self.assertTrue(b["warning"])
        self.assertEqual(self.app.s.root,self.home/"B")

    def test_legacy(self):
        root=Station.create(self.home/"A")
        self.app.history.write_text(json.dumps([str(root)]))
        self.app=Studio(self.home)
        self.addCleanup(self.app.close)
        with self.assertRaises(ValueError):
            self.call("recent",path=str(root))
        self.call("open",path=str(root))
        self.assertTrue(self.app.ids[str(root)])

    def test_readonly_commands(self):
        self.create("A")
        i=self.call("submit",title="test",project="demo",actor="A")["selected"]
        self.call("authorize",id=i)
        self.call("dispatch",id=i)
        self.app.close()
        root=self.home/"A"
        for op in ("status","backup","export"):
            subprocess.check_output([sys.executable,"-B","-E","-S","-X","utf8",
                Path(__file__).with_name("station.py"),op,root])
            db=sqlite3.connect(root/"data/tasks.sqlite")
            try:
                self.assertEqual(json.loads(db.execute("select body from relay_tasks").fetchone()[0])["state"],"running")
            finally:
                db.close()
        self.assertEqual(self.call("open",path=str(root))["tasks"][0]["state"],"paused")

    def test_review_no_dispatch(self):
        self.create("A")
        i=self.call("submit",title="test",project="demo",actor="A")["selected"]
        self.call("authorize",id=i)
        self.call("dispatch",id=i)
        self.call("deliver",id=i,progress=100,done="ok")
        self.call("remove",name="A")
        self.call("recover",id=i,target="B",reason="offline")
        with self.assertRaises(ValueError):
            self.call("authorize",id=i)
        self.assertEqual(self.call("review",id=i)["tasks"][0]["state"],"awaiting_user")
        self.assertEqual(self.call("merge",id=i)["tasks"][0]["done"],"ok")

