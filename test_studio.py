from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from studio import Studio
from install import install


class StudioTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.app = Studio(self.path/"home")
        self.addCleanup(self.app.close)

    def run_action(self, action, **args):
        return self.app.run(dict(version=self.app.version, action=action, **args))

    def create(self,name):
        return self.run_action("create",path=str(self.path/name),profile="minimal")

    def test_demo_cleanup(self):
        folder = Path(self.run_action("demo")["root"])
        self.assertTrue(folder.is_dir())
        with self.assertRaises(ValueError):
            self.create(folder.parent/"new")
        self.create("real")
        self.assertFalse(folder.exists())
        self.assertEqual(len(self.app.recent),1)

    def test_recent_after_restart(self):
        a = self.create("a")
        self.run_action("submit",actor="A",project="p",title="task")
        self.app.close()
        with self.subTest("recent"):
            app = Studio(self.path/"home")
            self.addCleanup(app.close)
            data = app.run(dict(version=0,action="open",path=app.recent[0]))
            self.assertEqual(data["identity"],a["identity"])
            self.assertEqual(len(data["tasks"]),1)

    def test_stale_tab(self):
        a=self.create("a")
        self.create("b")
        with self.assertRaises(ValueError):
            self.app.run(dict(version=a["version"],action="remove",name="A"))
        self.assertIn("A",self.app.s.registry)

    def test_failed_switch(self):
        a=self.create("a")
        with self.assertRaises(FileNotFoundError):
            self.run_action("open",path=str(self.path/"absent"))
        self.assertEqual(self.app.state()["identity"],a["identity"])

    def test_edit(self):
        a=self.create("a")
        self.run_action("edit",name="A",roles=["test"],capabilities=["qa"],state="paused",adapter="manual")
        self.create("b")
        agent=self.run_action("open",path=a["root"])["agents"][0]
        self.assertEqual((agent["adapter"],agent["roles"],agent["state"]),("manual",("test",),"paused"))

    def test_install(self):
        dest=self.path/"app"
        self.assertTrue(install(dest).is_file())
        with self.assertRaises(FileExistsError):
            install(dest)
        self.assertFalse((dest/"data").exists())

    def test_ambiguous(self):
        self.create("a")
        for title in ("订单查询","订单导出","继续订单"):
            result=self.run_action("submit",actor="A",project="p",title=title)
        self.assertEqual(len(result["candidates"]),2)
        self.assertEqual(len(result["tasks"]),2)

