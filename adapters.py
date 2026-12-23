"""Adapters receive a detached task snapshot only, never the ledger or user key."""
import ctypes
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from evidence import verify_artifacts, verify_test_receipt

MAX_RESULT_BYTES = 262144
MAX_CLI_TIMEOUT = 600
SHELL_META = set('&|><^%!"\r\n\x00')
BASE_ENV_KEYS = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH",
    "LANG", "LC_ALL", "LC_CTYPE", "PYTHONUTF8",
)


if os.name == "nt":
    _CREATE_SUSPENDED = 0x00000004
    _TH32CS_SNAPTHREAD = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ThreadID", ctypes.c_uint32),
            ("th32OwnerProcessID", ctypes.c_uint32),
            ("tpBasePri", ctypes.c_long),
            ("tpDeltaPri", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _JOBOBJECT_BASIC_PROCESS_ID_LIST(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", ctypes.c_uint32),
            ("NumberOfProcessIdsInList", ctypes.c_uint32),
            ("ProcessIdList", ctypes.c_size_t * 64),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    _kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    _kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    _kernel32.SetInformationJobObject.restype = ctypes.c_int
    _kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    _kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _kernel32.TerminateJobObject.restype = ctypes.c_int
    _kernel32.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p
    ]
    _kernel32.QueryInformationJobObject.restype = ctypes.c_int
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_int
    _kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    _kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    _kernel32.Thread32First.argtypes = [ctypes.c_void_p, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32First.restype = ctypes.c_int
    _kernel32.Thread32Next.argtypes = [ctypes.c_void_p, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32Next.restype = ctypes.c_int
    _kernel32.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    _kernel32.OpenThread.restype = ctypes.c_void_p
    _kernel32.ResumeThread.argtypes = [ctypes.c_void_p]
    _kernel32.ResumeThread.restype = ctypes.c_uint32

    def _resume_win_process_threads(pid: int) -> bool:
        snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        if not snap or snap == _INVALID_HANDLE_VALUE:
            return False
        resumed = 0
        try:
            te = _THREADENTRY32()
            te.dwSize = ctypes.sizeof(_THREADENTRY32)
            ok = bool(_kernel32.Thread32First(snap, ctypes.byref(te)))
            while ok:
                if te.th32OwnerProcessID == pid:
                    th = _kernel32.OpenThread(_THREAD_SUSPEND_RESUME, 0, te.th32ThreadID)
                    if th:
                        try:
                            prev = _kernel32.ResumeThread(th)
                            if prev != 0xFFFFFFFF and prev >= 1:
                                resumed += 1
                        finally:
                            _kernel32.CloseHandle(th)
                ok = bool(_kernel32.Thread32Next(snap, ctypes.byref(te)))
        finally:
            _kernel32.CloseHandle(snap)
        return resumed > 0

    class _WinJobGuard:
        """Windows Job Object guard ensuring complete descendant process-tree termination."""
        def __init__(self):
            self.handle = _kernel32.CreateJobObjectW(None, None)
            self.assigned = False
            if self.handle:
                info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not _kernel32.SetInformationJobObject(
                    self.handle,
                    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                ):
                    self.close()

        def assign(self, proc) -> bool:
            if not self.handle:
                return False
            ok = bool(_kernel32.AssignProcessToJobObject(self.handle, ctypes.c_void_p(int(proc._handle))))
            self.assigned = ok
            return ok

        def terminate_and_verify(self, proc, timeout: float = 2.0) -> bool:
            if not self.handle or not self.assigned:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=min(timeout, 2.0),
                        check=False,
                    )
                except Exception:
                    pass
                try:
                    proc.kill()
                except OSError:
                    pass
                return False
            term_ok = bool(_kernel32.TerminateJobObject(self.handle, 1))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                pid_list = _JOBOBJECT_BASIC_PROCESS_ID_LIST()
                q_ok = bool(_kernel32.QueryInformationJobObject(
                    self.handle,
                    _JOB_OBJECT_BASIC_PROCESS_ID_LIST,
                    ctypes.byref(pid_list),
                    ctypes.sizeof(pid_list),
                    None,
                ))
                if term_ok and q_ok and pid_list.NumberOfAssignedProcesses == 0 and proc.poll() is not None:
                    return True
                time.sleep(0.02)
            return False

        def close(self):
            if self.handle:
                try:
                    _kernel32.CloseHandle(self.handle)
                finally:
                    self.handle = None
                    self.assigned = False


def _terminate_posix_process_tree(proc, timeout: float = 2.0) -> bool:
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return proc.poll() is not None
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + (timeout * 0.5)
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            if proc.poll() is not None:
                return True
        except OSError:
            break
        time.sleep(0.02)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return proc.poll() is not None
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    deadline2 = time.monotonic() + (timeout * 0.5)
    while time.monotonic() < deadline2:
        proc.poll()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            if proc.poll() is not None:
                return True
        except OSError:
            return False
        time.sleep(0.02)
    return False


def normalize_result(raw, *, task, actor, require_dispatch_id=False, allowed_roots=None):
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError("result must be a JSON object")
    if "task_id" in raw and raw["task_id"] != task["id"]:
        raise ValueError("mismatched task_id")
    if "actor" in raw and raw["actor"] != actor:
        raise ValueError("mismatched actor")
    expected_dispatch = task.get("active_dispatch")
    given_dispatch = raw.get("dispatch_id")
    if expected_dispatch:
        if require_dispatch_id and not given_dispatch:
            raise ValueError("dispatch_id required")
        if given_dispatch is not None and given_dispatch != expected_dispatch:
            raise ValueError("stale or mismatched dispatch_id")
    outcome = raw.get("outcome")
    if outcome not in ("pause", "deliver", "failed"):
        raise ValueError("outcome must be pause, deliver, or failed")
    done = raw.get("done", "")
    next_step = raw.get("next_step", "")
    if not isinstance(done, str) or not isinstance(next_step, str):
        raise ValueError("done and next_step must be strings")
    done, next_step = done.strip(), next_step.strip()
    if "\x00" in done or "\x00" in next_step or len(done) > 4000 or len(next_step) > 1000:
        raise ValueError("invalid text field")
    if not done:
        raise ValueError("done summary required")
    cur = task["progress"]
    progress = raw.get("progress")
    if outcome == "deliver":
        progress = 100 if progress is None else progress
        if type(progress) is not int or progress != 100:
            raise ValueError("deliver requires progress=100")
        if next_step:
            raise ValueError("deliver must not have next_step")
    elif outcome == "pause":
        if type(progress) is not int or not cur <= progress < 100:
            raise ValueError("invalid pause progress")
        if not next_step:
            raise ValueError("pause requires next_step")
    else:  # failed
        progress = cur if progress is None else progress
        if type(progress) is not int or not cur <= progress < 100:
            raise ValueError("invalid failed progress")
        if not next_step:
            next_step = "核对失败原因后再决定是否重新授权"
    raw_paths, verified_artifacts = verify_artifacts(raw.get("artifacts", []), allowed_roots=allowed_roots)
    test_receipt = verify_test_receipt(
        raw.get("test_receipt"),
        allowed_roots=allowed_roots,
        dispatched_at=task.get("dispatched_at"),
        outcome=outcome,
    )
    return dict(
        task_id=task["id"],
        dispatch_id=expected_dispatch,
        actor=actor,
        outcome=outcome,
        progress=progress,
        done=done,
        next_step=next_step,
        artifacts=raw_paths,
        verified_artifacts=verified_artifacts,
        test_receipt=test_receipt,
    )


def _validate_cli_entry(spec):
    if not isinstance(spec, dict):
        raise ValueError("CLI allowlist entry must be an object")
    argv = spec.get("argv")
    if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x or "\x00" in x for x in argv):
        raise ValueError("CLI allowlist argv must be a non-empty list of strings")
    exe = argv[0]
    if exe.startswith("\\\\") or not Path(exe).is_absolute() or not Path(exe).is_file():
        raise ValueError("CLI executable must be an existing local absolute file")
    if exe.lower().endswith((".cmd", ".bat")) and any(SHELL_META.intersection(arg) for arg in argv):
        raise ValueError("shell metacharacters are forbidden in .cmd/.bat allowlist args")
    timeout = spec.get("timeout", 60)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= MAX_CLI_TIMEOUT:
        raise ValueError("CLI timeout must be between 0 and 600 seconds")
    cwd = spec.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str) or cwd.startswith("\\\\") or ".." in Path(cwd).parts or not Path(cwd).is_dir():
            raise ValueError("CLI cwd must be an existing local directory")
    env_pass = spec.get("env_passthrough", [])
    if not isinstance(env_pass, list) or any(not isinstance(k, str) or not k.strip() for k in env_pass):
        raise ValueError("CLI env_passthrough must be a list of environment variable names")
    return dict(argv=list(argv), timeout=float(timeout), cwd=cwd, env_passthrough=list(env_pass))


