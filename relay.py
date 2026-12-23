"""Offline task ledger. No provider, shell, network or repository access."""
from registry import Registry
from roundtable import canonical_plan_sha256, validate_entry, validate_plan
import json
import re
import sqlite3
import threading
import unicodedata
from datetime import datetime, timezone
from uuid import uuid4

CONTINUE = re.compile(r'^(?:请(?:帮我)?|帮我)?(?:继续|接续|续接|接着|接手|恢复原任务|跟进原任务|resume\b|continue\b)', re.I)


def normalized(title):
    return ' '.join(unicodedata.normalize('NFKC', title).casefold().split())


class Relay:
    def __init__(self, members, user_key, path=":memory:"):
        self.members = members if isinstance(members, Registry) else frozenset(members)
        if not self.members or any(not x.strip() for x in self.members) or user_key is None:
            raise ValueError("members and user key required")
        self._key = user_key
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA busy_timeout=5000;")
        if str(path) != ":memory:":
            try:
                self.db.execute("PRAGMA journal_mode=WAL;")
            except sqlite3.OperationalError:
                pass
        self.db.execute("""CREATE TABLE IF NOT EXISTS relay_tasks(
            id TEXT PRIMARY KEY, project TEXT, title_key TEXT, body TEXT,
            UNIQUE(project,title_key))""")

    def close(self):
        with self._lock:
            self.db.close()

    def resume(self, *, resume_id=None, project=None, query=""):
        with self._lock:
            if resume_id is not None:
                rows = self.db.execute("SELECT body FROM relay_tasks WHERE id=?", (resume_id,)).fetchall()
            else:
                term = CONTINUE.sub("", normalized(query)).strip()
                rows = self.db.execute("SELECT body FROM relay_tasks WHERE instr(title_key,?)>0", (term,)).fetchall()
        tasks = [json.loads(row[0]) for row in rows]
        if project is not None:
            tasks = [t for t in tasks if t["project"] == project]
        if len(tasks) == 1:
            return tasks[0]
        return {"state": "needs_clarification" if tasks else "not_found",
                "candidates": [{k: t[k] for k in ("id", "project", "title")} for t in tasks]}

    def submit(self, actor, project, title, *, parent_id=None, plan_key=None, depends_on=None,
               spec_path=None, spec_sha256=None, next_step=""):
        if actor not in self.members or not project.strip() or not normalized(title):
            raise ValueError("invalid request")
        project = project.strip()
        name = normalized(title)
        if CONTINUE.match(name):
            suffix = CONTINUE.sub("", name).strip()
            if re.fullmatch("[0-9a-f]{32}", suffix):
                return self.resume(project=project, resume_id=suffix)
            return self.resume(project=project, query=name)
        task = dict(id=uuid4().hex, project=project, title=title.strip(), coordinator=actor,
                    state="pending", progress=0, done="", next_step=str(next_step or "").strip(),
                    checkpoints=[], coordinator_history=[],
                    evidence={"artifacts": [], "test_receipt": None}, dispatched_at=None, merge_audit=None,
                    archived=False, discussion=[], plan=None, plan_status="none", plan_sha256=None,
                    parent_id=parent_id, plan_key=plan_key, depends_on=list(depends_on or []),
                    spec_path=spec_path, spec_sha256=spec_sha256, failover_history=[])
        with self._lock:
            self.db.execute("INSERT INTO relay_tasks VALUES(?,?,?,?) ON CONFLICT(project,title_key) DO NOTHING",
                            (task["id"], project, name, json.dumps(task)))
            row = self.db.execute("SELECT body FROM relay_tasks WHERE project=? AND title_key=?",
                                  (project, name)).fetchone()
        return json.loads(row[0])

    def set_spec(self, task_id, spec_path, spec_sha256):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=task_id)
                if "id" not in t:
                    raise KeyError(task_id)
                if t.get("state") == "merged" or t.get("archived"):
                    raise ValueError("cannot attach spec to a merged or archived task")
                t["spec_path"] = spec_path
                t["spec_sha256"] = spec_sha256
                self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), task_id))
                self.db.commit()
                return t
            except BaseException:
                self.db.rollback()
                raise

    def record_failover(self, task_id, from_actor, to_actor, reason, *, user_key):
        if user_key is not self._key:
            raise PermissionError("explicit user confirmation required")
        if to_actor not in self.members or to_actor == from_actor:
            raise ValueError(f"invalid failover target: {to_actor}")
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=task_id)
                if "id" not in t:
                    raise KeyError(task_id)
                if t["coordinator"] != from_actor:
                    raise ValueError(f"coordinator mismatch during failover: expected {from_actor}, got {t['coordinator']}")
                if t.get("state") not in ("running", "paused", "authorized"):
                    raise ValueError(f"cannot failover task in state {t.get('state')}")
                ts = datetime.now(timezone.utc).isoformat()
                clean_reason = str(reason or "provider failover").strip()[:400]
                t.setdefault("failover_history", []).append({
                    "from": from_actor,
                    "to": to_actor,
                    "reason": clean_reason,
                    "time": ts,
                })
                t.setdefault("coordinator_history", []).append({
                    "action": "failover",
                    "from": from_actor,
                    "to": to_actor,
                    "reason": clean_reason,
                    "time": ts,
                })
                t["coordinator"] = to_actor
                t["active_dispatch"] = None
                t["state"] = "pending" if t.get("parent_id") else "paused"
                t["done"] = f"自动故障切换（{from_actor} -> {to_actor}）：{clean_reason}"
                self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), task_id))
                self.db.commit()
                return t
            except BaseException:
                self.db.rollback()
                raise

    def _get_subtasks_locked(self, parent_id):
        rows = self.db.execute("SELECT body FROM relay_tasks ORDER BY rowid ASC").fetchall()
        return [t for (raw,) in rows if (t := json.loads(raw)).get("parent_id") == parent_id]

    def get_subtasks(self, parent_id):
        with self._lock:
            return self._get_subtasks_locked(parent_id)

    def append_discussion(self, task_id, entry):
        proposed = entry.get("proposed_plan") if isinstance(entry, dict) else None
        clean = validate_entry(entry)
        if clean["actor"] not in self.members:
            raise ValueError(f"unknown or inactive actor: {clean['actor']}")
        norm_plan = None
        if proposed is not None:
            norm_plan = validate_plan(proposed, active_members=self.members)
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=task_id)
                if "id" not in t:
                    raise KeyError(task_id)
                if norm_plan is not None:
                    if t.get("plan_status", "none") in ("approved", "paused", "completed", "aborted") or self._get_subtasks_locked(task_id):
                        raise ValueError("cannot replace plan after subtasks have been materialized")
                    t["plan"] = norm_plan
                    t["plan_status"] = "draft"
                    t["plan_sha256"] = canonical_plan_sha256(norm_plan)
                t.setdefault("discussion", []).append(clean)
                self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), task_id))
                self.db.commit()
                return t
            except BaseException:
                self.db.rollback()
                raise

    def set_plan(self, task_id, plan, *, status="draft"):
        if status not in ("draft", "converged"):
            raise ValueError("set_plan only accepts status='draft' or 'converged'")
        norm = validate_plan(plan, active_members=self.members)
        sha = canonical_plan_sha256(norm)
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=task_id)
                if "id" not in t:
                    raise KeyError(task_id)
                if t.get("parent_id"):
                    raise ValueError("cannot set plan on a child subtask")
                if t.get("state") == "merged" or t.get("archived"):
                    raise ValueError("cannot set plan on a merged or archived task")
                if t.get("plan_status", "none") in ("approved", "paused", "completed", "aborted") or self._get_subtasks_locked(task_id):
                    raise ValueError("cannot overwrite plan after approval or subtask materialization")
                t["plan"] = norm
                t["plan_status"] = status
                t["plan_sha256"] = sha
                self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), task_id))
                self.db.commit()
                return t
            except BaseException:
                self.db.rollback()
                raise

    @staticmethod
    def _expected_acceptance(st):
        acc = st.get("acceptance")
        return "；".join(acc.get("checks", [])) if isinstance(acc, dict) else str(acc or "").strip()

    @staticmethod
    def _subtasks_match_plan(parent_id, existing, norm):
        expected = norm.get("subtasks") or []
        if len(existing) != len(expected):
            return False
        by_key = {s.get("plan_key"): s for s in existing}
        if len(by_key) != len(expected):
            return False
        id_to_key = {s["id"]: s.get("plan_key") for s in existing}
        for st in expected:
            k = st["key"]
            sub = by_key.get(k)
            if sub is None:
                return False
            expected_title = f"[{parent_id[:6]}:{k}] {st['title'].strip()}"
            if sub.get("title") != expected_title:
                return False
            hist = sub.get("coordinator_history") or []
            orig_assignee = hist[0].get("from") if hist else sub.get("coordinator")
            if orig_assignee != st["assignee"]:
                return False
            actual_deps = {id_to_key.get(dep) for dep in sub.get("depends_on", [])}
            if actual_deps != set(st.get("depends_on", [])):
                return False
            expected_acc = Relay._expected_acceptance(st)
            if "plan_acceptance" in sub:
                if sub.get("plan_acceptance") != expected_acc:
                    return False
            elif not sub.get("checkpoints") and sub.get("state") in ("pending", "authorized", "running"):
                if sub.get("next_step", "") != expected_acc:
                    return False
        return True

    @staticmethod
    def _effective_plan_limit(plan, override=None):
        try:
            plan_limit = max(1, min(int((plan or {}).get("max_concurrent", 2)), 4))
        except (TypeError, ValueError):
            plan_limit = 1
        if override is None:
            return plan_limit
        try:
            return max(1, min(plan_limit, int(override)))
        except (TypeError, ValueError):
            return 1

    def reset_orphaned_subtasks(self, parent_id, sub_ids, *, user_key, include_paused=False):
        if user_key is not self._key:
            raise PermissionError("explicit user confirmation required")
        target_ids = set(sub_ids)
        if not target_ids:
            return 0
        count = 0
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for s in self._get_subtasks_locked(parent_id):
                    if s["id"] not in target_ids or s["progress"] >= 100:
                        continue
                    if s["state"] == "running" or (include_paused and s["state"] == "paused"):
                        s["state"] = "pending"
                        s["active_dispatch"] = None
                        self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(s), s["id"]))
                        count += 1
                self.db.commit()
                return count
            except BaseException:
                self.db.rollback()
                raise

    def approve_plan(self, parent_id, *, user_key, expected_sha256=None):
        if user_key is not self._key:
            raise PermissionError("explicit user confirmation required")
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=parent_id)
                if "id" not in t:
                    raise KeyError(parent_id)
                cur_status = t.get("plan_status", "none")
                if cur_status == "approved":
                    if expected_sha256 is not None and t.get("plan_sha256") != expected_sha256:
                        raise ValueError("plan_sha256 mismatch")
                    subs = self._get_subtasks_locked(parent_id)
                    if subs and t.get("plan"):
                        norm_cur = validate_plan(t["plan"], active_members=self.members)
                        if t.get("plan_sha256") and t.get("plan_sha256") != canonical_plan_sha256(norm_cur):
                            raise ValueError("existing subtasks do not match current plan; ledger reconciliation required")
                        if not self._subtasks_match_plan(parent_id, subs, norm_cur):
                            raise ValueError("existing subtasks do not match current plan; ledger reconciliation required")
                    self.db.commit()
                    return t, subs
                if cur_status not in ("draft", "converged", "paused"):
                    raise ValueError(f"cannot approve plan from {cur_status}")
                plan = t.get("plan")
                norm = validate_plan(plan, active_members=self.members)
                actual_sha = canonical_plan_sha256(norm)
                if expected_sha256 is not None and actual_sha != expected_sha256:
                    raise ValueError("plan_sha256 mismatch")
                existing = self._get_subtasks_locked(parent_id)
                if existing:
                    if t.get("plan_sha256") and t.get("plan_sha256") != actual_sha:
                        raise ValueError("existing subtasks do not match current plan; ledger reconciliation required")
                    if not self._subtasks_match_plan(parent_id, existing, norm):
                        raise ValueError("existing subtasks do not match current plan; ledger reconciliation required")
                if not existing:
                    order = norm["topo_order"]
                    by_key = {st["key"]: st for st in norm["subtasks"]}
                    key_to_id = {}
                    created = []
                    for k in order:
                        st = by_key[k]
                        sub_id = uuid4().hex
                        key_to_id[k] = sub_id
                        dep_ids = [key_to_id[d] for d in st.get("depends_on", [])]
                        sub_title = f"[{t['id'][:6]}:{k}] {st['title'].strip()}"
                        sub_name = normalized(sub_title)
                        next_step = self._expected_acceptance(st)
                        sub_task = dict(
                            id=sub_id,
                            project=t["project"],
                            title=sub_title,
                            coordinator=st["assignee"],
                            state="pending",
                            progress=0,
                            done="",
                            next_step=next_step,
                            plan_acceptance=next_step,
                            checkpoints=[],
                            coordinator_history=[],
                            evidence={"artifacts": [], "test_receipt": None},
                            dispatched_at=None,
                            merge_audit=None,
                            archived=False,
                            discussion=[],
                            plan=None,
                            plan_status="none",
                            plan_sha256=None,
                            parent_id=parent_id,
                            plan_key=k,
                            depends_on=dep_ids,
                            spec_path=t.get("spec_path"),
                            spec_sha256=t.get("spec_sha256"),
                            failover_history=[],
                        )
                        self.db.execute(
                            "INSERT INTO relay_tasks VALUES(?,?,?,?)",
                            (sub_id, t["project"], sub_name, json.dumps(sub_task)),
                        )
                        created.append(sub_task)
                    existing = created
                else:
                    for s in existing:
                        if s["state"] == "paused" and s["progress"] < 100:
                            s["state"] = "pending"
                            s["active_dispatch"] = None
                            self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(s), s["id"]))
                t["plan"] = norm
                t["plan_status"] = "approved"
                t["plan_sha256"] = actual_sha
                if t["state"] in ("pending", "paused"):
                    t["state"] = "running"
                    t["next_step"] = f"已批准拆单计划（{len(existing)} 个子任务），自动派工中"
                self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), parent_id))
                self.db.commit()
                return t, existing
            except BaseException:
                self.db.rollback()
                raise

    def claim_next_ready_subtask(self, parent_id, *, user_key, max_concurrent=None):
        if user_key is not self._key:
            raise PermissionError("explicit user confirmation required")
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=parent_id)
                if "id" not in t or t.get("plan_status") != "approved":
                    self.db.commit()
                    return None, None
                subs = self._get_subtasks_locked(parent_id)
                eff_limit = self._effective_plan_limit(t.get("plan"), override=max_concurrent)
                active_count = sum(1 for s in subs if s["state"] in ("authorized", "running"))
                if active_count >= eff_limit:
                    self.db.commit()
                    return None, None
                merged_ids = {s["id"] for s in subs if s["state"] == "merged"}
                for s in subs:
                    if s["state"] == "pending" and all(dep in merged_ids for dep in s.get("depends_on", [])):
                        dispatch_id = uuid4().hex
                        s["state"] = "running"
                        s["active_dispatch"] = dispatch_id
                        s["dispatched_at"] = datetime.now(timezone.utc).isoformat()
                        self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(s), s["id"]))
                        self.db.commit()
                        return s, dispatch_id
                self.db.commit()
                return None, None
            except BaseException:
                self.db.rollback()
                raise

    def complete_parent_if_ready(self, parent_id):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=parent_id)
                if "id" not in t or t.get("plan_status") != "approved":
                    self.db.commit()
                    return False
                subs = self._get_subtasks_locked(parent_id)
                if not subs or not all(s["state"] == "merged" for s in subs):
                    self.db.commit()
                    return False
                t["plan_status"] = "completed"
                t["progress"] = 100
                t["state"] = "awaiting_user"
                t["done"] = f"全部 {len(subs)} 个子任务已完成并验收"
                t["next_step"] = ""
                t["active_dispatch"] = None
                self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), parent_id))
                self.db.commit()
                return True
            except BaseException:
                self.db.rollback()
                raise

    def pause_plan(self, parent_id, *, reason=""):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=parent_id)
                if "id" not in t:
                    raise KeyError(parent_id)
                if t.get("plan_status") == "approved":
                    t["plan_status"] = "paused"
                    if t["state"] == "running":
                        t["state"] = "paused"
                    if reason:
                        t["next_step"] = reason.strip()[:200]
                    self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), parent_id))
                self.db.commit()
                return t
            except BaseException:
                self.db.rollback()
                raise

    def abort_plan(self, parent_id, *, user_key):
        if user_key is not self._key:
            raise PermissionError("explicit user confirmation required")
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=parent_id)
                if "id" not in t:
                    raise KeyError(parent_id)
                cur_status = t.get("plan_status", "none")
                if cur_status in ("completed", "aborted"):
                    raise ValueError(f"cannot abort plan from {cur_status}")
                t["plan_status"] = "aborted"
                if t["state"] in ("running", "authorized"):
                    t["state"] = "paused"
                t["active_dispatch"] = None
                t["next_step"] = "计划已中止"
                self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), parent_id))
                for s in self._get_subtasks_locked(parent_id):
                    if s["state"] in ("pending", "authorized", "running"):
                        s["state"] = "paused"
                        s["active_dispatch"] = None
                        s["next_step"] = "父计划已中止"
                        self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(s), s["id"]))
                self.db.commit()
                return t
            except BaseException:
                self.db.rollback()
                raise

    def _check_subtask_dispatch_gate_locked(self, sub):
        parent_id = sub.get("parent_id")
        if not parent_id:
            return
        parent = self.resume(resume_id=parent_id)
        if "id" not in parent:
            raise ValueError("parent plan task not found")
        if parent.get("plan_status") != "approved":
            raise ValueError(f"cannot dispatch subtask while parent plan is {parent.get('plan_status', 'none')}")
        subs = self._get_subtasks_locked(parent_id)
        merged_ids = {s["id"] for s in subs if s["state"] == "merged"}
        for dep in sub.get("depends_on", []):
            if dep not in merged_ids:
                raise ValueError("subtask dependencies not yet merged")
        limit = self._effective_plan_limit(parent.get("plan"))
        active_count = sum(1 for s in subs if s["id"] != sub["id"] and s["state"] in ("authorized", "running"))
        if active_count >= limit:
            raise ValueError("parent plan max_concurrent limit reached")

    def change(self, task_id, actor, action, *, target=None, reason="", progress=None,
               done="", next_step="", user_key=None, dispatch_id=None, evidence=None, merge_audit=None):
        """Serialize transitions. Authorization is modeled by the trusted offline driver."""
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                t = self.resume(resume_id=task_id)
                if "id" not in t:
                    raise KeyError(task_id)
                # Recovery is a user-only transition when the coordinator cannot act.
                if action == "recover":
                    if user_key is not self._key or t["coordinator"] in self.members:
                        raise PermissionError("recovery requires unavailable owner and user confirmation")
                    actor = t["coordinator"]
                    if t["state"] in ("running", "awaiting_user"):
                        t["state"] = "paused"
                    t["active_dispatch"] = None
                    action = "handoff"
                elif action in ("archive", "unarchive"):
                    if user_key is not self._key:
                        raise PermissionError("explicit user confirmation required")
                elif actor not in self.members or actor != t["coordinator"]:
                    raise PermissionError("current coordinator required")
                if action in ("authorize", "review", "merge") and user_key is not self._key:
                    raise PermissionError("explicit user confirmation required")
                state = t["state"]
                if action == "handoff" and state in ("pending", "paused", "authorized"):
                    reason = reason.strip()
                    if target not in self.members or actor == target or not 0 < len(reason) <= 160 or "\x00" in reason:
                        raise ValueError("invalid handoff")
                    t["coordinator_history"].append({"from": actor, "to": target, "reason": reason,
                                                    "time": datetime.now(timezone.utc).isoformat()})
                    t.update(coordinator=target, state="pending", active_dispatch=None)
                elif action == "review" and state in ("pending","paused","authorized") and t["progress"] == 100:
                    t["state"] = "awaiting_user"
                elif action == "authorize" and state in ("pending", "paused") and t["progress"] < 100:
                    if t.get("parent_id"):
                        self._check_subtask_dispatch_gate_locked(t)
                    t["state"] = "authorized"
                elif action == "start" and state == "authorized" and t["progress"] < 100:
                    if t.get("parent_id"):
                        self._check_subtask_dispatch_gate_locked(t)
                    t["state"] = "running"
                    t["active_dispatch"] = dispatch_id
                    t["dispatched_at"] = datetime.now(timezone.utc).isoformat()
                elif action in ("pause", "deliver") and state == "running":
                    if type(progress) is not int or not t["progress"] <= progress <= 100 or not done.strip():
                        raise ValueError("invalid checkpoint")
                    if (action == "deliver") != (progress == 100) or (action == "pause" and not next_step.strip()):
                        raise ValueError("invalid next step")
                    t["checkpoints"].append(dict(actor=actor, progress=progress, done=done, next_step=next_step))
                    t.update(progress=progress, done=done, next_step=next_step, active_dispatch=None,
                             state="paused" if action == "pause" else "awaiting_user")
                    if evidence is not None:
                        t["evidence"] = evidence
                elif action == "merge" and state == "awaiting_user":
                    t["state"] = "merged"
                    if merge_audit is not None:
                        t["merge_audit"] = merge_audit
                elif action == "archive" and state == "merged" and not t.get("archived"):
                    t["archived"] = True
                elif action == "unarchive" and t.get("archived"):
                    t["archived"] = False
                else:
                    raise ValueError(f"cannot {action} from {state}")
                self.db.execute("UPDATE relay_tasks SET body=? WHERE id=?", (json.dumps(t), task_id))
                self.db.commit()
                return t
            except BaseException:
                self.db.rollback()
                raise

