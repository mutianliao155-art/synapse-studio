"""One explicit directory per station. No global state, provider or shell."""
import json
import os
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from adapters import Dispatcher, Mock, Manual, File, CLI, SubprocessRunner
from evidence import revalidate_evidence
from registry import Registry, Agent
from relay import Relay

_MODULE_DIR = Path(__file__).resolve().parent
PROFILES = (
    _MODULE_DIR / "profiles"
    if (_MODULE_DIR / "profiles").is_dir()
    else Path(sys.prefix) / "share" / "synapse-studio" / "profiles"
)


def write_json(path, body):
    payload = json.dumps(body, ensure_ascii=False, indent=2).encode("utf8")
    f = NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def check_paths(root):
    for name in ("config", "config/station.json", "data", "data/tasks.sqlite",
                 "data/lock.sqlite", "data/deliveries", "backups", "exports"):
        p = root / name
        if p.is_symlink() or p.resolve() != p or (p.is_file() and p.stat().st_nlink > 1):
            raise ValueError("redirected station path")


class PersistentRegistry(Registry):
    def __init__(self, body, path):
        self.closed = False
        self.path = None
        self.identity = body["id"]
        super().__init__(Agent(**row) for row in body["agents"])
        if any(a.adapter not in ("mock","manual","file","cli") for a in self._items.values()):
            raise ValueError("unknown adapter")
        self._retired = set(body["retired"])
        if self._retired.intersection(n.casefold() for n in self):
            raise ValueError("retired identity")
        self.path = path

    def profile(self):
        return {"agents": [asdict(a) for a in self._items.values()]}

    def save(self):
        if self.closed:
            raise RuntimeError("closed station")
        if not self._items:
            raise ValueError("cannot remove last member")
        if any(a.adapter not in ("mock","file","manual","cli") for a in self._items.values()):
            raise ValueError("unknown adapter")
        write_json(self.path, dict(self.profile(), id=self.identity, retired=sorted(self._retired), version=1))

    def _update(self, operation, *args):
        if self.path is None:
            return operation(*args)
        before = self._items.copy(), self._retired.copy()
        try:
            operation(*args)
            self.save()
        except BaseException:
            self._items, self._retired = before
            raise

    def add(self, agent):
        self._update(super().add, agent)

    def edit(self, agent):
        if agent.name not in self._items:
            raise KeyError(agent.name)
        self._update(self._items.__setitem__, agent.name, agent)

    def remove(self, name):
        self._update(super().remove, name)

    def set_state(self, name, state):
        self._update(super().set_state, name, state)


def layout(root):
    root = Path(root).resolve()
    if any((p / "config/station.json").exists() for p in root.parents):
        raise ValueError("nested station")
    root.mkdir(parents=True, exist_ok=False)
    for d in ("config", "data/deliveries", "backups", "exports"):
        (root / d).mkdir(parents=True)
    return root


def verify(db, identity):
    if db.execute("SELECT id FROM station").fetchall() != [(identity,)]:
        raise ValueError("station identity mismatch")


def _has_sqlite_sidecars(db):
    return any(db.with_name(db.name + s).exists() for s in ("-wal", "-shm", "-journal"))


def _open_readonly_db(db):
    """Open SQLite read-only without creating WAL/SHM sidecars on a cleanly closed DB.

    When no -wal/-shm/-journal sidecars exist and the file is unchanged across the read,
    deserialize the bytes into an isolated query-only in-memory snapshot (strictly zero
    filesystem writes and immune to concurrent writers). On sidecar-free stat drift
    (e.g. a writer committed and closed mid-read), retry up to 3 times and refuse to
    fall back to ?mode=ro if sidecars remain absent so closed stations stay strictly
    zero-write. When sidecars exist, fall back to SQLite's live URI ?mode=ro reader.
    """
    if hasattr(sqlite3.Connection, "deserialize"):
        for _ in range(3):
            if _has_sqlite_sidecars(db):
                break
            before = db.stat()
            raw = db.read_bytes()
            after = db.stat()
            if _has_sqlite_sidecars(db):
                break
            if (
                before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns
                and len(raw) == after.st_size
            ):
                buf = bytearray(raw)
                if len(buf) >= 100 and buf[:16] == b"SQLite format 3\x00" and buf[18] == 2 and buf[19] == 2:
                    # Checkpointed WAL DB with no sidecars: switch in-memory header to legacy mode for :memory: deserialize
                    buf[18] = 1
                    buf[19] = 1
                conn = sqlite3.connect(":memory:", check_same_thread=False)
                try:
                    conn.deserialize(bytes(buf))
                    conn.execute("PRAGMA query_only=ON;")
                    return conn
                except BaseException:
                    conn.close()
                    raise
        else:
            if not _has_sqlite_sidecars(db):
                raise RuntimeError("database changed concurrently during read-only snapshot; retry")
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


