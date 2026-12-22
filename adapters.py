"""Adapters receive a detached task snapshot only, never the ledger or user key."""
import json
from pathlib import Path
from uuid import uuid4
from typing import Protocol


class Adapter(Protocol):
    def send(self, task: dict) -> dict: ...


class Mock:
    def send(self, task):
        return dict(status="simulated", id=task["id"], agent=task["coordinator"])


class Manual:
    def send(self, task):
        return dict(status="waiting_manual", text=json.dumps(task, ensure_ascii=False, indent=2))


class File:
    def __init__(self, outbox):
        self.outbox = Path(outbox)

    def send(self, task):
        self.outbox.mkdir(parents=True, exist_ok=True)
        path = self.outbox / (uuid4().hex + ".json")
        with path.open("x", encoding="utf8") as f:
            json.dump(task, f, ensure_ascii=False)
        return dict(status="exported", path=str(path))


class CLI:
    """Only the trusted host can provide a runner. No subprocess by default."""
    def __init__(self, runner=None):
        self.runner = runner

    def send(self, task):
        if self.runner is None:
            raise PermissionError("CLI runner not configured")
        return self.runner(json.dumps(task, ensure_ascii=False))


class Dispatcher:
    def __init__(self, relay, adapters):
        self.relay = relay
        self.adapters = dict(adapters)
        for name in relay.members.candidates():
            self.resolve(name)

    def resolve(self, name):
        member = self.relay.members.active(name)
        if member.adapter not in self.adapters:
            raise ValueError("unregistered adapter")
        return self.adapters[member.adapter]

    def dispatch(self, task_id, actor, *, capability=None, user_key=None):
        member = self.relay.members.active(actor)
        if capability is not None and capability not in member.capabilities:
            raise PermissionError("unsupported capability")
        adapter = self.resolve(actor)
        if user_key is not self.relay._key:
            raise PermissionError("explicit dispatch confirmation required")
        task = self.relay.change(task_id, actor, "start")
        try:
            return adapter.send(task.copy())
        except Exception:
            # The adapter may already have produced side effects. Never retry automatically.
            self.relay.change(task_id, actor, "pause", progress=task["progress"],
                              done=task["done"] or "尚无已确认成果",
                              next_step="核对适配器回执后再授权")
            raise
