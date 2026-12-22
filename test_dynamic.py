import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from registry import Agent, Registry
from relay import Relay
from adapters import CLI, File, Mock, Manual, Dispatcher

PROFILES = Path(__file__).parent / "profiles"


class Dynamic(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "out"
        self.key = object()
        self.reg = Registry.load(PROFILES / "minimal.example.json")
        self.r = Relay(self.reg, self.key)
        self.addCleanup(self.r.close)
        self.calls = []
        self.adapters = dict(mock=Mock(), manual=Manual(), file=File(self.out),
                             cli=CLI(lambda s: self.calls.append(json.loads(s)) or {"status":"stub"}))
        self.d = Dispatcher(self.r, self.adapters)
        self.i = self.r.submit("A","p","任务")["id"]

    def prepare(self, name):
        self.reg.add(Agent(name, name))
        i = self.r.submit(name,"p",name)["id"]
        self.r.change(i,name,"authorize",user_key=self.key)
        return i

    def test_profiles(self):
        for profile, count in [("minimal",2),("office",3),("personal",3)]:
            reg = Registry.load(PROFILES / (profile+".example.json"))
            self.assertEqual(len(reg.candidates()), count)
            self.assertEqual(len(reg.candidates("协调")), 2 if profile == "minimal" else 1)
            r = Relay(reg,self.key)
            self.addCleanup(r.close)
            d = Dispatcher(r,self.adapters)
            a,b = reg.candidates()[:2]
            i = r.submit(a,"p","任务")["id"]
            r.change(i,a,"handoff",target=b,reason="test")
            r.change(i,b,"authorize",user_key=self.key)
            self.assertIn("status",d.dispatch(i,b,user_key=self.key))

    def test_live_add_remove(self):
        self.reg.add(Agent("三号","mock",["协调"],["测试"]))
        self.assertEqual(self.reg.candidates("协调","测试"), ["B","三号"])
        self.r.change(self.i,"A","handoff",target="三号",reason="test")
        self.reg.remove("A")
        with self.assertRaises(ValueError):
            self.r.submit("A","p","another")
        with self.assertRaises(ValueError):
            self.reg.add(Agent("a","manual"))

    def test_invalid(self):
        for fn in [lambda: self.reg.add(Agent("a","mock")),lambda: Agent(" ","mock"),
                   lambda: Agent("X","mock","review"),lambda: self.reg.set_state("A","bad")]:
            with self.assertRaises(ValueError):
                fn()
        self.assertIn("A",self.reg)
        self.reg.add(Agent("X","unknown"))
        with self.assertRaises(ValueError):
            Dispatcher(self.r,self.adapters)

    def test_states(self):
        for state in ["paused","disabled","unavailable"]:
            self.reg.set_state("B",state)
            self.assertNotIn("B",self.reg.candidates())
            with self.assertRaises(ValueError):
                self.r.change(self.i,"A","handoff",target="B",reason="test")
        self.reg.set_state("B","active")
        self.assertIn("B",self.reg)

    def test_recovery(self):
        with self.assertRaises(PermissionError):
            self.r.change(self.i,None,"recover",target="B",reason="x",user_key=self.key)
        self.r.change(self.i,"A","authorize",user_key=self.key)
        self.d.dispatch(self.i,"A",user_key=self.key)
        self.reg.remove("A")
        with self.assertRaises(PermissionError):
            self.r.change(self.i,None,"recover",target="B",reason="x")
        t = self.r.change(self.i,None,"recover",target="B",reason="removed",user_key=self.key)
        self.assertEqual((t["coordinator"],t["state"]),("B","pending"))

    def test_mock_once(self):
        self.r.change(self.i,"A","authorize",user_key=self.key)
        with self.assertRaises(PermissionError):
            self.d.dispatch(self.i,"A",capability="测试",user_key=self.key)
        self.assertEqual(self.d.dispatch(self.i,"A",user_key=self.key)["status"],"simulated")
        with self.assertRaises(ValueError):
            self.d.dispatch(self.i,"A",user_key=self.key)

    def test_manual(self):
        i = self.prepare("manual")
        result = self.d.dispatch(i,"manual",user_key=self.key)
        self.assertEqual(json.loads(result["text"])["id"],i)
        self.assertEqual(self.r.resume(resume_id=i)["state"],"running")
        self.assertFalse(self.out.exists())

    def test_file(self):
        i = self.prepare("file")
        with self.assertRaises(PermissionError):
            self.d.dispatch(i,"file")
        self.assertFalse(self.out.exists())
        path = Path(self.d.dispatch(i,"file",user_key=self.key)["path"])
        self.assertEqual(path.parent,self.out)
        self.assertEqual(json.loads(path.read_text(encoding="utf8"))["id"],i)

    def test_cli_gates(self):
        i = self.prepare("cli")
        for name,key in [("cli",None),("A",self.key)]:
            with self.assertRaises(PermissionError):
                self.d.dispatch(i,name,user_key=key)
        self.reg.set_state("cli","disabled")
        with self.assertRaises(PermissionError):
            self.d.dispatch(i,"cli",user_key=self.key)
        self.assertFalse(self.calls)
        self.reg.set_state("cli","active")
        self.d.dispatch(i,"cli",user_key=self.key)
        self.assertEqual([t["id"] for t in self.calls],[i])

    def test_no_runner(self):
        i = self.prepare("cli")
        self.d.adapters["cli"] = CLI()
        with self.assertRaises(PermissionError):
            self.d.dispatch(i,"cli",user_key=self.key)
        self.assertEqual(self.r.resume(resume_id=i)["state"],"paused")
        with self.assertRaises(ValueError):
            self.d.dispatch(i,"cli",user_key=self.key)
        self.assertFalse(self.calls)


    def test_recovery_after_delivery_requires_new_confirmation(self):
        self.r.change(self.i,"A","authorize",user_key=self.key)
        self.d.dispatch(self.i,"A",user_key=self.key)
        self.r.change(self.i,"A","deliver",progress=100,done="已交付")
        self.reg.set_state("A","unavailable")
        t = self.r.change(self.i,None,"recover",target="B",reason="离线",user_key=self.key)
        self.assertEqual((t["done"],t["state"]),("已交付","pending"))
        with self.assertRaises(ValueError):
            self.r.change(self.i,"B","merge",user_key=self.key)

    def test_failing_adapter_no_retry(self):
        i = self.prepare("cli")
        def fail(payload):
            self.calls.append(payload)
            raise RuntimeError("no receipt")
        self.d.adapters["cli"] = CLI(fail)
        with self.assertRaises(RuntimeError):
            self.d.dispatch(i,"cli",user_key=self.key)
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.r.resume(resume_id=i)["state"],"paused")
