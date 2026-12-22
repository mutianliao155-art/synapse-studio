import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from station import Station, Agent, PROFILES, read


class Storage(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.a = Station.create(self.base / "个人 01")
        self.b = Station.create(self.base / "办公室")
        self.key = object()

    def test_process_restart(self):
        script = """
from station import Station, Agent
import sys
k=object()
with Station(sys.argv[1], k) as s:
    s.registry.add(Agent('C','mock',['review']))
    s.registry.set_state('B','paused')
    r=s.relay
    i=r.submit('A','demo','ticket')['id']
    r.change(i,'A','authorize',user_key=k)
    s.dispatcher.dispatch(i,'A',user_key=k)
    r.change(i,'A','pause',progress=60,done='api',next_step='tests')
    r.change(i,'A','handoff',target='C',reason='shift')
    print(i)
"""
        i = subprocess.check_output([sys.executable,"-B","-E","-S","-c",script,self.a],
                                    cwd=PROFILES.parent,text=True).strip()
        with Station(self.a,self.key) as s:
            self.assertEqual(s.registry.candidates(),["A","C"])
            t = s.relay.resume(resume_id=i)
            self.assertEqual((t["progress"],t["coordinator"],t["next_step"]),(60,"C","tests"))
            self.assertEqual(t["coordinator_history"][0]["reason"],"shift")
            s.relay.change(i,"C","authorize",user_key=self.key)
            s.dispatcher.dispatch(i,"C",user_key=self.key)
            s.relay.change(i,"C","deliver",progress=100,done="ok")
        with Station(self.a,self.key) as s:
            self.assertEqual(s.relay.resume()["state"],"awaiting_user")

    def test_isolation(self):
        with Station(self.a,self.key) as a, Station(self.b,self.key) as b:
            i = a.relay.submit("A","same","same")["id"]
            j = b.relay.submit("A","same","same")["id"]
            self.assertNotEqual(i,j)
            self.assertEqual(a.relay.resume(resume_id=j)["state"],"not_found")
            self.assertEqual(b.relay.resume(resume_id=i)["state"],"not_found")
            a.registry.remove("B")
            self.assertIn("B",b.registry)
            a.registry.add(Agent("X","file"))
            x=a.relay.submit("X","p","private")["id"]
            a.relay.change(x,"X","authorize",user_key=self.key)
            result=a.dispatcher.dispatch(x,"X",user_key=self.key)
            self.assertEqual(Path(result["path"]).parent,self.a/"data/deliveries")
            a.backup()
            a.export()
            for d in ["data/deliveries","backups","exports"]:
                self.assertFalse(list((self.b/d).iterdir()))
        with Station(self.a,self.key) as a:
            with self.assertRaises(ValueError):
                a.registry.add(Agent("b","mock"))

    def test_reopen_requires_confirmation(self):
        with Station(self.a,self.key) as s:
            for title in ("running","authorized"):
                i=s.relay.submit("A","p",title)["id"]
                s.relay.change(i,"A","authorize",user_key=self.key)
                if title=="running":
                    s.dispatcher.dispatch(i,"A",user_key=self.key)
        with Station(self.a,object()) as s:
            for title in ("running","authorized"):
                self.assertEqual(s.relay.resume(query=title)["state"],"paused")

    def test_config_only(self):
        with Station(self.a,self.key) as s:
            s.registry.set_state("B","disabled")
            s.relay.submit("A","p","confidential")
            p=s.export()
            self.assertEqual(set(read(p)),{"agents"})
            self.assertNotIn("confidential",p.read_text(encoding="utf8"))
        with Station(Station.create(self.base/"new",p),self.key) as s:
            self.assertEqual(s.registry.candidates(),["A"])
            self.assertEqual(s.relay.resume()["state"],"not_found")

    def test_consistent_backup(self):
        with Station(self.a,self.key) as s:
            i=s.relay.submit("A","p","first")["id"]
            folder=s.backup()
            s.registry.remove("B")
            s.relay.submit("A","p","after")
            original=s.registry.identity
        with self.assertRaises(FileExistsError):
            Station.restore(folder,self.b)
        restored=Station.restore(folder,self.base/"restore")
        with Station(restored,self.key) as s:
            self.assertNotEqual(s.registry.identity,original)
            self.assertEqual(s.relay.resume()["id"],i)
            self.assertIn("B",s.registry)

    def test_swap(self):
        shutil.copyfile(self.a/"data/tasks.sqlite",self.b/"data/tasks.sqlite")
        with self.assertRaises(ValueError):
            Station(self.b,self.key)

    def test_failed_replace(self):
        with Station(self.a,self.key) as s:
            old=s.config.read_bytes()
            with patch("station.os.replace",side_effect=OSError):
                with self.assertRaises(OSError):
                    s.registry.remove("B")
            self.assertIn("B",s.registry)
            self.assertEqual(old,s.config.read_bytes())
            self.assertEqual(list(s.config.parent.iterdir()),[s.config])

    def test_lock(self):
        with Station(self.a,self.key) as s:
            with self.assertRaises(sqlite3.OperationalError):
                Station(self.a,self.key)
        with Station(self.a,self.key):
            with self.assertRaises(RuntimeError):
                s.registry.remove("B")

    def test_move(self):
        new=self.a.rename(self.base/"迁移 目录 #1")
        with Station(new,self.key) as s:
            self.assertEqual(s.registry.candidates(),["A","B"])
        self.assertFalse(self.a.exists())

    def test_invalid(self):
        with self.assertRaises(ValueError):
            Station.create(self.a/"nested")
        config=self.a/"config/station.json"
        config.write_text("{",encoding="utf8")
        with self.assertRaises(ValueError):
            Station(self.a,self.key)
        self.assertEqual(config.read_bytes(),b"{")
        (self.b/"data/tasks.sqlite").unlink()
        with self.assertRaises(FileNotFoundError):
            Station(self.b,self.key)

    def test_hardlink(self):
        path=self.b/"config/station.json"
        path.unlink()
        os.link(self.a/"config/station.json",path)
        with self.assertRaises(ValueError):
            Station(self.b,self.key)

    def test_bad_backup_not_created(self):
        with Station(self.a,self.key) as s:
            folder=s.backup()
        shutil.copyfile(self.b/"data/tasks.sqlite",folder/"tasks.sqlite")
        with self.assertRaises(ValueError):
            Station.restore(folder,self.base/"bad")
        self.assertFalse((self.base/"bad").exists())

    def test_profile_validation(self):
        with Station(self.a,self.key) as s:
            with self.assertRaises(ValueError):
                s.registry.add(Agent("unknown","unsupported"))
            self.assertNotIn("unknown",s.registry)
            s.registry.remove("A")
            with self.assertRaises(ValueError):
                s.registry.remove("B")
            self.assertIn("B",s.registry)
