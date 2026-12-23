"""Tests for v0.7.2: kernel-pinned exports directory identity across audit export publish (closes P2-1 TOCTOU)."""
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import audit as audit_mod
from audit import _pin_exports_dir, export_audit_bundle
from registry import Agent
from station import Station


def _make_redirect(link_path: Path, target_dir: Path) -> None:
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"mklink /J failed: {proc.stderr or proc.stdout}")
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


class TestV072PinnedExportPublish(unittest.TestCase):
    def test_p2_1_swap_attempted_right_before_os_replace_never_writes_outside(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "station"
            outside = base / "outside_target"
            outside.mkdir()
            Station.create(root)
            key = object()
            with Station(root, key) as st:
                st.registry.add(Agent("Dev", "manual", ["dev"], ["code"]))
                st.relay.submit("Dev", "P2-1-TOCTOU", "pinned publish test")

                exp_dir = st.root / "exports"
                swap_blocked_by_os = False
                ancestor_blocked_by_os = False

                if sys.platform == "win32":
                    real_publish = audit_mod._publish_staged_file_win

                    def _race_before_publish(src, dst):
                        nonlocal swap_blocked_by_os, ancestor_blocked_by_os
                        try:
                            shutil.rmtree(exp_dir)
                            _make_redirect(exp_dir, outside)
                        except OSError:
                            swap_blocked_by_os = True
                        try:
                            os.rename(st.root, base / "station_renamed_evil")
                        except OSError:
                            ancestor_blocked_by_os = True
                        return real_publish(src, dst)

                    with patch.object(audit_mod, "_publish_staged_file_win", side_effect=_race_before_publish):
                        res = export_audit_bundle(st, fmt="markdown")
                else:
                    real_link = os.link

                    def _race_before_link(src, dst, *args, **kwargs):
                        try:
                            shutil.rmtree(exp_dir)
                            _make_redirect(exp_dir, outside)
                        except OSError:
                            pass
                        return real_link(src, dst, *args, **kwargs)

                    with patch.object(audit_mod.os, "link", side_effect=_race_before_link):
                        try:
                            export_audit_bundle(st, fmt="markdown")
                        except (FileNotFoundError, ValueError):
                            # On POSIX, rmtree(exp_dir) unlinks the staged file inside the pinned dir_fd,
                            # so os.link(..., dst_dir_fd=dir_fd) fails closed without touching `outside`.
                            pass

                # Critical invariant on ALL platforms: external target receives ZERO writes!
                self.assertEqual(list(outside.iterdir()), [])
                self.assertEqual(list(st.root.glob(".audit_stage_*")), [])
                if sys.platform == "win32":
                    # On Windows, no-delete-share handle blocks both exports/ and ancestor rename/delete
                    self.assertTrue(swap_blocked_by_os)
                    self.assertTrue(ancestor_blocked_by_os)
                    self.assertTrue(Path(res["path"]).is_file())
                    self.assertEqual(Path(res["path"]).parent.resolve(), exp_dir.resolve())

    def test_p2_1_pin_exports_dir_rejects_redirected_junction_or_symlink(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "station"
            outside = base / "outside_target"
            outside.mkdir()
            Station.create(root)
            key = object()
            with Station(root, key) as st:
                exp_dir = st.root / "exports"
                shutil.rmtree(exp_dir)
                _make_redirect(exp_dir, outside)
                with self.assertRaises(ValueError):
                    with _pin_exports_dir(exp_dir):
                        pass
                with self.assertRaises(ValueError):
                    export_audit_bundle(st, fmt="json")
                self.assertEqual(list(outside.iterdir()), [])
                self.assertEqual(list(st.root.glob(".audit_stage_*")), [])


if __name__ == "__main__":
    unittest.main()