class SubprocessRunner:
    """Controlled external CLI runner: explicit per-agent allowlist, shell=False, minimal env, stdin JSON, timeout abort."""
    def __init__(self, allowlist):
        if not isinstance(allowlist, dict) or not allowlist:
            raise ValueError("non-empty CLI allowlist required")
        self.allowlist = {}
        for name, spec in allowlist.items():
            if not isinstance(name, str) or not name.strip() or name.strip() == "*":
                raise ValueError("CLI allowlist requires explicit agent names")
            self.allowlist[name] = _validate_cli_entry(spec)

    def _build_env(self, entry, envelope):
        env = {k: os.environ[k] for k in (*BASE_ENV_KEYS, *entry.get("env_passthrough", ())) if k in os.environ}
        env["SYNAPSE_TASK_ID"] = str(envelope.get("id", ""))
        env["SYNAPSE_DISPATCH_ID"] = str(envelope.get("dispatch_id", ""))
        return env

    def __call__(self, payload_json, *, cancel_event=None):
        envelope = json.loads(payload_json)
        actor = envelope.get("coordinator")
        if actor not in self.allowlist:
            raise PermissionError(f"CLI command not allowlisted for {actor}")
        entry = self.allowlist[actor]
        env = self._build_env(entry, envelope)
        popen_kwargs = dict(
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            cwd=entry["cwd"],
            env=env,
            encoding="utf-8",
            errors="replace",
        )
        win_job = None
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | _CREATE_SUSPENDED
            win_job = _WinJobGuard()
            if not win_job.handle:
                return dict(
                    status="failed",
                    process_tree_terminated=False,
                    auto_result=dict(
                        task_id=envelope.get("id"),
                        dispatch_id=envelope.get("dispatch_id"),
                        actor=actor,
                        outcome="failed",
                        done="无法创建 Windows Job Object 进程隔离容器，已拒绝启动子进程",
                        next_step="核对本机运行环境后再决定是否重新授权",
                    ),
                )
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(entry["argv"], **popen_kwargs)
        try:
            if win_job is not None:
                if not win_job.assign(proc):
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except OSError:
                                pass
                    return dict(
                        status="failed",
                        process_tree_terminated=False,
                        auto_result=dict(
                            task_id=envelope.get("id"),
                            dispatch_id=envelope.get("dispatch_id"),
                            actor=actor,
                            outcome="failed",
                            done="无法将挂起子进程原子绑定到 Windows Job Object，已中止启动并暂停待对账",
                            next_step="核对外部 CLI 隔离环境后再决定是否重新授权",
                        ),
                    )
                if not _resume_win_process_threads(proc.pid):
                    win_job.terminate_and_verify(proc, timeout=2.0)
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except OSError:
                                pass
                    return dict(
                        status="failed",
                        process_tree_terminated=False,
                        auto_result=dict(
                            task_id=envelope.get("id"),
                            dispatch_id=envelope.get("dispatch_id"),
                            actor=actor,
                            outcome="failed",
                            done="无法恢复已绑定 Job 的 CLI 主线程，已中止进程并暂停待对账",
                            next_step="核对外部 CLI 状态后再决定是否重新授权",
                        ),
                    )
            io_box = {}

            def _comm():
                try:
                    io_box["out"], io_box["err"] = proc.communicate(input=payload_json)
                except Exception as exc:
                    io_box["exc"] = exc

            comm_thread = threading.Thread(target=_comm, daemon=True)
            comm_thread.start()
            deadline = time.monotonic() + entry["timeout"]
            cancelled = False
            timed_out = False
            while comm_thread.is_alive():
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                comm_thread.join(0.05)

            if cancelled or timed_out:
                if win_job is not None:
                    tree_terminated = win_job.terminate_and_verify(proc, timeout=2.0)
                else:
                    tree_terminated = _terminate_posix_process_tree(proc, timeout=2.0)
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
                comm_thread.join(1.0)
                if proc.poll() is None:
                    tree_terminated = False
                if cancelled:
                    return dict(status="cancelled", returncode=proc.returncode, process_tree_terminated=tree_terminated)
                done_msg = (
                    f"CLI 执行超时（{entry['timeout']:g}s），已中止进程树"
                    if tree_terminated
                    else f"CLI 执行超时（{entry['timeout']:g}s），未能确认旧进程树全部退场，暂停待对账"
                )
                return dict(
                    status="timeout",
                    process_tree_terminated=tree_terminated,
                    auto_result=dict(
                        task_id=envelope.get("id"),
                        dispatch_id=envelope.get("dispatch_id"),
                        actor=actor,
                        outcome="failed",
                        done=done_msg,
                        next_step="核对外部 CLI 状态后再决定是否重新授权",
                    ),
                )
            if "exc" in io_box:
                raise io_box["exc"]
            stdout = io_box.get("out") or ""
            stderr = io_box.get("err") or ""
            if proc.returncode != 0:
                if win_job is not None:
                    tree_terminated = win_job.terminate_and_verify(proc, timeout=2.0)
                else:
                    tree_terminated = _terminate_posix_process_tree(proc, timeout=2.0)
                err_tail = (stderr or stdout).strip()[-400:]
                detail = f"CLI 退出码 {proc.returncode}" + (f"：{err_tail}" if err_tail else "")
                return dict(
                    status="failed",
                    returncode=proc.returncode,
                    process_tree_terminated=tree_terminated,
                    auto_result=dict(
                        task_id=envelope.get("id"),
                        dispatch_id=envelope.get("dispatch_id"),
                        actor=actor,
                        outcome="failed",
                        done=detail,
                        next_step="排查外部 CLI 报错后再决定是否重新授权",
                    ),
                )
            raw_out = stdout.strip()
            if len(raw_out.encode("utf-8")) > MAX_RESULT_BYTES or not raw_out:
                return dict(
                    status="invalid_output",
                    auto_result=dict(
                        task_id=envelope.get("id"),
                        dispatch_id=envelope.get("dispatch_id"),
                        actor=actor,
                        outcome="failed",
                        done="CLI 输出为空或超过大小限制，无法自动回收",
                        next_step="检查外部 CLI 标准输出协议后再重新授权",
                    ),
                )
            try:
                parsed = json.loads(raw_out)
            except json.JSONDecodeError:
                return dict(
                    status="invalid_output",
                    auto_result=dict(
                        task_id=envelope.get("id"),
                        dispatch_id=envelope.get("dispatch_id"),
                        actor=actor,
                        outcome="failed",
                        done="CLI 输出不是合法 JSON，无法自动回收",
                        next_step="检查外部 CLI 输出格式后再重新授权",
                    ),
                )
            if isinstance(parsed, dict) and parsed.get("outcome") == "failed":
                if win_job is not None:
                    tree_terminated = win_job.terminate_and_verify(proc, timeout=2.0)
                else:
                    tree_terminated = _terminate_posix_process_tree(proc, timeout=2.0)
                return dict(status="completed", returncode=0, process_tree_terminated=tree_terminated, auto_result=parsed)
            return dict(status="completed", returncode=0, auto_result=parsed)
        finally:
            if win_job is not None:
                win_job.close()


