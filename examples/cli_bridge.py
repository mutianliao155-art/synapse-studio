"""Controlled bridge script connecting Synapse Studio's SubprocessRunner to external AI CLIs.

Reads a Synapse Studio task envelope JSON from stdin, invokes a configured local CLI
(Codex, Claude Code, Gemini CLI, or a custom executable) with shell=False, optionally
hashes declared artifacts and runs a verification test command, and emits a standard
Synapse Studio result JSON on stdout.
"""
import argparse
import hashlib
import json
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _build_prompt(envelope: dict) -> str:
    lines = [
        f"Project: {envelope.get('project', '')}",
        f"Task: {envelope.get('title', '')}",
        f"Task ID: {envelope.get('id', '')}",
        f"Progress: {envelope.get('progress', 0)}%",
    ]
    if envelope.get("done"):
        lines.append(f"Completed so far: {envelope['done']}")
    if envelope.get("next_step"):
        lines.append(f"Next step: {envelope['next_step']}")
    if envelope.get("spec_excerpt"):
        lines.append(f"\n--- Task Specification ({envelope.get('spec_path', 'spec')}) ---\n{envelope['spec_excerpt']}")
    if envelope.get("discussion_excerpt"):
        lines.append(f"\n--- Roundtable Consensus Context ---\n{envelope['discussion_excerpt']}")
    lines.append("\nComplete the requested work and output a concise summary of what was done.")
    return "\n".join(lines)


def _provider_argv(provider: str, binary: str, prompt: str, extra_args: list[str]) -> list[str]:
    if provider == "codex":
        return [binary, "exec", *extra_args, prompt]
    if provider == "claude":
        return [binary, "-p", prompt, *extra_args]
    if provider == "gemini":
        return [binary, "-p", prompt, *extra_args]
    return [binary, *extra_args]


def _collect_artifacts(paths: list[str]) -> list[dict]:
    items = []
    for raw in paths:
        p = Path(raw)
        if not p.is_file():
            continue
        items.append(dict(path=raw, kind="file", sha256=_sha256_file(p)))
    return items


def _run_test_cmd(cmd_str: str, report_path: str | None) -> dict:
    argv = shlex.split(cmd_str, posix=(sys.platform != "win32"))
    proc = subprocess.run(
        argv,
        text=True,
        capture_output=True,
        shell=False,
        encoding="utf-8",
        errors="replace",
    )
    finished = datetime.now(timezone.utc).isoformat()
    passed = 1 if proc.returncode == 0 else 0
    failed = 0 if proc.returncode == 0 else 1
    receipt = dict(
        command=cmd_str,
        exit_code=proc.returncode,
        passed=passed,
        failed=failed,
        finished_at=finished,
    )
    if report_path:
        rp = Path(report_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        body = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        rp.write_bytes(body.encode("utf-8"))
        receipt["report_path"] = report_path
        receipt["report_sha256"] = _sha256_file(rp)
    return receipt


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Synapse Studio controlled external CLI bridge")
    p.add_argument("--provider", choices=("codex", "claude", "gemini", "custom"), required=True)
    p.add_argument("--bin", dest="binary", default="", help="Absolute path to the target CLI executable")
    p.add_argument("--extra-arg", action="append", default=[], help="Extra static argument passed to the CLI")
    p.add_argument("--artifact", action="append", default=[], help="Artifact file path to hash and attach")
    p.add_argument("--test-cmd", default="", help="Optional verification command to run after CLI finishes")
    p.add_argument("--report-path", default="", help="Optional path to save test command output")
    p.add_argument("--dry-run", action="store_true", help="Skip external CLI execution and emit a smoke receipt")
    args = p.parse_args(argv)

    raw_in = sys.stdin.read().strip()
    if not raw_in:
        sys.stderr.write("missing task envelope JSON on stdin\n")
        return 2
    envelope = json.loads(raw_in)
    task_id = envelope.get("id")
    dispatch_id = envelope.get("dispatch_id")
    actor = envelope.get("coordinator")
    prompt = _build_prompt(envelope)

    if args.dry_run:
        summary = f"[{args.provider} dry-run] 已接收任务：{envelope.get('title', '')}"
    else:
        if not args.binary or not Path(args.binary).is_file():
            out = dict(
                task_id=task_id,
                dispatch_id=dispatch_id,
                actor=actor,
                outcome="failed",
                done=f"未找到外部 CLI 可执行文件：{args.binary or '(empty)'}",
                next_step="在 config/cli_allowlist.private.json 中核对 --bin 路径",
            )
            print(json.dumps(out, ensure_ascii=False))
            return 0
        cmd = _provider_argv(args.provider, args.binary, prompt, args.extra_arg)
        stdin_text = prompt if args.provider == "custom" else None
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            text=True,
            capture_output=True,
            shell=False,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "").strip()[-350:]
            out = dict(
                task_id=task_id,
                dispatch_id=dispatch_id,
                actor=actor,
                outcome="failed",
                done=f"[{args.provider}] CLI 退出码 {proc.returncode}" + (f"：{err_tail}" if err_tail else ""),
                next_step="排查外部 CLI 日志后再重新授权",
            )
            print(json.dumps(out, ensure_ascii=False))
            return 0
        summary = (proc.stdout or "").strip()[-3000:] or f"[{args.provider}] 执行完成"

    artifacts = _collect_artifacts(args.artifact)
    test_receipt = _run_test_cmd(args.test_cmd, args.report_path or None) if args.test_cmd else None
    outcome = "deliver"
    next_step = ""
    if test_receipt is not None and test_receipt["exit_code"] != 0:
        outcome = "failed"
        next_step = "自动化校验命令未通过，请修复后再重新授权"
        summary = f"{summary}（校验命令退出码 {test_receipt['exit_code']}）"

    result = dict(
        task_id=task_id,
        dispatch_id=dispatch_id,
        actor=actor,
        outcome=outcome,
        done=summary[:3900],
        next_step=next_step,
        artifacts=artifacts,
    )
    if test_receipt is not None:
        result["test_receipt"] = test_receipt
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
