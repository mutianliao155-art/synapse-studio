"""Real-Git unit & CLI tests for Synapse Studio v1.2.0 Git Worktree isolation & safe merge."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import cli
import worktree


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        shell=False,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@synapse.local")
    _git(repo, "config", "user.name", "Synapse Test")
    (repo / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class TestWorktreeV120(unittest.TestCase):
    def test_parallel_worktrees_clean_noff_merge_and_cleanup(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            self.assertTrue(worktree.is_git_repo(repo))

            wt1 = worktree.create_subtask_worktree(repo, "task-01", "sub-a")
            wt2 = worktree.create_subtask_worktree(repo, "task-01", "sub-b")
            self.assertEqual(wt1["status"], "created")
            self.assertEqual(wt1["branch"], "synapse/task-01/sub-a")
            self.assertEqual(wt2["branch"], "synapse/task-01/sub-b")

            # Idempotent re-create returns existing
            wt1_again = worktree.create_subtask_worktree(repo, "task-01", "sub-a")
            self.assertEqual(wt1_again["status"], "existing")

            p1 = Path(wt1["worktree_path"])
            p2 = Path(wt2["worktree_path"])
            (p1 / "feature_a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
            _git(p1, "add", ".")
            _git(p1, "commit", "-m", "feat: add a")

            (p2 / "feature_b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
            _git(p2, "add", ".")
            _git(p2, "commit", "-m", "feat: add b")

            managed = worktree.list_worktrees(repo, managed_only=True)
            self.assertEqual(len(managed), 2)

            m1 = worktree.integrate_subtask_worktree(repo, "task-01", "sub-a", cleanup=True)
            self.assertEqual(m1["status"], "merged")
            self.assertTrue(m1["cleaned_up"])
            self.assertFalse(p1.exists())

            m2 = worktree.integrate_subtask_worktree(repo, "task-01", "sub-b", cleanup=True)
            self.assertEqual(m2["status"], "merged")
            self.assertTrue(m2["cleaned_up"])

            self.assertTrue((repo / "feature_a.py").is_file())
            self.assertTrue((repo / "feature_b.py").is_file())
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            # Confirm merge commits are --no-ff (2 parents)
            parents = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
            self.assertEqual(len(parents), 3)

    def test_conflict_aborts_cleanly_and_preserves_subtask_worktree(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)

            wt1 = worktree.create_subtask_worktree(repo, "task-02", "sub-1")
            wt2 = worktree.create_subtask_worktree(repo, "task-02", "sub-2")
            p1 = Path(wt1["worktree_path"])
            p2 = Path(wt2["worktree_path"])

            (p1 / "app.py").write_text("line1\nCHANGE_FROM_SUB1\nline3\n", encoding="utf-8")
            _git(p1, "add", ".")
            _git(p1, "commit", "-m", "sub1 edit")

            (p2 / "app.py").write_text("line1\nCHANGE_FROM_SUB2\nline3\n", encoding="utf-8")
            _git(p2, "add", ".")
            _git(p2, "commit", "-m", "sub2 edit")

            m1 = worktree.integrate_subtask_worktree(repo, "task-02", "sub-1", cleanup=True)
            self.assertEqual(m1["status"], "merged")
            head_after_m1 = _git(repo, "rev-parse", "HEAD")

            m2 = worktree.integrate_subtask_worktree(repo, "task-02", "sub-2", cleanup=True)
            self.assertEqual(m2["status"], "conflict")
            self.assertTrue(m2["aborted"])
            self.assertTrue(m2["base_clean"])
            self.assertEqual(m2["base_head"], head_after_m1)
            self.assertIn("app.py", m2["conflicted_files"])
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            # Subtask 2 worktree must remain intact for human resolution
            self.assertTrue(p2.is_dir())
            self.assertIn("CHANGE_FROM_SUB2", (p2 / "app.py").read_text(encoding="utf-8"))

    def test_dirty_base_and_invalid_tokens_rejected(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            wt = worktree.create_subtask_worktree(repo, "task-03", "sub-1")
            p1 = Path(wt["worktree_path"])
            (p1 / "ok.txt").write_text("ok", encoding="utf-8")
            _git(p1, "add", ".")
            _git(p1, "commit", "-m", "ok")

            # Dirty base repo blocks integration
            (repo / "dirty.txt").write_text("uncommitted", encoding="utf-8")
            with self.assertRaises(worktree.WorktreeError):
                worktree.integrate_subtask_worktree(repo, "task-03", "sub-1")
            (repo / "dirty.txt").unlink()

            # Unsafe tokens rejected
            for bad in ("../escape", "a/b", "has space", "bad;cmd", ""):
                with self.assertRaises(worktree.WorktreeError):
                    worktree.branch_name_for(bad, "sub")
                with self.assertRaises(worktree.WorktreeError):
                    worktree.branch_name_for("task", bad)

    def test_cli_worktree_lifecycle(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            created = cli.run_cli(["worktree-create", "--repo", str(repo), "--task", "t1", "--subtask", "s1"])
            self.assertEqual(created["status"], "created")

            listed = cli.run_cli(["worktree-list", "--repo", str(repo), "--managed-only"])
            self.assertEqual(listed["count"], 1)

            wt_dir = Path(created["worktree_path"])
            (wt_dir / "cli_added.txt").write_text("hello", encoding="utf-8")
            _git(wt_dir, "add", ".")
            _git(wt_dir, "commit", "-m", "cli add")

            merged = cli.run_cli(["worktree-merge", "--repo", str(repo), "--task", "t1", "--subtask", "s1", "--cleanup"])
            self.assertEqual(merged["status"], "merged")
            self.assertTrue((repo / "cli_added.txt").is_file())

            # Remove idempotently after cleanup
            rm = cli.run_cli(["worktree-remove", "--repo", str(repo), "--task", "t1", "--subtask", "s1"])
            self.assertEqual(rm["status"], "removed")
            self.assertTrue(json.dumps(rm))


if __name__ == "__main__":
    unittest.main()
