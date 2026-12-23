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

    def test_v121_dot_p1_p2_regressions(self):
        import os
        with TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            repo = root_tmp / "repo"
            _init_repo(repo)

            # P1-2a: collision-free paths for A__B/C vs A/B__C
            wt_ab_c = worktree.create_subtask_worktree(repo, "A__B", "C")
            wt_a_bc = worktree.create_subtask_worktree(repo, "A", "B__C")
            self.assertNotEqual(wt_ab_c["worktree_path"], wt_a_bc["worktree_path"])
            p_ab_c = Path(wt_ab_c["worktree_path"])
            (p_ab_c / "keep.txt").write_text("unsaved", encoding="utf-8")
            worktree.remove_subtask_worktree(repo, "A", "B__C", force=True)
            self.assertTrue((p_ab_c / "keep.txt").is_file())
            worktree.remove_subtask_worktree(repo, "A__B", "C", force=True, delete_branch=True)

            # P1-2b: refuse --force remove on foreign-owned branch at target path
            wt_path = worktree.worktree_dir_for(repo, "Task", "Sub")
            wt_path.parent.mkdir(parents=True, exist_ok=True)
            _git(repo, "worktree", "add", "-b", "human-owned", str(wt_path), "HEAD")
            (wt_path / "human.txt").write_text("keep", encoding="utf-8")
            with self.assertRaises(worktree.WorktreeError):
                worktree.remove_subtask_worktree(repo, "Task", "Sub", force=True)
            self.assertTrue((wt_path / "human.txt").is_file())
            _git(repo, "worktree", "remove", "--force", str(wt_path))
            _git(repo, "branch", "-D", "human-owned")

            # P1-3: .synapse-worktrees-untracked.txt must NOT be ignored as clean
            wt_sub = worktree.create_subtask_worktree(repo, "tdirty", "s1")
            p_sub = Path(wt_sub["worktree_path"])
            (p_sub / "d.txt").write_text("d", encoding="utf-8")
            _git(p_sub, "add", ".")
            _git(p_sub, "commit", "-m", "d")
            untracked_lookalike = repo / ".synapse-worktrees-untracked.txt"
            untracked_lookalike.write_text("dirty", encoding="utf-8")
            with self.assertRaises(worktree.WorktreeError):
                worktree.integrate_subtask_worktree(repo, "tdirty", "s1")
            untracked_lookalike.unlink()

            # P1-4: existing manual MERGE_HEAD must NOT be aborted by candidate
            _git(repo, "checkout", "-b", "human-merge")
            _git(repo, "commit", "--allow-empty", "-m", "human empty")
            _git(repo, "checkout", "main")
            _git(repo, "merge", "--no-ff", "--no-commit", "human-merge")
            self.assertIsNotNone(worktree._has_in_progress_op(repo))
            with self.assertRaises(worktree.WorktreeError):
                worktree.integrate_subtask_worktree(repo, "tdirty", "s1")
            self.assertEqual(worktree._has_in_progress_op(repo), "MERGE_HEAD")
            _git(repo, "merge", "--abort")
            _git(repo, "branch", "-D", "human-merge")

            # P2-2: target_branch rejects tag (no detached HEAD merge)
            _git(repo, "tag", "synthetic-tag")
            with self.assertRaises(worktree.WorktreeError):
                worktree.integrate_subtask_worktree(repo, "tdirty", "s1", target_branch="synthetic-tag")
            self.assertEqual(_git(repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")

            # P2-1: merge succeeds even if cleanup fails due to uncommitted file in subtask worktree
            (p_sub / "unsaved.txt").write_text("keep me", encoding="utf-8")
            res = worktree.integrate_subtask_worktree(repo, "tdirty", "s1", cleanup=True)
            self.assertEqual(res["status"], "merged")
            self.assertFalse(res["cleaned_up"])
            self.assertTrue(res.get("cleanup_error"))
            self.assertTrue((repo / "d.txt").is_file())
            self.assertTrue((p_sub / "unsaved.txt").is_file())
            worktree.remove_subtask_worktree(repo, "tdirty", "s1", force=True, delete_branch=True)

            # P1-1: Windows junction at default root, explicit root, or ancestor must be rejected
            if os.name == "nt":
                ext_dir = root_tmp / "external_target"
                ext_dir.mkdir()
                default_wt = repo / ".synapse-worktrees"
                if default_wt.exists():
                    import shutil
                    shutil.rmtree(default_wt)
                mk = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(default_wt), str(ext_dir)],
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(mk.returncode, 0)
                with self.assertRaises(worktree.WorktreeError):
                    worktree.create_subtask_worktree(repo, "tjunc", "s1")
                subprocess.run(["cmd", "/c", "rmdir", str(default_wt)], capture_output=True, check=False)

                ancestor_link = root_tmp / "ancestor_junc"
                mk2 = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(ancestor_link), str(ext_dir)],
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(mk2.returncode, 0)
                with self.assertRaises(worktree.WorktreeError):
                    worktree.create_subtask_worktree(
                        repo, "tjunc2", "s1", worktree_root=ancestor_link / "nested"
                    )
                subprocess.run(["cmd", "/c", "rmdir", str(ancestor_link)], capture_output=True, check=False)

    def test_v122_dot_residual_p1_regressions(self):
        import os
        from unittest import mock

        with TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            repo = root_tmp / "repo"
            _init_repo(repo)

            # P1-3 residual: explicit external worktree_root + plain untracked file named .synapse-worktrees
            ext_root = root_tmp / "ext_wt_root"
            ext_root.mkdir()
            wt_sub = worktree.create_subtask_worktree(repo, "t13", "s1", worktree_root=ext_root)
            p_sub = Path(wt_sub["worktree_path"])
            (p_sub / "feature.txt").write_text("feat", encoding="utf-8")
            _git(p_sub, "add", ".")
            _git(p_sub, "commit", "-m", "feat")
            plain_lookalike = repo / ".synapse-worktrees"
            plain_lookalike.write_text("plain untracked file", encoding="utf-8")
            head_before = _git(repo, "rev-parse", "HEAD")
            with self.assertRaises(worktree.WorktreeError):
                worktree.integrate_subtask_worktree(repo, "t13", "s1", worktree_root=ext_root)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), head_before)
            plain_lookalike.unlink()
            worktree.remove_subtask_worktree(repo, "t13", "s1", worktree_root=ext_root, force=True, delete_branch=True)

            # P1-4 residual: real human merge starts AFTER pre-check, BEFORE candidate git merge
            wt_m = worktree.create_subtask_worktree(repo, "t14", "s1", worktree_root=ext_root)
            p_m = Path(wt_m["worktree_path"])
            (p_m / "m.txt").write_text("m", encoding="utf-8")
            _git(p_m, "add", ".")
            _git(p_m, "commit", "-m", "subtask m")
            _git(repo, "checkout", "-b", "human-merge")
            _git(repo, "commit", "--allow-empty", "-m", "human empty")
            human_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "checkout", "main")

            real_run_git = worktree._run_git
            injected = {"done": False}

            def race_merge(args, cwd, **kwargs):
                if not injected["done"] and args[:3] == ["merge", "--no-ff", "--no-edit"]:
                    injected["done"] = True
                    # Real human merge slips in right before candidate merge executes
                    real_run_git(["merge", "--no-ff", "--no-commit", "human-merge"], Path(cwd), check=True)
                return real_run_git(args, cwd, **kwargs)

            with mock.patch.object(worktree, "_run_git", side_effect=race_merge):
                res = worktree.integrate_subtask_worktree(repo, "t14", "s1", worktree_root=ext_root)
            self.assertTrue(injected["done"])
            self.assertEqual(res["status"], "conflict")
            self.assertFalse(res["aborted"])
            self.assertEqual(worktree._read_ref_sha(repo, "MERGE_HEAD"), human_sha)
            _git(repo, "merge", "--abort")
            _git(repo, "branch", "-D", "human-merge")
            worktree.remove_subtask_worktree(repo, "t14", "s1", worktree_root=ext_root, force=True, delete_branch=True)

            # P1-1 residual (Windows): pinned dir handle blocks renaming default root right before git worktree add
            if os.name == "nt":
                ext_target = root_tmp / "ext_escape"
                ext_target.mkdir()
                saved_root = root_tmp / "saved_root"
                real_run_git2 = worktree._run_git
                swap_result = {"attempted": False, "rename_blocked": False}

                def race_add(args, cwd, **kwargs):
                    if not swap_result["attempted"] and args[:2] == ["worktree", "add"]:
                        swap_result["attempted"] = True
                        default_root = repo / ".synapse-worktrees"
                        try:
                            os.rename(default_root, saved_root)
                        except OSError:
                            swap_result["rename_blocked"] = True
                        else:
                            subprocess.run(
                                ["cmd", "/c", "mklink", "/J", str(default_root), str(ext_target)],
                                capture_output=True,
                                check=False,
                            )
                    return real_run_git2(args, cwd, **kwargs)

                with mock.patch.object(worktree, "_run_git", side_effect=race_add):
                    created = worktree.create_subtask_worktree(repo, "t11", "s1")
                self.assertTrue(swap_result["attempted"])
                self.assertTrue(swap_result["rename_blocked"])
                self.assertEqual(created["status"], "created")
                self.assertEqual(list(ext_target.iterdir()), [])
                worktree.remove_subtask_worktree(repo, "t11", "s1", force=True, delete_branch=True)

    def test_v123_dot_leaf_pin_regression(self):
        import os
        from unittest import mock

        with TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            repo = root_tmp / "repo"
            _init_repo(repo)
            if os.name == "nt":
                ext_target = root_tmp / "ext_leaf_escape"
                ext_target.mkdir()
                saved_leaf = root_tmp / "saved_leaf"
                real_run_git = worktree._run_git
                probe = {"attempted": False, "rename_blocked": False, "existed_before_add": False}

                def race_leaf(args, cwd, **kwargs):
                    if not probe["attempted"] and args[:2] == ["worktree", "add"]:
                        probe["attempted"] = True
                        leaf = repo / ".synapse-worktrees" / "tleaf" / "s1"
                        probe["existed_before_add"] = leaf.is_dir()
                        try:
                            os.rename(leaf, saved_leaf)
                        except OSError:
                            probe["rename_blocked"] = True
                        else:
                            subprocess.run(
                                ["cmd", "/c", "mklink", "/J", str(leaf), str(ext_target)],
                                capture_output=True,
                                check=False,
                            )
                    return real_run_git(args, cwd, **kwargs)

                with mock.patch.object(worktree, "_run_git", side_effect=race_leaf):
                    created = worktree.create_subtask_worktree(repo, "tleaf", "s1")
                self.assertTrue(probe["attempted"])
                self.assertTrue(probe["existed_before_add"])
                self.assertTrue(probe["rename_blocked"])
                self.assertEqual(created["status"], "created")
                self.assertEqual(list(ext_target.iterdir()), [])
                worktree.remove_subtask_worktree(repo, "tleaf", "s1", force=True, delete_branch=True)

            # Failed git worktree add (invalid base_ref) must not leave stray empty leaf dir behind
            with self.assertRaises(worktree.WorktreeError):
                worktree.create_subtask_worktree(repo, "tbadref", "s1", base_ref="nonexistent_ref_xyz")
            self.assertFalse((repo / ".synapse-worktrees" / "tbadref" / "s1").exists())

    def test_v124_dot_no_shared_write_regression(self):
        import ctypes
        from ctypes import wintypes
        import os
        from unittest import mock

        if os.name != "nt":
            self.skipTest("Windows FILE_SHARE_READ enforcement test")

        with TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            repo = root_tmp / "repo"
            _init_repo(repo)

            GENERIC_WRITE = 0x40000000
            FILE_SHARE_READ = 0x00000001
            FILE_SHARE_WRITE = 0x00000002
            FILE_SHARE_DELETE = 0x00000004
            OPEN_EXISTING = 3
            FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
            FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
            INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateFileW.restype = wintypes.HANDLE
            k32.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
            ]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]

            real_run_git = worktree._run_git
            probe = {"attempted": False, "write_handle_blocked": False, "last_error": 0}

            def race_write_handle(args, cwd, **kwargs):
                if not probe["attempted"] and args[:2] == ["worktree", "add"]:
                    probe["attempted"] = True
                    leaf = repo / ".synapse-worktrees" / "tnowr" / "s1"
                    h = k32.CreateFileW(
                        str(leaf),
                        GENERIC_WRITE,
                        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                        None,
                        OPEN_EXISTING,
                        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                        None,
                    )
                    if not h or h == INVALID_HANDLE_VALUE:
                        probe["last_error"] = ctypes.get_last_error()
                        probe["write_handle_blocked"] = probe["last_error"] == 32
                    else:
                        k32.CloseHandle(h)
                return real_run_git(args, cwd, **kwargs)

            with mock.patch.object(worktree, "_run_git", side_effect=race_write_handle):
                created = worktree.create_subtask_worktree(repo, "tnowr", "s1")
            self.assertTrue(probe["attempted"])
            self.assertTrue(probe["write_handle_blocked"], f"expected WinError 32, got {probe['last_error']}")
            self.assertEqual(created["status"], "created")
            worktree.remove_subtask_worktree(repo, "tnowr", "s1", force=True, delete_branch=True)


if __name__ == "__main__":
    unittest.main()
