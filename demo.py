"""Run a synthetic handoff with a selected local profile."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
from registry import Registry
from adapters import Dispatcher, Mock, Manual, File, CLI
from relay import Relay


def demo(profile):
    reg = Registry.load(Path(__file__).parent / "profiles" / (profile + ".example.json"))
    key = object()
    with TemporaryDirectory() as tmp, closing(Relay(reg, key)) as r:
        d = Dispatcher(r, dict(mock=Mock(), manual=Manual(), file=File(tmp), cli=CLI()))
        a = reg.candidates("协调")[0]
        b = next(x for x in reg.candidates() if x != a)
        i = r.submit(a, "example", "离线演示")["id"]
        print(profile, reg.candidates(), i)
        for name in (a, b):
            r.change(i,name,"authorize",user_key=key)
            result = d.dispatch(i,name,user_key=key)
            print(name, result["status"])
            if name == a:
                r.change(i,a,"pause",progress=60,done="模拟初稿",next_step="模拟复核")
                r.change(i,a,"handoff",target=b,reason="演示换人")
        print(r.change(i,b,"deliver",progress=100,done="模拟完成")["state"], i)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", choices=["minimal","personal","office"], nargs="?", default="minimal")
    demo(parser.parse_args().profile)
