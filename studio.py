"""Synapse Studio desktop browser host. Run in one local process."""
import argparse
from discovery import discover
import json
import queue
import secrets
import select
import socket
import sys
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from adapters import CLI
from audit import compact_station_ledger, export_audit_bundle, station_health_check
from scheduler import DagDispatcher
from station import Station, Agent, PROFILES, write_json, read
import stream_ledger
from workflows import assert_workflow_target_eligible, list_workflows, render_workflow_plan

_MODULE_DIR = Path(__file__).resolve().parent
HERE = _MODULE_DIR if (_MODULE_DIR / "index.html").is_file() else (Path(sys.prefix) / "share" / "synapse-studio")


class EventBus:
    MAX_SUBSCRIBERS = 32
    QUEUE_MAXSIZE = 64

    def __init__(self):
        self._lock = threading.Lock()
        self._subs = set()
        self._closed = False

    def subscribe(self):
        with self._lock:
            if self._closed or len(self._subs) >= self.MAX_SUBSCRIBERS:
                return None
            q = queue.Queue(maxsize=self.QUEUE_MAXSIZE)
            self._subs.add(q)
            return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def publish(self, event):
        with self._lock:
            if self._closed:
                return
            for q in list(self._subs):
                try:
                    q.put_nowait(event)
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(event)
                    except queue.Full:
                        pass

    def close(self):
        with self._lock:
            self._closed = True
            for q in list(self._subs):
                while True:
                    try:
                        q.put_nowait(None)
                        break
                    except queue.Full:
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            break
            self._subs.clear()


