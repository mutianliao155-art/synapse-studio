"""Unit & integration tests for Synapse Studio v1.3.0 (autonomy L1/L2/L3 + JSONL stream + 3-column API)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import cli
import station
import stream_ledger
import studio


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        shell=False,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@synapse.local")
    _git(repo, "config", "user.name", "Synapse Test")
    (repo / "app.py").write_text("print('v124')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")


class TestSynapseV130(unittest.TestCase):
    def test_l1_autonomy_hard_blocks_writable_worktree(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            with self.assertRaises(stream_ledger.AutonomyBlockedError):
                stream_ledger.create_worktree_with_autonomy(repo, "task-01", "sub-l1", autonomy="L1")
            with self.assertRaises(stream_ledger.AutonomyBlockedError):
                cli.run_cli([
                    "worktree-create",
                    "--repo", str(repo),
                    "--task", "task-01",
                    "--subtask", "sub-l1",
                    "--autonomy", "L1",
                ])

    def test_dirty_archive_remove_writes_verified_patch_and_sha256(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            arch = tmp_path / "patches"
            _init_repo(repo)

            created = cli.run_cli([
                "worktree-create",
                "--repo", str(repo),
                "--task", "task-02",
                "--subtask", "sub-dirty",
                "--autonomy", "L2",
            ])
            self.assertEqual(created["autonomy"], "L2")
            wt_path = Path(created["worktree_path"])
            (wt_path / "app.py").write_text("print('v130-commit')\n", encoding="utf-8")
            _git(wt_path, "add", "app.py")
            _git(wt_path, "commit", "-m", "subtask commit")
            (wt_path / "app.py").write_text("print('v130-commit')\nprint('v130-dirty')\n", encoding="utf-8")
            (wt_path / "extra.txt").write_text("new untracked file\n", encoding="utf-8")

            # Default archive-remove archives verified patch + sha256 and PRESERVES worktree
            removed = cli.run_cli([
                "worktree-archive-remove",
                "--repo", str(repo),
                "--task", "task-02",
                "--subtask", "sub-dirty",
                "--archive-dir", str(arch),
            ])
            self.assertEqual(removed["status"], "archived_preserved")
            self.assertFalse(removed["removed_worktree"])
            self.assertTrue(wt_path.is_dir())
            patch_path = Path(removed["patch_path"])
            self.assertTrue(patch_path.is_file())
            self.assertGreater(patch_path.stat().st_size, 0)
            self.assertEqual(
                hashlib.sha256(patch_path.read_bytes()).hexdigest(),
                removed["patch_sha256"],
            )
            self.assertTrue(patch_path.with_suffix(".patch.sha256").is_file())

            # Dirty worktree with --confirm-remove refuses force removal and preserves tree
            with self.assertRaises(Exception):
                cli.run_cli([
                    "worktree-archive-remove",
                    "--repo", str(repo),
                    "--task", "task-02",
                    "--subtask", "sub-dirty",
                    "--archive-dir", str(arch),
                    "--confirm-remove",
                ])
            self.assertTrue(wt_path.is_dir())

            # Once clean with zero ignored files, --confirm-remove safely removes without force
            _git(wt_path, "add", "-A")
            _git(wt_path, "commit", "-m", "clean before remove")
            removed_clean = cli.run_cli([
                "worktree-archive-remove",
                "--repo", str(repo),
                "--task", "task-02",
                "--subtask", "sub-dirty",
                "--archive-dir", str(arch),
                "--confirm-remove",
            ])
            self.assertEqual(removed_clean["status"], "archived_removed")
            self.assertTrue(removed_clean["removed_worktree"])
            self.assertFalse(wt_path.exists())

    def test_archive_remove_preserves_worktree_on_concurrent_drift(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            arch = tmp_path / "patches"
            _init_repo(repo)
            created = cli.run_cli([
                "worktree-create", "--repo", str(repo), "--task", "task-drift", "--subtask", "sub-1", "--autonomy", "L2",
            ])
            wt_path = Path(created["worktree_path"])
            (wt_path / "app.py").write_text("print('v130-drift')\n", encoding="utf-8")

            orig_verify = stream_ledger._verify_patch_recoverable

            def mutate_mid_flight(repo_root, base_commit, patch_file, expected_manifest):
                orig_verify(repo_root, base_commit, patch_file, expected_manifest)
                (wt_path / "late.txt").write_text("concurrent write\n", encoding="utf-8")

            stream_ledger._verify_patch_recoverable = mutate_mid_flight
            try:
                with self.assertRaises(Exception):
                    stream_ledger.archive_remove_worktree(repo, "task-drift", "sub-1", archive_dir=arch)
                self.assertTrue(wt_path.is_dir())
                self.assertTrue((wt_path / "late.txt").is_file())
            finally:
                stream_ledger._verify_patch_recoverable = orig_verify

    def test_jsonl_stream_schema_redaction_corrupt_count_and_projection(self):
        with TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "stream"
            ev = stream_ledger.append_event(
                sdir,
                task_id="task-stream-1",
                agent="coordinator",
                kind="gate",
                status="done",
                title="precheck passed",
                summary="all green",
                gate_result="PASS",
                duration_s=0.5,
                trace={"token": "secret-val", "ok": True},
            )
            self.assertEqual(ev["trace"]["token"], "[REDACTED]")
            self.assertTrue(ev["trace"]["ok"])

            # Append a corrupt line and verify explicit corrupt_lines count
            f = stream_ledger.event_file_for(sdir, "task-stream-1")
            with f.open("a", encoding="utf-8") as fh:
                fh.write("{broken\n")

            res = stream_ledger.read_events(sdir, "task-stream-1")
            self.assertEqual(len(res["events"]), 1)
            self.assertEqual(res["corrupt_lines"], 1)

            # Deterministic projection from SQLite ledger task
            proj = stream_ledger.rebuild_projection_from_task({
                "id": "abcdef0123456789",
                "project": "DEMO",
                "title": "Demo Task",
                "coordinator": "开发者",
                "state": "awaiting_user",
                "progress": 80,
                "discussion": [{"round": 1, "agent": "复核员", "content": "looks good"}],
            })
            self.assertEqual(len(proj), 2)
            self.assertEqual(proj[0]["kind"], "dispatch")
            self.assertEqual(proj[0]["status"], "waiting_approval")

    def test_studio_stream_actions_and_cli_stream_commands(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            st_root = tmp_path / "station"
            station.Station.create(st_root, station.PROFILES / "personal.example.json")

            app = studio.Studio(home)
            try:
                app.switch("open", {"path": str(st_root)})
                created = app.run({"action": "submit", "project": "P1", "title": "三栏流验证", "actor": "开发者", "version": app.version})
                tid = created["selected"]

                # Initial stream_events falls back to deterministic SQLite projection
                ev0 = app.run({"action": "stream_events", "id": tid, "version": app.version})
                self.assertGreaterEqual(len(ev0["stream"]["events"]), 1)

                # Post message (caller-claimed agent='dot' ignored -> forced to 'human') & approve marker
                posted = app.run({"action": "stream_post", "id": tid, "text": "讨论消息 1", "agent": "dot", "version": app.version})
                self.assertEqual(posted["stream_event"]["kind"], "message")
                self.assertEqual(posted["stream_event"]["agent"], "human")

                approved = app.run({"action": "stream_approve", "id": tid, "decision": "approved", "note": "LGTM", "version": app.version})
                self.assertEqual(approved["stream_event"]["gate_result"], "PASS")
                self.assertFalse(approved["stream_event"]["trace"]["authoritative_approval"])
                # SQLite projection (1 root) + 2 JSONL events are always merged and deduplicated
                self.assertEqual(len(approved["stream"]["events"]), 3)
                self.assertTrue(any(e["id"].startswith("proj_") for e in approved["stream"]["events"]))
            finally:
                app.close()

            # Read via CLI after closing Studio
            cli_out = cli.run_cli(["--station", str(st_root), "stream-events", tid])
            self.assertEqual(len(cli_out["events"]), 2)
            self.assertEqual(cli_out["corrupt_lines"], 0)


if __name__ == "__main__":
    unittest.main()