class Station:
    @classmethod
    def create(cls, root, profile=None):
        reg = Registry.load(profile or PROFILES / "minimal.example.json")
        if any(a.adapter not in ("mock","manual","file","cli") for a in reg._items.values()):
            raise ValueError("unknown adapter")
        root = layout(root)
        identity = uuid4().hex
        with closing(Relay(reg, object(), root / "data/tasks.sqlite")) as r:
            r.db.execute("CREATE TABLE station(id TEXT PRIMARY KEY)")
            r.db.execute("INSERT INTO station VALUES(?)", (identity,))
        write_json(root / "config/station.json", dict(version=1, id=identity, retired=[],
                   agents=[asdict(a) for a in reg._items.values()]))
        return root

    def __init__(self, root, user_key, *, inspect_only=False, expected_id=None, cli_allowlist=None, skip_reset=False):
        location = Path(root).absolute()
        self.root = location.resolve(strict=True)
        if location.is_symlink() or getattr(location, "is_junction", lambda: False)():
            raise ValueError("station root cannot be a link")
        check_paths(self.root)
        self.config = self.root / "config/station.json"
        db = self.root / "data/tasks.sqlite"
        if not self.config.is_file() or not db.is_file():
            raise FileNotFoundError("incomplete station")
        self.lock = None
        self.relay = None
        try:
            if not inspect_only and not skip_reset:
                self.lock = sqlite3.connect(self.root / "data/lock.sqlite", timeout=0, check_same_thread=False)
                self.lock.execute("BEGIN IMMEDIATE")
            body = read(self.config)
            if body["version"] != 1:
                raise ValueError("unsupported station version")
            if expected_id is not None and body["id"] != expected_id:
                raise ValueError("工作站身份已变化，请核实后通过打开已有工作站重新定位")
            self.registry = PersistentRegistry(body, self.config)
            from context_pack import validate_fallback_pools
            self.fallback_pools = validate_fallback_pools(body.get("fallback_pools"))
            if inspect_only:
                self.reader = _open_readonly_db(db)
                verify(self.reader, self.registry.identity)
                return
            with closing(_open_readonly_db(db)) as src:
                verify(src, self.registry.identity)
            self.relay = Relay(self.registry, user_key, db)
            cli_runner = None
            if cli_allowlist is None:
                allow_file = self.root / "config/cli_allowlist.private.json"
                if allow_file.exists():
                    if allow_file.is_symlink() or allow_file.resolve() != allow_file or allow_file.stat().st_nlink > 1:
                        raise ValueError("redirected cli allowlist")
                    cli_allowlist = read(allow_file)
            if cli_allowlist is not None:
                cli_runner = SubprocessRunner(cli_allowlist)
            self.dispatcher = Dispatcher(
                self.relay,
                dict(mock=Mock(), manual=Manual(), cli=CLI(cli_runner), file=File(self.root / "data/deliveries")),
                allowed_roots=[self.root],
            )
            if not skip_reset:
                self._reset_execution()
        except BaseException:
            self.close()
            raise

    def _reset_execution(self):
        db = self.relay.db
        with db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT id,body FROM relay_tasks").fetchall()
            tasks = {i: json.loads(raw) for i, raw in rows}
            parents_to_pause = set()
            for i, t in tasks.items():
                if t["state"] in ("authorized", "running"):
                    t["state"] = "paused"
                    t["active_dispatch"] = None
                    t["next_step"] = "重启后核对执行情况，再授权。" + t["next_step"]
                    if t.get("parent_id"):
                        parents_to_pause.add(t["parent_id"])
                    if t.get("plan_status") == "approved":
                        t["plan_status"] = "paused"
                    db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), i))
            for pid in parents_to_pause:
                p = tasks.get(pid)
                if p and p.get("plan_status") == "approved":
                    p["plan_status"] = "paused"
                    if p["state"] == "running":
                        p["state"] = "paused"
                    p["next_step"] = "重启后子任务已暂停，请核对后再恢复计划。" + p.get("next_step", "")
                    db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(p), pid))

    def merge(self, task_id, actor, *, user_key, override_reason="", require_evidence=False):
        if self.registry.closed or self.relay is None:
            raise RuntimeError("closed or read-only station")
        if user_key is not self.relay._key:
            raise PermissionError("explicit user confirmation required")
        task = self.relay.resume(resume_id=task_id)
        if "id" not in task:
            raise KeyError(task_id)
        check = revalidate_evidence(task, allowed_roots=[self.root])
        if not check["ok"]:
            raise ValueError("产物校验失败，无法确认完成：" + "；".join(check["issues"]))
        reason = override_reason.strip() if isinstance(override_reason, str) else ""
        if "\x00" in reason or len(reason) > 300:
            raise ValueError("invalid override_reason")
        if require_evidence and not check["has_verified_evidence"] and not reason:
            raise ValueError("缺少可验证产物或测试回执，请填写人工豁免理由 (override_reason)")
        audit = dict(
            verified_at=check["verified_at"],
            has_verified_evidence=check["has_verified_evidence"],
            override_reason=reason,
            verified_artifacts=sum(1 for a in check["artifacts"] if a.get("status") == "verified"),
            test_status=(check["test_receipt"]["status"] if check["test_receipt"] else None),
        )
        updated = self.relay.change(task_id, actor, "merge", user_key=user_key, merge_audit=audit)
        return updated, check

    def export(self):
        if self.registry.closed:
            raise RuntimeError('closed station')
        path = self.root / "exports" / (uuid4().hex + ".private.json")
        write_json(path, self.registry.profile())
        return path

    def backup(self):
        if self.registry.closed:
            raise RuntimeError("closed station")
        folder = self.root / "backups" / uuid4().hex
        folder.mkdir()
        with closing(sqlite3.connect(folder / "tasks.sqlite")) as dst:
            (self.relay.db if self.relay else self.reader).backup(dst)
        write_json(folder / "station.json", read(self.config))
        return folder

    @classmethod
    def restore(cls, folder, root):
        folder = Path(folder).resolve(strict=True)
        body = read(folder / "station.json")
        if body["version"] != 1:
            raise ValueError("unsupported backup")
        PersistentRegistry(body, None)
        with closing(_open_readonly_db(folder / "tasks.sqlite")) as src:
            verify(src, body["id"])
            if src.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("invalid backup")
            root = layout(root)
            body["id"] = uuid4().hex
            with closing(sqlite3.connect(root / "data/tasks.sqlite")) as dst:
                src.backup(dst)
                dst.execute("UPDATE station SET id=?", (body["id"],))
                dst.commit()
            write_json(root / "config/station.json", body)
            return root

    def close(self):
        if hasattr(self, "registry"):
            self.registry.closed = True
        if self.relay:
            self.relay.close()
        if hasattr(self, "reader"):
            self.reader.close()
        if self.lock is not None:
            self.lock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Offline Synapse Studio station")
    parser.add_argument("action", choices=("init","status","export","backup","restore"))
    parser.add_argument("root", type=Path)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    if args.action == "init":
        print(Station.create(args.root, args.source))
    elif args.action == "restore":
        if not args.source:
            parser.error("restore requires --source")
        print(Station.restore(args.source, args.root))
    else:
        with Station(args.root, object(), inspect_only=True) as station:
            if args.action == "status":
                print(station.registry.identity, station.registry.candidates(),
                      station.reader.execute("SELECT COUNT(*) FROM relay_tasks").fetchone()[0])
            elif args.action == "backup":
                print(station.backup())
            else:
                print(station.export())