class Adapter(Protocol):
    def send(self, task: dict) -> dict: ...


class Mock:
    def send(self, task):
        return dict(status="simulated", adapter="mock", id=task["id"],
                    agent=task["coordinator"], dispatch_id=task.get("dispatch_id"))


class Manual:
    def send(self, task):
        return dict(status="waiting_manual", adapter="manual",
                    dispatch_id=task.get("dispatch_id"),
                    text=json.dumps(task, ensure_ascii=False, indent=2))


class File:
    def __init__(self, outbox):
        self.outbox = Path(outbox)

    def result_file(self, dispatch_id):
        if not dispatch_id or not isinstance(dispatch_id, str) or not dispatch_id.isalnum():
            raise ValueError("invalid dispatch_id")
        return self.outbox / (dispatch_id + ".result.json")

    def read_result(self, dispatch_id=None, path=None):
        root = self.outbox.resolve(strict=True)
        target = Path(path) if path is not None else self.result_file(dispatch_id)
        if target.is_symlink():
            raise ValueError("result path cannot be a symlink")
        resolved = target.resolve(strict=True)
        if resolved.parent != root or not resolved.is_file():
            raise ValueError("result file must reside directly in deliveries directory")
        if resolved.stat().st_nlink > 1 or resolved.stat().st_size > MAX_RESULT_BYTES:
            raise ValueError("invalid result file")
        return json.loads(resolved.read_text(encoding="utf-8-sig"))

    def send(self, task):
        self.outbox.mkdir(parents=True, exist_ok=True)
        dispatch_id = task.get("dispatch_id") or uuid4().hex
        path = self.outbox / (dispatch_id + ".task.json")
        with path.open("x", encoding="utf8") as f:
            json.dump(task, f, ensure_ascii=False, indent=2)
        return dict(status="exported", adapter="file", dispatch_id=dispatch_id,
                    path=str(path), result_path=str(self.outbox / (dispatch_id + ".result.json")))


