"""Self-contained 1-minute interactive demo for Synapse Studio v1.0.0.

Runs entirely inside a temporary directory (zero side effects on user stations)
and demonstrates:
  1. Creating a station and registering agents (Dev / Rev / Aud)
  2. Applying the built-in `dev-review-signoff` workflow template (draft DAG)
  3. Human-in-the-loop plan approval (plan_sha256 TOCTOU gate)
  4. Submitting a verifiable artifact + test receipt and completing merge
  5. Exporting an audit & evidence-chain bundle (Markdown + JSON)
  6. Running a strictly read-only station health & backup self-check
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from audit import export_audit_bundle, station_health_check
from registry import Agent
from station import Station
from workflows import render_workflow_plan


def run_demo() -> dict:
    with TemporaryDirectory(prefix="synapse_demo_") as tmp:
        root = Path(tmp).resolve() / "demo-station"
        Station.create(root)
        user_key = object()

        with Station(root, user_key) as st:
            st.registry.add(Agent("Dev", "manual", ["dev"], ["code"]))
            st.registry.add(Agent("Rev", "manual", ["review"], ["audit"]))
            st.registry.add(Agent("Aud", "manual", ["signoff"], ["verify"]))

            # 1. Submit parent task & render built-in workflow template as a draft DAG
            parent = st.relay.submit("Dev", "DemoProject", "Ship v1.0.0 release checklist")
            plan = render_workflow_plan(
                "dev-review-signoff",
                goal="Ship v1.0.0 release checklist",
                role_map={"developer": "Dev", "reviewer": "Rev", "auditor": "Aud"},
                active_members={"Dev", "Rev", "Aud"},
                max_concurrent=1,
            )
            drafted = st.relay.set_plan(parent["id"], plan)

            # 2. Human explicitly approves the draft plan with plan_sha256 guard
            approved, subtasks = st.relay.approve_plan(
                parent["id"],
                user_key=user_key,
                expected_sha256=drafted["plan_sha256"],
            )

            # 3. Complete a standalone deliverable task with verified artifact + merge gate
            leaf = st.relay.submit("Dev", "DemoProject", "Generate verified release manifest")
            st.relay.change(leaf["id"], "Dev", "authorize", user_key=user_key)
            st.dispatcher.dispatch(leaf["id"], "Dev", user_key=user_key)
            cur = st.relay.resume(resume_id=leaf["id"])

            artifact_path = st.root / "data" / "deliveries" / "release_manifest.txt"
            artifact_path.write_text("synapse-studio v1.0.0 verified manifest\n", encoding="utf-8")
            artifact_sha = hashlib.sha256(artifact_path.read_bytes()).hexdigest()

            st.dispatcher.collect(
                leaf["id"],
                "Dev",
                {
                    "task_id": leaf["id"],
                    "actor": "Dev",
                    "dispatch_id": cur["active_dispatch"],
                    "outcome": "deliver",
                    "progress": 100,
                    "done": "Release manifest generated and hashed",
                    "artifacts": [{"path": "data/deliveries/release_manifest.txt", "sha256": artifact_sha}],
                },
                require_dispatch_id=True,
                user_key=user_key,
            )
            merged, _ = st.merge(leaf["id"], "Dev", user_key=user_key, require_evidence=True)

            # 4. Create a consistent backup snapshot, export audit bundle, and run health self-check
            backup_dir = st.backup()
            md_export = export_audit_bundle(st, fmt="markdown")
            json_export = export_audit_bundle(st, fmt="json")
            health = station_health_check(st, verify_backups=True)

            return {
                "ok": bool(health["ok"] and merged["state"] == "merged"),
                "version": "1.0.0",
                "parent_task_id": parent["id"],
                "plan_status": approved["plan_status"],
                "subtask_count": len(subtasks),
                "merged_task_id": merged["id"],
                "artifact_sha256": artifact_sha,
                "backup_name": backup_dir.name,
                "audit_exports": {
                    "markdown_bytes": md_export["bytes"],
                    "markdown_sha256": md_export["sha256"],
                    "json_bytes": json_export["bytes"],
                    "json_sha256": json_export["sha256"],
                },
                "health": {
                    "ok": health["ok"],
                    "sqlite_integrity": health["sqlite_integrity"],
                    "backups_healthy": health["backups"]["healthy"],
                    "backups_total": health["backups"]["total"],
                    "broken_evidence": len(health["broken_evidence_tasks"]),
                },
            }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run a 1-minute isolated Synapse Studio demo.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")
    args = parser.parse_args(argv)

    summary = run_demo()
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print("Synapse Studio v1.0.0 — 1-Minute Isolated Demo")
        print(f"  [1/5] Workflow template applied & approved: {summary['plan_status']} ({summary['subtask_count']} subtasks)")
        print(f"  [2/5] Verified artifact merged: task {summary['merged_task_id'][:8]} (sha256={summary['artifact_sha256'][:12]}...)")
        print(f"  [3/5] Consistent backup snapshot created: {summary['backup_name']}")
        print(
            f"  [4/5] Audit bundles exported: MD={summary['audit_exports']['markdown_bytes']}B, "
            f"JSON={summary['audit_exports']['json_bytes']}B"
        )
        print(
            f"  [5/5] Health check: ok={summary['health']['ok']}, "
            f"backups={summary['health']['backups_healthy']}/{summary['health']['backups_total']}, "
            f"broken_evidence={summary['health']['broken_evidence']}"
        )
        print("Demo complete (temporary workspace automatically cleaned up).")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
