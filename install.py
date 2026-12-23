"""Per-user, no admin rights. Always install into a fresh directory."""
import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

FILES = ("audit.py","cli.py","context_pack.py","demo.py","mcp_server.py","workflows.py","worktree.py","stream_ledger.py","discovery.py","discover.js","evidence.py","roundtable.py","scheduler.py","studio.py","station.py","registry.py","relay.py","adapters.py","index.html",
         "logo.svg","studio.css","studio.js","Start.cmd","README.md","README.en.md","CONTRACTS.md","LICENSE",".gitignore")


def install(target):
    if sys.version_info < (3,10):
        raise RuntimeError("Requires Python 3.10+")
    src = Path(__file__).resolve().parent
    target = Path(target).resolve()
    files = [src/name for name in FILES] + [src/"profiles"/(name+".example.json")
            for name in ("minimal","personal","office")]
    if any(not x.is_file() for x in files):
        raise FileNotFoundError("Incomplete installation source")
    target.mkdir(parents=True,exist_ok=False)
    (target/"profiles").mkdir()
    for file in files:
        shutil.copyfile(file,target/file.relative_to(src))
    return target/"Start.cmd"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target",nargs="?",default=Path.home()/"Synapse Studio App")
    print(install(parser.parse_args().target))