class Studio:
    def __init__(self, home):
        self.home = Path(home).resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.history = self.home / "recent.private.json"
        self.warning = ""
        self.ids = {}
        try:
            records = read(self.history) if self.history.exists() else []
            for item in records:
                if isinstance(item, str):
                    self.ids[item] = None
                else:
                    path = Path(item["path"])
                    if not path.is_absolute():
                        if path.anchor or ".." in path.parts:
                            continue
                        path = self.home / path
                    self.ids[str(path)] = item["id"]
        except (OSError, ValueError, KeyError, TypeError):
            self.warning = "最近列表不可读，请手动打开工作站"
        self.recent = list(self.ids)
        self.key = object()
        self.s = self.tmp = None
        self.dag = None
        self.version = 0
        self.quit = False
        self._lock = threading.RLock()
        self._async_dispatches = {}
        self._live_workers = {}
        self.events = EventBus()
        self._db_data_version = None

    def _attention_count(self):
        with self._lock:
            if not self.s or self.s.registry.closed:
                return 0
            try:
                rows = self.s.relay.db.execute("SELECT body FROM relay_tasks").fetchall()
            except Exception:
                return 0
            cnt = 0
            for (body,) in rows:
                try:
                    t = json.loads(body)
                except (ValueError, TypeError):
                    continue
                if isinstance(t, dict) and not t.get("archived") and (
                    t.get("state") == "awaiting_user" or t.get("plan_status") == "converged"
                ):
                    cnt += 1
            return cnt

    def sse_snapshot(self):
        with self._lock:
            return {
                "type": "connected",
                "version": self.version,
                "attention": self._attention_count(),
            }

    def _bump_version(self, reason="change", task_id=""):
        with self._lock:
            self.version += 1
            ver = self.version
            att = self._attention_count()
        self.events.publish({
            "type": "state_changed",
            "version": ver,
            "reason": reason,
            "task_id": task_id,
            "attention": att,
        })

    def check_external_changes(self):
        with self._lock:
            if not self.s or self.s.registry.closed:
                return False
            try:
                dv = self.s.relay.db.execute("PRAGMA data_version").fetchone()[0]
            except Exception:
                return False
            if self._db_data_version is None:
                self._db_data_version = dv
                return False
            if dv != self._db_data_version:
                self._db_data_version = dv
                self._bump_version(reason="external")
                return True
            return False

    def _close_station(self):
        if self.dag is not None:
            self.dag.close()
            self.dag = None
        workers = list(self._live_workers.values())
        for w in workers:
            w["cancel"].set()
        for w in workers:
            w["thread"].join(1.5)
        self._async_dispatches.clear()
        self._live_workers.clear()
        self._db_data_version = None
        if self.s:
            self.s.close()
            self.s = None
        if self.tmp:
            self.tmp.cleanup()
            self.tmp = None

    def close(self):
        self.events.close()
        self._close_station()

    def switch(self, action, d):
        tmp = None
        if action == 'demo':
            tmp = tempfile.TemporaryDirectory()
            root = Station.create(Path(tmp.name)/"体验工坊", PROFILES/"personal.example.json")
        else:
            path = d["path"].strip()
            if not path or not Path(path).is_absolute():
                raise ValueError("请输入完整工作站路径")
            root = Path(path)
            if root.is_symlink() or getattr(root, "is_junction", lambda: False)():
                raise ValueError("请选择实际工作站目录")
            root = root.resolve()
            if self.tmp and root.is_relative_to(Path(self.tmp.name).resolve()):
                raise ValueError("请在体验目录之外选择持久工作站")
            if self.s and root == self.s.root:
                raise ValueError("已打开该工作站")
            if action == 'create':
                profile = d["profile"]
                if profile not in ("minimal","personal","office","import"):
                    raise ValueError("未知模板")
                source = Path(d["source"]) if profile == "import" else PROFILES/(profile+".example.json")
                Station.create(root,source)
            if action == 'restore':
                Station.restore(d["source"],root)
        expected = None
        if action == "recent":
            expected = self.ids.get(str(root))
            if not expected or not root.is_dir():
                raise ValueError("旧记录或路径失效，请通过打开已有工作站重新定位")
        station = Station(root,self.key,expected_id=expected)
        try:
            if tmp:
                r = station.relay
                for title,agent,n in [("整理首页交互反馈","开发者",60),("复核发布说明","复核员",100),("绘制导航图标","设计师",0)]:
                    i = r.submit(agent,"示例项目",title)["id"]
                    if n:
                        r.change(i,agent,"authorize",user_key=self.key)
                        r.change(i,agent,"start")
                        r.change(i,agent,"deliver" if n==100 else "pause",progress=n,
                                 done="完成首轮检查",next_step="" if n==100 else "核对窄屏布局")
            else:
                recent = [str(root)] + [p for p in self.recent if p != str(root)]
                self.ids[str(root)] = station.registry.identity
                rows = []
                for entry in recent[:12]:
                    path = Path(entry)
                    if path.is_relative_to(self.home):
                        path = path.relative_to(self.home)
                    rows.append({"path":str(path), "id":self.ids[entry]})
                try:
                    write_json(self.history,rows)
                    self.warning = ""
                except OSError:
                    self.warning = "工作站已切换，但最近列表无法写入"
                self.recent = recent[:12]
        except Exception:
            station.close()
            raise
        self._close_station()
        self.s, self.tmp = station, tmp
        try:
            self._db_data_version = station.relay.db.execute("PRAGMA data_version").fetchone()[0]
        except Exception:
            self._db_data_version = None
        self.dag = DagDispatcher(
            station, self.key, lock=self._lock, on_change=self._bump_version,
            is_task_live=self._is_live_worker,
        )

    def _is_live_worker(self, task_id):
        live = self._live_workers.get(task_id)
        return bool(live is not None and live["thread"].is_alive())

    def state(self):
        with self._lock:
            data = dict(warning=self.warning, version=self.version, recent=self.recent, home=str(self.home),
                        demo=bool(self.tmp), profiles=["minimal","personal","office"],
                        workflows=list_workflows())
            if self.s:
                s = self.s
                tasks = [json.loads(row[0]) for row in s.relay.db.execute(
                    "SELECT body FROM relay_tasks ORDER BY rowid DESC")]
                data.update(root=str(s.root),identity=s.registry.identity,tasks=tasks,
                            agents=s.registry.profile()["agents"],
                            async_tasks=sorted(self._async_dispatches),
                            exiting_tasks=sorted(
                                tid for tid, w in self._live_workers.items()
                                if w["thread"].is_alive() and tid not in self._async_dispatches
                            ),
                            dag_active=(self.dag.active_parents() if self.dag else []))
            return data

    def _clear_async(self, task_id, dispatch_id):
        if self._async_dispatches.get(task_id) == dispatch_id:
            self._async_dispatches.pop(task_id, None)

    def _cancel_worker(self, task_id):
        self._async_dispatches.pop(task_id, None)
        live = self._live_workers.get(task_id)
        if live is not None:
            live["cancel"].set()

    def _dispatch_cli_async(self, station, task_id, actor, adapter):
        with self._lock:
            live = self._live_workers.get(task_id)
            if live is not None and live["thread"].is_alive():
                live["cancel"].set()
                raise ValueError("该任务的上一次后台 CLI 进程尚未退出，请等待旧进程退出后再重新派发")
            if self.dag is not None and self.dag.is_subtask_live(task_id):
                raise ValueError("该子任务正在 DAG 调度线程中运行，请勿重复派发")
            live_token = station.dispatcher.acquire_live(task_id)
            try:
                adapter, task, dispatch_id, envelope = station.dispatcher.prepare_dispatch(
                    task_id, actor, user_key=self.key, live_token=live_token
                )
            except Exception:
                station.dispatcher.release_live(task_id, live_token)
                raise
            cancel_event = threading.Event()
            self._async_dispatches[task_id] = dispatch_id
            worker_rec = {"dispatch_id": dispatch_id, "cancel": cancel_event, "thread": None}

            def worker():
                try:
                    try:
                        res = adapter.send(envelope, cancel_event=cancel_event)
                    except Exception as exc:
                        with self._lock:
                            self._clear_async(task_id, dispatch_id)
                            if self.s is not station or station.registry.closed or cancel_event.is_set():
                                return
                            try:
                                cur = station.relay.resume(resume_id=task_id)
                                if cur.get("state") == "running" and cur.get("active_dispatch") == dispatch_id:
                                    station.relay.change(
                                        task_id, actor, "pause",
                                        progress=cur["progress"],
                                        done=f"CLI 派发异常：{exc}",
                                        next_step="核对外部 CLI 状态后再重新授权",
                                    )
                                    self._bump_version(reason="async_error", task_id=task_id)
                            except Exception:
                                pass
                        return
                    with self._lock:
                        self._clear_async(task_id, dispatch_id)
                        if self.s is not station or station.registry.closed or cancel_event.is_set():
                            return
                        try:
                            cur = station.relay.resume(resume_id=task_id)
                            if cur.get("state") != "running" or cur.get("active_dispatch") != dispatch_id:
                                return
                            station.dispatcher.finalize_dispatch(
                                task_id, actor, cur, dispatch_id, res, user_key=self.key
                            )
                            self._bump_version(reason="async_done", task_id=task_id)
                        except Exception:
                            pass
                finally:
                    station.dispatcher.release_live(task_id, live_token)
                    with self._lock:
                        if self._live_workers.get(task_id) is worker_rec:
                            self._live_workers.pop(task_id, None)

            thread = threading.Thread(target=worker, daemon=True)
            worker_rec["thread"] = thread
            self._live_workers[task_id] = worker_rec
            try:
                thread.start()
            except Exception as exc:
                station.dispatcher.release_live(task_id, live_token)
                self._clear_async(task_id, dispatch_id)
                if self._live_workers.get(task_id) is worker_rec:
                    self._live_workers.pop(task_id, None)
                try:
                    station.relay.change(
                        task_id, actor, "pause",
                        progress=task["progress"],
                        done=f"后台线程启动失败：{exc}",
                        next_step="核对适配器回执后再授权",
                    )
                except Exception:
                    pass
                raise
        return dict(
            status="dispatched_async",
            adapter="cli",
            dispatch_id=dispatch_id,
            text=f"已提交后台 CLI（dispatch_id={dispatch_id}），完成后自动回收",
        )

    def run(self,d):
        action = d["action"]
        if action == "scan":
            with self._lock:
                if d["version"] != self.version:
                    raise ValueError("工作站已变化，请刷新页面后重试")
            return {"report":discover()}
        with self._lock:
            if action == "view":
                return self.state()
            if d["version"] != self.version:
                raise ValueError("工作站已变化，请刷新页面后重试")
            result = {}
            if action == "quit":
                self.quit = True
                self.events.close()
            elif action in ("create","open","recent","restore","demo"):
                self.switch(action,d)
            else:
                s = self.s
                reg,r = s.registry,s.relay
                if action in ("export","backup"):
                    result["output"] = str(getattr(s,action)())
                elif action == "health":
                    return dict(self.state(), health=station_health_check(s))
                elif action == "audit_export":
                    res = export_audit_bundle(
                        s,
                        fmt=d.get("format", "markdown"),
                        task_id=d.get("id") or None,
                        include_archived=bool(d.get("include_archived", True)),
                    )
                    return dict(self.state(), output=res["path"], audit_export=res)
                elif action == "compact":
                    if self.dag is not None and self.dag.active_parents():
                        raise ValueError("请先暂停或完成正在自动派工的 DAG 计划，再压缩账本")
                    if any(w["thread"].is_alive() for w in self._live_workers.values()):
                        raise ValueError("请等待后台 CLI 进程退出后再压缩账本")
                    result["compact"] = compact_station_ledger(s, user_key=self.key)
                elif action == "add":
                    reg.add(Agent(d["name"].strip(),d["adapter"],d["roles"],d["capabilities"]))
                elif action == "edit":
                    if any(t["coordinator"] == d["name"] and t["state"] in ("authorized","running")
                           for t in self.state()["tasks"]) and reg._items[d["name"]].adapter != d["adapter"]:
                        raise ValueError("先暂停任务，再更换适配器")
                    reg.edit(Agent(d["name"],d["adapter"],d["roles"],d["capabilities"],d["state"]))
                elif action == "remove":
                    reg.remove(d["name"])
                elif action == "submit":
                    task = r.submit(d["actor"],d["project"],d["title"])
                    if "id" not in task:
                        result["candidates"] = task["candidates"]
                    else:
                        result["selected"] = task["id"]
                else:
                    i = d["id"]
                    task = r.resume(resume_id=i)
                    actor = task["coordinator"]
                    result["selected"] = i
                    if action == "dispatch":
                        adapter = s.dispatcher.resolve(actor)
                        if isinstance(adapter, CLI) and adapter.runner is not None:
                            result["receipt"] = self._dispatch_cli_async(s, i, actor, adapter)
                        else:
                            try:
                                result["receipt"] = s.dispatcher.dispatch(i,actor,user_key=self.key)
                            except Exception:
                                if r.resume(resume_id=i).get("state") != task["state"]:
                                    self._bump_version(reason="dispatch_error", task_id=i)
                                raise
                    elif action == "collect":
                        collected = s.dispatcher.collect(
                            i, actor, d.get("result"), result_path=d.get("result_path"), user_key=self.key)
                        result["receipt"] = collected["receipt"]
                    elif action == "merge":
                        _, check = s.merge(
                            i, actor, user_key=self.key,
                            override_reason=d.get("override_reason", ""),
                            require_evidence=bool(d.get("require_evidence", False)),
                        )
                        if self.dag is not None:
                            self.dag.on_subtask_merged(i)
                        result["evidence_check"] = check
                    elif action == "discuss":
                        entry = d.get("entry") or {
                            "round": d.get("round", len(task.get("discussion", [])) + 1),
                            "actor": d.get("actor", actor),
                            "stance": d.get("stance", "propose"),
                            "content": d.get("content", ""),
                            "proposed_plan": d.get("proposed_plan"),
                        }
                        r.append_discussion(i, entry)
                    elif action == "set_plan":
                        r.set_plan(i, d["plan"])
                    elif action == "apply_workflow":
                        assert_workflow_target_eligible(task)
                        raw_goal = d.get("goal")
                        goal = task["title"] if (raw_goal is None or (isinstance(raw_goal, str) and not raw_goal.strip())) else raw_goal
                        plan = render_workflow_plan(
                            d.get("template"),
                            goal=goal,
                            role_map=d.get("role_map"),
                            active_members=set(reg.candidates()),
                            max_concurrent=d.get("max_concurrent"),
                        )
                        r.set_plan(i, plan)
                    elif action == "approve_plan":
                        _, subs = r.approve_plan(
                            i, user_key=self.key, expected_sha256=d.get("expected_sha256")
                        )
                        if self.dag is not None:
                            self.dag.start_parent(i)
                        result["subtasks"] = subs
                    elif action == "pause_plan":
                        reason = d.get("reason", "人工暂停计划")
                        if self.dag is not None:
                            self.dag.pause_parent(i, reason=reason)
                        else:
                            r.pause_plan(i, reason=reason)
                    elif action == "abort_plan":
                        if self.dag is not None:
                            self.dag.abort_parent(i)
                        else:
                            r.abort_plan(i, user_key=self.key)
                    elif action in ("authorize","review","pause","deliver","handoff","recover","archive","unarchive"):
                        r.change(i,actor,action,user_key=self.key,**{k:d[k] for k in
                                 ("reason","target","progress","done","next_step") if k in d})
                        if action in ("pause","deliver","handoff","recover"):
                            self._cancel_worker(i)
                    elif action == "stream_events":
                        tid = str(d.get("id") or "").strip()
                        sdir = stream_ledger.stream_dir_for_station(self.s.root)
                        raw_stream = stream_ledger.read_events(sdir, tid, limit=int(d.get("limit") or 200))
                        tasks_all = [json.loads(row[0]) for row in r.db.execute("SELECT body FROM relay_tasks")]
                        hit = next((t for t in tasks_all if t.get("id") == tid), None)
                        merged = stream_ledger.merge_projection_and_stream(hit, raw_stream)
                        return dict(self.state(), stream=merged)
                    elif action == "stream_post":
                        tid = str(d.get("id") or "").strip()
                        tasks_all = [json.loads(row[0]) for row in r.db.execute("SELECT body FROM relay_tasks")]
                        hit = next((t for t in tasks_all if t.get("id") == tid), None)
                        if hit is None:
                            raise ValueError("任务不存在，拒绝写入讨论流")
                        text = str(d.get("text") or "").strip()
                        if not text or len(text) > 4000:
                            raise ValueError("消息内容需为 1-4000 字符")
                        sdir = stream_ledger.stream_dir_for_station(self.s.root)
                        # Server pins agent to 'human'; never trust caller-claimed identity
                        ev = stream_ledger.append_event(
                            sdir,
                            task_id=tid,
                            agent="human",
                            kind="message",
                            status="done",
                            title=text.splitlines()[0][:80],
                            summary=text,
                            trace={"source": "studio_ui"},
                        )
                        result["stream"] = stream_ledger.merge_projection_and_stream(hit, stream_ledger.read_events(sdir, tid))
                        result["stream_event"] = ev
                    elif action == "stream_approve":
                        tid = str(d.get("id") or "").strip()
                        tasks_all = [json.loads(row[0]) for row in r.db.execute("SELECT body FROM relay_tasks")]
                        hit = next((t for t in tasks_all if t.get("id") == tid), None)
                        if hit is None:
                            raise ValueError("任务不存在，拒绝写入复核标注")
                        decision = str(d.get("decision") or "").strip().lower()
                        if decision not in ("approved", "rejected", "waiting_approval"):
                            raise ValueError("无效审批决策")
                        note = str(d.get("note") or "").strip()
                        sdir = stream_ledger.stream_dir_for_station(self.s.root)
                        st_map = {"approved": "done", "rejected": "failed", "waiting_approval": "waiting_approval"}
                        g_map = {"approved": "PASS", "rejected": "FAIL", "waiting_approval": "PENDING"}
                        ev = stream_ledger.append_event(
                            sdir,
                            task_id=tid,
                            agent="human",
                            kind="gate",
                            status=st_map[decision],
                            title="人工复核标注：通过" if decision == "approved" else ("人工复核标注：驳回" if decision == "rejected" else "标记等待人工复核"),
                            summary=note or decision,
                            gate_result=g_map[decision],
                            trace={
                                "source": "studio_ui",
                                "decision": decision,
                                "advisory_only": True,
                                "authoritative_approval": False,
                            },
                        )
                        result["stream"] = stream_ledger.merge_projection_and_stream(hit, stream_ledger.read_events(sdir, tid))
                        result["stream_event"] = ev
                    else:
                        raise ValueError("未知操作")
            self._bump_version(reason=action, task_id=str(result.get("selected", d.get("id", ""))))
            return dict(self.state(),**result)


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def send(self,raw,mime,status=200):
        self.send_response(status)
        self.send_header("Content-Type",mime)
        self.send_header("Cache-Control","no-store")
        self.send_header("Content-Security-Policy","default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Content-Length",str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _peer_disconnected(self) -> bool:
        sock = getattr(self, "connection", None)
        if sock is None:
            return True
        if not hasattr(sock, "fileno"):
            return False
        try:
            if sock.fileno() < 0:
                return True
            r, _, x = select.select([sock], [], [sock], 0)
            if x:
                return True
            if r:
                data = sock.recv(1, socket.MSG_PEEK)
                if not data:
                    return True
        except (BlockingIOError, InterruptedError, TimeoutError):
            return False
        except (OSError, ValueError):
            return True
        return False

    def _handle_sse(self, parsed):
        self.close_connection = True
        if self.headers.get("Host") != self.server.address:
            return self.send_error(403)
        qs = parse_qs(parsed.query)
        tok = (qs.get("session") or [""])[0] or (self.headers.get("X-Session") or "")
        if not tok or not secrets.compare_digest(tok.encode("utf-8"), self.server.token.encode("utf-8")):
            return self.send_error(403)
        app = self.server.app
        q = app.events.subscribe()
        if q is None:
            return self.send_error(503, "Too many event streams")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            init_ev = app.sse_snapshot()
            self.wfile.write(f"event: connected\ndata: {json.dumps(init_ev)}\n\n".encode("utf-8"))
            self.wfile.flush()
            idle_ticks = 0
            while not app.quit:
                try:
                    ev = q.get(timeout=0.5)
                except queue.Empty:
                    if self._peer_disconnected():
                        break
                    idle_ticks += 1
                    if idle_ticks % 4 == 0:
                        app.check_external_changes()
                    if idle_ticks >= 40:
                        idle_ticks = 0
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    continue
                if ev is None:
                    break
                idle_ticks = 0
                ev_type = ev.get("type", "message")
                self.wfile.write(f"event: {ev_type}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            pass
        finally:
            app.events.unsubscribe(q)

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == "/api/events":
            return self._handle_sse(parsed)
        files = {"/discover.js":("discover.js","text/javascript"),"/":("index.html","text/html; charset=utf-8"),"/logo.svg":("logo.svg","image/svg+xml"),
                 "/studio.css":("studio.css","text/css"),"/studio.js":("studio.js","text/javascript")}
        if parsed.path not in files or self.headers.get("Host") != self.server.address:
            return self.send_error(404)
        file,mime = files[parsed.path]
        self.send((HERE/file).read_bytes(),mime)

    def do_POST(self):
        if (self.path != "/api" or self.headers.get("Host") != self.server.address or
            self.headers.get("Origin") != "http://"+self.server.address or
            self.headers.get("X-Session") != self.server.token):
            return self.send_error(403)
        app = self.server.app
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length < 131072:
                raise ValueError("请求过大")
            result = app.run(json.loads(self.rfile.read(length)))
        except Exception as exc:
            result = dict(app.state(),error=str(exc))
        self.send(json.dumps(result).encode(),"application/json")


class Server(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def get_request(self):
        sock,addr = super().get_request()
        sock.settimeout(2)
        return sock,addr


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--home",type=Path,default=Path.home()/"Synapse Studio")
    p.add_argument("--headless",action="store_true")
    args = p.parse_args(argv)
    with Server(("127.0.0.1",0), Handler) as server:
        server.app = Studio(args.home)
        server.token = secrets.token_urlsafe(32)
        server.address = "127.0.0.1:"+str(server.server_port)
        url = "http://"+server.address+"/#"+server.token
        print(url,flush=True)
        if not args.headless:
            webbrowser.open(url)
        try:
            server.timeout = 0.25
            while not server.app.quit:
                server.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            server.app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

