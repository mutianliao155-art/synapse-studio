"""Local profile data. Profiles cannot import plugins or specify commands."""
import json
from dataclasses import dataclass, replace
from pathlib import Path


@dataclass(frozen=True)
class Agent:
    name: str
    adapter: str
    roles: tuple = ()
    capabilities: tuple = ()
    state: str = "active"

    def __post_init__(self):
        for field in ("roles", "capabilities"):
            values = getattr(self, field)
            if not isinstance(values, (list, tuple)):
                raise ValueError(field)
            object.__setattr__(self, field, tuple(values))
        for value in (self.name, self.adapter, *self.roles, *self.capabilities):
            if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
                raise ValueError("invalid label")
        if self.state not in ("active", "paused", "disabled", "unavailable"):
            raise ValueError("unknown state")


class Registry:
    def __init__(self, agents):
        self._items = {}
        self._retired = set()
        for agent in agents:
            self.add(agent)
        if not self._items:
            raise ValueError("empty profile")

    @classmethod
    def load(cls, path):
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if set(data) != {"agents"} or not isinstance(data["agents"], list):
            raise ValueError("expected agents list")
        return cls(Agent(**row) for row in data["agents"])

    def add(self, agent):
        key = agent.name.casefold()
        if key in self._retired or any(n.casefold() == key for n in self._items):
            raise ValueError("duplicate or retired identity")
        self._items[agent.name] = agent

    def remove(self, name):
        self._items.pop(name)
        self._retired.add(name.casefold())

    def set_state(self, name, state):
        self._items[name] = replace(self._items[name], state=state)

    def __contains__(self, name):
        return name in self._items and self._items[name].state == "active"

    def __iter__(self):
        return iter(self._items)

    def active(self, name):
        if name not in self:
            raise PermissionError("member unavailable")
        return self._items[name]

    def candidates(self, role=None, capability=None):
        return [a.name for a in self._items.values() if a.name in self
                and (role is None or role in a.roles)
                and (capability is None or capability in a.capabilities)]
