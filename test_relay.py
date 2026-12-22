from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from relay import Relay


class Offline(unittest.TestCase):
    def setUp(self):
        self.key = object()
        self.r = Relay(["A", "B"], self.key)
        self.addCleanup(self.r.close)
        self.id = self.r.submit("A", "demo", "订单 API")["id"]

    def test_restart_and_relay(self):
        for members in [("A", "B"), ("writer", "tester", "reader")]:
            a, b = members[:2]
            with self.subTest(members=members), TemporaryDirectory() as tmp:
                db = Path(tmp) / "demo.sqlite"
                with closing(Relay(members, self.key, db)) as r:
                    i = r.submit(a, "demo", "订单 API")["id"]
                    r.change(i, a, "authorize", user_key=self.key)
                    r.change(i, a, "start")
                    r.change(i, a, "pause", progress=60, done="订单接口", next_step="补测试")
                with closing(Relay(members, self.key, db)) as r:
                    found = r.submit(b, "demo", "继续 " + i)
                    self.assertEqual((found["id"], found["coordinator"]), (i, a))
                    t = r.change(i, a, "handoff", target=b, reason="模拟额度耗尽")
                    self.assertEqual((t["coordinator"], t["progress"], t["done"], t["next_step"]),
                                     (b, 60, "订单接口", "补测试"))
                    self.assertEqual(t["coordinator_history"][0]["from"], a)
                    with self.assertRaises(PermissionError):
                        r.change(i, a, "authorize", user_key=self.key)
                    with self.assertRaises(ValueError):
                        r.change(i, b, "start")
                    r.change(i, b, "authorize", user_key=self.key)
                    r.change(i, b, "start")
                    r.change(i, b, "deliver", progress=100, done="订单接口及测试")
                    with self.assertRaises(PermissionError):
                        r.change(i, b, "merge", user_key=object())
                    self.assertEqual(r.resume(resume_id=i)["state"], "awaiting_user")
                    end = r.change(i, b, "merge", user_key=self.key)
                    self.assertEqual((end["id"], end["state"]), (i, "merged"))
                    self.assertEqual([x["progress"] for x in end["checkpoints"]], [60, 100])
                    with self.assertRaises(ValueError):
                        r.change(i, b, "handoff", target=a, reason="retry")

    def test_duplicate(self):
        self.assertEqual(self.r.submit("B", "demo", " 订单  Ａｐｉ ")["id"], self.id)
        self.assertEqual(self.r.resume()["coordinator"], "A")

    def test_ambiguous(self):
        self.r.submit("B", "other", "订单 API")
        self.assertEqual(self.r.resume(query="继续订单")["state"], "needs_clarification")
        self.assertEqual(self.r.resume(project="demo", query="订单")["id"], self.id)
        self.r.submit("A", "demo", "订单导出")
        result = self.r.submit("B", "demo", "继续订单")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(len(self.r.resume()["candidates"]), 3)

    def test_missing_no_create(self):
        self.assertEqual(self.r.submit("B", "demo", "接续未知")["state"], "not_found")
        self.assertEqual(self.r.resume(project="other", resume_id=self.id)["state"], "not_found")
        self.assertEqual(self.r.resume()["id"], self.id)

    def test_invalid_handoff_rolls_back(self):
        before = self.r.resume()
        for target, reason in [("A","same"), ("X","unknown"), ("B"," "), ("B","x"*161)]:
            with self.assertRaises(ValueError):
                self.r.change(self.id, "A", "handoff", target=target, reason=reason)
            self.assertEqual(self.r.resume(), before)

    def test_authorization_does_not_transfer(self):
        self.r.change(self.id, "A", "authorize", user_key=self.key)
        self.r.change(self.id, "A", "handoff", target="B", reason="shift")
        with self.assertRaises(ValueError):
            self.r.change(self.id, "B", "start")

    def test_gates(self):
        with self.assertRaises(PermissionError):
            self.r.change(self.id, "A", "authorize")
        for action in ("start", "merge"):
            with self.assertRaises(ValueError):
                self.r.change(self.id, "A", action, user_key=self.key)
        self.r.change(self.id, "A", "authorize", user_key=self.key)
        self.r.change(self.id, "A", "start")
        with self.assertRaises(ValueError):
            self.r.change(self.id, "A", "handoff", target="B", reason="busy")
        with self.assertRaises(ValueError):
            self.r.change(self.id, "A", "deliver", progress=60, done="partial")


if __name__ == "__main__":
    unittest.main(verbosity=2)
