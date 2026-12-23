"""Bounded concurrent DAG scheduler for approved Synapse Studio subtask plans."""
import threading

from adapters import CLI, Mock, SubprocessRunner, normalize_result


class DagDispatcher:
    def __init__(self, station, user_key, *, max_concurrent=2, lock=None, on_change=None, is_task_live=None):
        self.station = station
        self.user_key = user_key
        self.max_concurrent = max(1, min(int(max_concurrent), 4))
        self._lock = lock or threading.RLock()
        self._on_change = on_change
        self._is_task_live = is_task_live
        self._parents = {}

    def _notify(self):
        if self._on_change:
            try:
                self._on_change()
            except Exception:
                pass

    def is_subtask_live(self, task_id: str) -> bool:
        with self._lock:
            for rec in self._parents.values():
                th = rec["workers"].get(task_id)
                if th is not None and th.is_alive():
                    return True
            return False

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
            old = self._parents.get(parent_id)
            if old is not None and any(t.is_alive() for t in old["workers"].values()):
                raise ValueError("该计划仍有旧子任务线程未退出，请等待退出后再启动")
            subs = self.station.relay.get_subtasks(parent_id)
            for sub in subs:
                if (self._is_task_live is not None and self._is_task_live(sub["id"])) or self.station.dispatcher.is_task_live(sub["id"]):
                    raise ValueError("该计划仍有后台子任务线程未退出，请等待退出后再启动")
            # Reclaim any orphaned running CLI/Mock subtasks and late-paused subtasks before scheduling
            reclaim_ids = []
            for sub in subs:
                if sub["progress"] >= 100:
                    continue
                if sub["state"] == "paused":
                    reclaim_ids.append(sub["id"])
                elif sub["state"] == "running":
                    try:
                        ad = self.station.dispatcher.resolve(sub["coordinator"])
                    except Exception:
                        ad = None
                    if ad is None or isinstance(ad, (CLI, Mock)):
                        reclaim_ids.append(sub["id"])
            if reclaim_ids:
                self.station.relay.reset_orphaned_subtasks(
                    parent_id, reclaim_ids, user_key=self.user_key, include_paused=True
                )
            rec = {"cancel": threading.Event(), "paused": threading.Event(), "workers": {}}
            self._parents[parent_id] = rec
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
        try:
            plan_limit = int(plan.get("max_concurrent", self.max_concurrent))
        except (TypeError, ValueError):
            plan_limit = self.max_concurrent
        limit = max(1, min(self.max_concurrent, plan_limit))

        # Prune dead worker refs and count both live threads and ledger-running subtasks (e.g. File/Manual awaiting collect)
        rec["workers"] = {sid: th for sid, th in rec["workers"].items() if th.is_alive()}
        subs = self.station.relay.get_subtasks(parent_id)
        in_flight = set(rec["workers"]) | {s["id"] for s in subs if s["state"] == "running"}

        while len(in_flight) < limit:
            sub, dispatch_id = self.station.relay.claim_next_ready_subtask(
                parent_id, user_key=self.user_key, max_concurrent=limit
            )
            if sub is None:
                break
            sub_id = sub["id"]
            try:
                live_token = self.station.dispatcher.acquire_live(sub_id)
            except Exception as exc:
                self._pause_subtask_if_running_locked(
                    sub_id, sub["coordinator"], dispatch_id,
                    f"子任务正在其他入口执行：{exc}", "等待旧执行退出后再恢复计划",
                )
                self._trip_breaker_locked(parent_id, f"子任务 {sub_id[:8]} 并发冲突：{exc}", rec)
                raise
            th = threading.Thread(
                target=self._run_subtask,
                args=(parent_id, sub_id, sub["coordinator"], dispatch_id, rec, live_token),
                daemon=True,
            )
            rec["workers"][sub_id] = th
            in_flight.add(sub_id)
            try:
                th.start()
            except Exception as exc:
                self.station.dispatcher.release_live(sub_id, live_token)
                rec["workers"].pop(sub_id, None)
                in_flight.discard(sub_id)
                try:
                    cur = self.station.relay.resume(resume_id=sub_id)
                    if cur.get("state") == "running" and cur.get("active_dispatch") == dispatch_id:
                        self.station.relay.change(
                            sub_id, sub["coordinator"], "pause",
                            progress=cur["progress"],
                            done=f"子任务线程启动失败：{exc}",
                            next_step="核对运行环境后再恢复计划",
                        )
                except Exception:
                    pass
                self._trip_breaker_locked(parent_id, f"子任务 {sub_id[:8]} 线程启动失败：{exc}", rec)
                raise
            self._notify()

    def on_subtask_merged(self, sub_id: str) -> None:
        with self._lock:
            if self.station.registry.closed:
                return
            sub = self.station.relay.resume(resume_id=sub_id)
            parent_id = sub.get("parent_id") if isinstance(sub, dict) else None
            if not parent_id:
                return
            parent = self.station.relay.resume(resume_id=parent_id)
            if parent.get("plan_status") != "approved":
                return
            if self.station.relay.complete_parent_if_ready(parent_id):
                self._notify()
                return
            rec = self._parents.get(parent_id)
            if rec is None:
                rec = {"cancel": threading.Event(), "paused": threading.Event(), "workers": {}}
                self._parents[parent_id] = rec
            if not rec["cancel"].is_set() and not rec["paused"].is_set():
                self._schedule_ready_locked(parent_id)
            self._notify()

    def _trip_breaker_locked(self, parent_id: str, reason: str, rec: dict) -> None:
        rec["paused"].set()
        if not self.station.registry.closed:
            try:
                self.station.relay.pause_plan(parent_id, reason=reason)
            except Exception:
                pass
        self._notify()

    def _pause_subtask_if_running_locked(self, sub_id: str, actor: str, dispatch_id: str, done: str, next_step: str) -> None:
        if self.station.registry.closed:
            return
        try:
            cur = self.station.relay.resume(resume_id=sub_id)
            if cur.get("state") == "running" and cur.get("active_dispatch") == dispatch_id:
                self.station.relay.change(
                    sub_id, actor, "pause",
                    progress=cur["progress"],
                    done=done,
                    next_step=next_step,
                )
        except Exception:
            pass

    def _try_failover_locked(
        self,
        sub_id: str,
        actor: str,
        reason: str,
        *,
        status: str | None = None,
        test_receipt: dict | None = None,
        expected_dispatch_id: str | None = None,
        parent_id: str | None = None,
        process_tree_terminated: bool | None = None,
    ) -> bool:
        pools = getattr(self.station, "fallback_pools", None) or {}
        if not pools or self.station.registry.closed:
            return False
        from context_pack import is_failover_eligible, select_fallback_agent
        if not is_failover_eligible(
            reason,
            status=status,
            test_receipt=test_receipt,
            process_tree_terminated=process_tree_terminated,
        ):
            return False
        if parent_id:
            parent = self.station.relay.resume(resume_id=parent_id)
            if parent.get("plan_status") != "approved":
                return False
        cur = self.station.relay.resume(resume_id=sub_id)
        if "id" not in cur or cur.get("state") != "running" or cur.get("coordinator") != actor:
            return False
        if expected_dispatch_id is not None and cur.get("active_dispatch") != expected_dispatch_id:
            return False
        history = cur.get("failover_history") or []
        tried = {actor}
        for item in history:
            if item.get("from"):
                tried.add(item["from"])
            if item.get("to"):
                tried.add(item["to"])
        original = history[0].get("from") if history else actor
        backup = select_fallback_agent(actor, tried, pools, self.station.registry, original_actor=original)
        if not backup:
            return False
        try:
            self.station.relay.record_failover(sub_id, actor, backup, reason, user_key=self.user_key)
            self._notify()
            return True
        except Exception:
            return False

    def _run_subtask(self, parent_id: str, sub_id: str, actor: str, dispatch_id: str, rec: dict, live_token=None) -> None:
        me = threading.current_thread()
        try:
            with self._lock:
                if rec["cancel"].is_set() or rec["paused"].is_set() or self.station.registry.closed:
                    self._pause_subtask_if_running_locked(sub_id, actor, dispatch_id, "父计划已暂停或中止，中断子任务", "恢复计划后继续")
                    return
                try:
                    adapter = self.station.dispatcher.resolve(actor)
                except Exception as exc:
                    self._pause_subtask_if_running_locked(sub_id, actor, dispatch_id, f"子任务成员不可用：{exc}", "启用成员或修改计划后再恢复")
                    self._trip_breaker_locked(parent_id, f"子任务 {sub_id[:8]} 成员不可用：{exc}", rec)
                    return
                envelope = self.station.dispatcher.enrich_envelope(
                    self.station.relay.resume(resume_id=sub_id).copy(),
                    dispatch_id=dispatch_id,
                )

            # Execute adapter OUTSIDE self._lock so UI & read-only CLI stay responsive
            try:
                if isinstance(adapter, CLI):
                    res = adapter.send(envelope, cancel_event=rec["cancel"])
                else:
                    res = adapter.send(envelope)
            except Exception as exc:
                with self._lock:
                    if rec["cancel"].is_set() or self.station.registry.closed:
                        self._pause_subtask_if_running_locked(sub_id, actor, dispatch_id, "父计划已中止，中断子任务", "如需执行请新建计划")
                        return
                    if self._try_failover_locked(
                        sub_id,
                        actor,
                        str(exc),
                        status="error",
                        expected_dispatch_id=dispatch_id,
                        parent_id=parent_id,
                    ):
                        return
                    self._pause_subtask_if_running_locked(sub_id, actor, dispatch_id, f"子任务派发异常：{exc}", "核对执行器状态后再恢复计划")
                    self._trip_breaker_locked(parent_id, f"子任务 {sub_id[:8]} 派发异常：{exc}", rec)
                return

            with self._lock:
                if rec["cancel"].is_set() or rec["paused"].is_set() or self.station.registry.closed:
                    self._pause_subtask_if_running_locked(sub_id, actor, dispatch_id, "父计划已暂停或中止，中断子任务", "恢复计划后继续")
                    return
                parent = self.station.relay.resume(resume_id=parent_id)
                if parent.get("plan_status") != "approved":
                    self._pause_subtask_if_running_locked(sub_id, actor, dispatch_id, "父计划非运行态，中断子任务", "恢复计划后继续")
                    return
                cur = self.station.relay.resume(resume_id=sub_id)
                if cur.get("state") != "running" or cur.get("active_dispatch") != dispatch_id:
                    return
                try:
                    if isinstance(res, dict) and "auto_result" in res:
                        norm = normalize_result(
                            res["auto_result"],
                            task=cur,
                            actor=actor,
                            require_dispatch_id=True,
                            allowed_roots=[self.station.root],
                        )
                        tree_ok = res.get("process_tree_terminated")
                        if (
                            isinstance(adapter, CLI)
                            and isinstance(adapter.runner, SubprocessRunner)
                            and res.get("status") == "timeout"
                            and tree_ok is not True
                        ):
                            tree_ok = False
                        if (
                            norm["outcome"] == "failed"
                            and self._try_failover_locked(
                                sub_id,
                                actor,
                                norm["done"],
                                status=res.get("status"),
                                test_receipt=norm.get("test_receipt"),
                                expected_dispatch_id=dispatch_id,
                                parent_id=parent_id,
                                process_tree_terminated=tree_ok,
                            )
                        ):
                            return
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
                        # File / Manual adapters wait for external collect + merge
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
            if live_token is not None:
                self.station.dispatcher.release_live(sub_id, live_token)
            with self._lock:
                if rec["workers"].get(sub_id) is me:
                    rec["workers"].pop(sub_id, None)
                if self._parents.get(parent_id) is rec and not rec["cancel"].is_set() and not rec["paused"].is_set():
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
                workers = [th for th in rec["workers"].values() if th.ident is not None]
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
                workers.extend(th for th in rec["workers"].values() if th.ident is not None)
            self._parents.clear()
        for th in workers:
            th.join(1.5)