class CLI:
    """Only the trusted host can provide a runner. No subprocess by default."""
    def __init__(self, runner=None):
        self.runner = runner

    def send(self, task, *, cancel_event=None):
        if self.runner is None:
            raise PermissionError("CLI runner not configured")
        payload = json.dumps(task, ensure_ascii=False)
        if cancel_event is not None and isinstance(self.runner, SubprocessRunner):
            res = self.runner(payload, cancel_event=cancel_event)
        else:
            res = self.runner(payload)
        if isinstance(res, dict):
            return dict(adapter="cli", dispatch_id=task.get("dispatch_id"), **res)
        return res


class Dispatcher:
    def __init__(self, relay, adapters, *, allowed_roots=None):
        self.relay = relay
        self.adapters = dict(adapters)
        self.allowed_roots = list(allowed_roots) if allowed_roots else None
        self._live_lock = threading.RLock()
        self._live_tasks = {}
        for name in relay.members.candidates():
            self.resolve(name)

    def _prune_stale_prepared_locked(self, task_id) -> None:
        cur = self._live_tasks.get(task_id)
        if isinstance(cur, tuple) and len(cur) == 2 and cur[0] == "prepared":
            expected_dispatch = cur[1]
            try:
                t = self.relay.resume(resume_id=task_id)
            except Exception:
                return
            if not isinstance(t, dict) or t.get("state") != "running" or t.get("active_dispatch") != expected_dispatch:
                self._live_tasks.pop(task_id, None)

    def _release_prepared(self, task_id, dispatch_id) -> None:
        if not dispatch_id:
            return
        with self._live_lock:
            cur = self._live_tasks.get(task_id)
            if cur in (("preparing", dispatch_id), ("prepared", dispatch_id)):
                self._live_tasks.pop(task_id, None)

    def is_task_live(self, task_id) -> bool:
        with self._live_lock:
            self._prune_stale_prepared_locked(task_id)
            return task_id in self._live_tasks

    def acquire_live(self, task_id):
        token = object()
        with self._live_lock:
            self._prune_stale_prepared_locked(task_id)
            if task_id in self._live_tasks:
                raise ValueError("该任务正在执行中，请勿重复派发")
            self._live_tasks[task_id] = token
            return token

    def release_live(self, task_id, token) -> None:
        with self._live_lock:
            if self._live_tasks.get(task_id) is token:
                self._live_tasks.pop(task_id, None)

    def resolve(self, name):
        member = self.relay.members.active(name)
        if member.adapter not in self.adapters:
            raise ValueError("unregistered adapter")
        return self.adapters[member.adapter]

    def prepare_dispatch(self, task_id, actor, *, capability=None, user_key=None, live_token=None):
        dispatch_id = uuid4().hex
        auto_claim = None
        with self._live_lock:
            self._prune_stale_prepared_locked(task_id)
            cur = self._live_tasks.get(task_id)
            if cur is not None and cur is not live_token:
                raise ValueError("该任务正在执行中，请勿重复派发")
            if live_token is None:
                auto_claim = ("preparing", dispatch_id)
                self._live_tasks[task_id] = auto_claim
        try:
            member = self.relay.members.active(actor)
            if capability is not None and capability not in member.capabilities:
                raise PermissionError("unsupported capability")
            adapter = self.resolve(actor)
            if user_key is not self.relay._key:
                raise PermissionError("explicit dispatch confirmation required")
            task = self.relay.change(task_id, actor, "start", dispatch_id=dispatch_id)
        except BaseException:
            if auto_claim is not None:
                self._release_prepared(task_id, dispatch_id)
            raise
        if auto_claim is not None:
            with self._live_lock:
                if self._live_tasks.get(task_id) == auto_claim:
                    self._live_tasks[task_id] = ("prepared", dispatch_id)
        envelope = self.enrich_envelope(task.copy(), dispatch_id=dispatch_id)
        return adapter, task, dispatch_id, envelope

    def enrich_envelope(self, envelope, *, dispatch_id=None):
        if dispatch_id is not None:
            envelope["dispatch_id"] = dispatch_id
        spec_path = envelope.get("spec_path")
        if spec_path and self.allowed_roots:
            try:
                from context_pack import load_spec_context
                loaded = load_spec_context(self.allowed_roots[0], spec_path)
                expected_sha = envelope.get("spec_sha256")
                if not expected_sha or loaded["spec_sha256"] == expected_sha:
                    envelope["spec_excerpt"] = loaded["excerpt"]
            except Exception:
                pass
        disc = envelope.get("discussion") or []
        if not disc and envelope.get("parent_id"):
            try:
                parent = self.relay.resume(resume_id=envelope["parent_id"])
                disc = parent.get("discussion") or []
            except Exception:
                disc = []
        if disc:
            try:
                from roundtable import format_discussion_context
                envelope["discussion_excerpt"] = format_discussion_context(disc[-8:], max_bytes=6144)
            except Exception:
                pass
        return envelope

    def finalize_dispatch(self, task_id, actor, task, dispatch_id, res, *, user_key=None):
        try:
            if isinstance(res, dict) and "auto_result" in res:
                try:
                    collected = self.collect(task_id, actor, res["auto_result"],
                                             require_dispatch_id=True, user_key=user_key)
                    return dict(status="collected", adapter=res.get("adapter", "cli"), **collected["receipt"])
                except Exception as exc:
                    self.relay.change(task_id, actor, "pause", progress=task["progress"],
                                      done=f"CLI 回执校验失败：{exc}",
                                      next_step="核对外部 CLI 输出协议后再重新授权")
                    return dict(status="failed", adapter=res.get("adapter", "cli"),
                                dispatch_id=dispatch_id, outcome="failed",
                                progress=task["progress"], error=str(exc))
            return res
        finally:
            self._release_prepared(task_id, dispatch_id)

    def dispatch(self, task_id, actor, *, capability=None, user_key=None):
        live_token = self.acquire_live(task_id)
        try:
            adapter, task, dispatch_id, envelope = self.prepare_dispatch(
                task_id, actor, capability=capability, user_key=user_key, live_token=live_token
            )
            try:
                res = adapter.send(envelope)
            except Exception:
                # The adapter may already have produced side effects. Never retry automatically.
                self.relay.change(task_id, actor, "pause", progress=task["progress"],
                                  done=task["done"] or "尚无已确认成果",
                                  next_step="核对适配器回执后再授权")
                raise
            return self.finalize_dispatch(task_id, actor, task, dispatch_id, res, user_key=user_key)
        finally:
            self.release_live(task_id, live_token)

    def collect(self, task_id, actor, result=None, *, result_path=None,
                require_dispatch_id=False, user_key=None):
        if user_key is not self.relay._key:
            raise PermissionError("explicit collection confirmation required")
        task = self.relay.resume(resume_id=task_id)
        if "id" not in task:
            raise KeyError(task_id)
        if task["coordinator"] != actor:
            raise PermissionError("current coordinator required")
        if task["state"] != "running":
            raise ValueError("task is not running")
        adapter = self.resolve(actor)
        if result is None:
            if isinstance(adapter, File):
                result = adapter.read_result(task.get("active_dispatch"), path=result_path)
                require_dispatch_id = True
            else:
                raise ValueError("result payload required")
        receipt = normalize_result(result, task=task, actor=actor,
                                   require_dispatch_id=require_dispatch_id,
                                   allowed_roots=self.allowed_roots)
        action = "deliver" if receipt["outcome"] == "deliver" else "pause"
        evidence = dict(artifacts=receipt["verified_artifacts"], test_receipt=receipt["test_receipt"])
        updated = self.relay.change(task_id, actor, action,
                                    progress=receipt["progress"],
                                    done=receipt["done"],
                                    next_step=receipt["next_step"],
                                    evidence=evidence)
        self._release_prepared(task_id, task.get("active_dispatch"))
        return dict(task=updated, receipt=receipt)
