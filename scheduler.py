"""Bounded concurrent DAG scheduler for approved Synapse Studio subtask plans."""
import threading

from adapters import CLI, Mock


class DagDispatcher:
    def __init__(self, station, user_key, *, max_concurrent=2, lock=None, on_change=None):
        self.station = station
        self.user_key = user_key
        self.max_concurrent = max(1, min(int(max_concurrent), 4))
        self._lock = lock or threading.RLock()
        self._on_change = on_change
        self._parents = {}

    def _notify(self):
        if self._on_change:
            try:
                self._on_change()
            except Exception:
                pass

    def active_parents(self) -> list[str]:
        with self._lock:
            return sorted(
                pid for pid, rec in self._parents.items()
                if any(t.is_alive() for t in rec["workers"].values())
            )

    def start_parent(self, parent_id: str) -> None:
        with self._lock:
            parent = self.station.relay.resume(resume_id=parent_id)
            if "id" not in parent:
                raise KeyError(parent_id)
            if parent.get("plan_status") != "approved":
                raise ValueError("plan must be approved before starting DAG")
            rec = self._parents.get(parent_id)
            if rec is None:
                rec = {"cancel": threading.Event(), "paused": threading.Event(), "workers": {}}
                self._parents[parent_id] = rec
            else:
                rec["cancel"].clear()
                rec["paused"].clear()
            self._schedule_ready_locked(parent_id)

    def _schedule_ready_locked(self, parent_id: str) -> None:
        rec = self._parents.get(parent_id)
        if rec is None or rec["cancel"].is_set() or rec["paused"].is_set():
            return
        if self.station.registry.closed:
            return
        parent = self.station.relay.resume(resume_id=parent_id)
        if parent.get("plan_status") != "approved":
            return
        plan = parent.get("plan") or {}
        limit = min(self.max_concurrent, int(plan.get("max_concurrent", self.max_concurrent)))

        # Prune dead worker refs
        rec["workers"] = {sid: th for sid, th in rec["workers"].items() if th.is_alive()}
        while len(rec["workers"]) < limit:
            sub, dispatch_id = self.station.relay.claim_next_ready_subtask(parent_id, user_key=self.user_key)
            if sub is None:
                break
            sub_id = sub["id"]
            th = threading.Thread(
                target=self._run_subtask,
                args=(parent_id, sub_id, sub["coordinator"], dispatch_id, rec),
                daemon=True,
            )
            rec["workers"][sub_id] = th
            th.start()
            self._notify()

    def _trip_breaker_locked(self, parent_id: str, reason: str, rec: dict) -> None:
        rec["paused"].set()
        if not self.station.registry.closed:
            try:
                self.station.relay.pause_plan(parent_id, reason=reason)
            except Exception:
                pass
        self._notify()

    def _run_subtask(self, parent_id: str, sub_id: str, actor: str, dispatch_id: str, rec: dict) -> None:
        try:
            with self._lock:
                if rec["cancel"].is_set() or self.station.registry.closed:
                    return
                try:
                    adapter = self.station.dispatcher.resolve(actor)
                except Exception as exc:
                    try:
                        cur = self.station.relay.resume(resume_id=sub_id)
                        if cur.get("state") == "running" and cur.get("active_dispatch") == dispatch_id:
                            self.station.relay.change(
                                sub_id, actor, "pause",
                                progress=cur["progress"],
                                done=f"子任务成员不可用：{exc}",
                                next_step="启用成员或修改计划后再恢复",
                            )
                    except Exception:
                        pass
                    self._trip_breaker_locked(parent_id, f"子任务 {sub_id[:8]} 成员不可用：{exc}", rec)
                    return
                envelope = self.station.relay.resume(resume_id=sub_id).copy()
                envelope["dispatch_id"] = dispatch_id

            # Execute adapter OUTSIDE self._lock so UI & read-only CLI stay responsive
            try:
                if isinstance(adapter, CLI):
                    res = adapter.send(envelope, cancel_event=rec["cancel"])
                else:
                    res = adapter.send(envelope)
            except Exception as exc:
                with self._lock:
                    if rec["cancel"].is_set() or self.station.registry.closed:
                        return
                    try:
                        cur = self.station.relay.resume(resume_id=sub_id)
                        if cur.get("state") == "running" and cur.get("active_dispatch") == dispatch_id:
                            self.station.relay.change(
                                sub_id, actor, "pause",
                                progress=cur["progress"],
                                done=f"子任务派发异常：{exc}",
                                next_step="核对执行器状态后再恢复计划",
                            )
                    except Exception:
                        pass
                    self._trip_breaker_locked(parent_id, f"子任务 {sub_id[:8]} 派发异常：{exc}", rec)
                return

            with self._lock:
                if rec["cancel"].is_set() or self.station.registry.closed:
                    return
                parent = self.station.relay.resume(resume_id=parent_id)
                if parent.get("plan_status") == "aborted":
                    return
                cur = self.station.relay.resume(resume_id=sub_id)
                if cur.get("state") != "running" or cur.get("active_dispatch") != dispatch_id:
                    return
                try:
                    if isinstance(res, dict) and "auto_result" in res:
                        self.station.dispatcher.finalize_dispatch(
                            sub_id, actor, cur, dispatch_id, res, user_key=self.user_key
                        )
                    elif isinstance(adapter, Mock):
                        self.station.relay.change(
                            sub_id, actor, "deliver",
                            progress=100,
                            done=f"模拟子任务完成：{cur['title']}",
                            next_step="",
                        )
                    else:
                        # File / Manual adapters wait for external collect; do not auto-fail
                        self._notify()
                        return

                    after = self.station.relay.resume(resume_id=sub_id)
                    if after.get("state") == "awaiting_user":
                        self.station.merge(sub_id, actor, user_key=self.user_key)
                        self.station.relay.complete_parent_if_ready(parent_id)
                        self._notify()
                    else:
                        self._trip_breaker_locked(
                            parent_id,
                            f"子任务 {sub_id[:8]} 未通过自动验收：{after.get('done', '')}",
                            rec,
                        )
                except Exception as exc:
                    try:
                        cur2 = self.station.relay.resume(resume_id=sub_id)
                        if cur2.get("state") == "running":
                            self.station.relay.change(
                                sub_id, actor, "pause",
                                progress=cur2["progress"],
                                done=f"子任务校验失败：{exc}",
                                next_step="核对产物与测试回执后再恢复计划",
                            )
                    except Exception:
                        pass
                    self._trip_breaker_locked(parent_id, f"子任务 {sub_id[:8]} 校验失败：{exc}", rec)
        finally:
            with self._lock:
                rec["workers"].pop(sub_id, None)
                if not rec["cancel"].is_set() and not rec["paused"].is_set():
                    try:
                        self._schedule_ready_locked(parent_id)
                    except Exception:
                        pass

    def pause_parent(self, parent_id: str, reason: str = "人工暂停计划") -> None:
        with self._lock:
            rec = self._parents.get(parent_id)
            if rec is not None:
                rec["paused"].set()
            self.station.relay.pause_plan(parent_id, reason=reason)
            self._notify()

    def abort_parent(self, parent_id: str) -> None:
        with self._lock:
            rec = self._parents.get(parent_id)
            workers = []
            if rec is not None:
                rec["cancel"].set()
                rec["paused"].set()
                workers = list(rec["workers"].values())
            if not self.station.registry.closed:
                self.station.relay.abort_plan(parent_id, user_key=self.user_key)
            self._notify()
        for th in workers:
            th.join(1.5)

    def close(self) -> None:
        with self._lock:
            workers = []
            for rec in self._parents.values():
                rec["cancel"].set()
                rec["paused"].set()
                workers.extend(rec["workers"].values())
            self._parents.clear()
        for th in workers:
            th.join(1.5)
