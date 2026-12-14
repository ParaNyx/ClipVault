"""Tests for move_file transient-lock retry (tools/clip_common.py)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import clip_common


class TestMoveFileLockRetry(unittest.TestCase):
    def test_retries_then_succeeds_when_lock_clears(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "clip.mp4"
            src.write_bytes(b"data")
            dest = Path(td) / "dest" / "clip.mp4"
            real_rename = Path.rename
            attempts = {"n": 0}

            def flaky(self_path, target):
                attempts["n"] += 1
                if attempts["n"] <= 2:
                    raise PermissionError(13, "Permission denied")
                return real_rename(self_path, target)

            with mock.patch.object(Path, "rename", flaky), \
                 mock.patch.object(clip_common.time, "sleep", lambda s: None):
                clip_common.move_file(src, dest)
            self.assertTrue(dest.is_file())
            self.assertEqual(attempts["n"], 3)

    def test_persistent_lock_raises_friendly_error(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "clip.mp4"
            src.write_bytes(b"data")
            dest = Path(td) / "dest" / "clip.mp4"

            def always_locked(self_path, target):
                raise PermissionError(32, "The process cannot access the file")

            sleeps = []
            with mock.patch.object(Path, "rename", always_locked), \
                 mock.patch.object(clip_common.time, "sleep", sleeps.append):
                with self.assertRaises(PermissionError) as cm:
                    clip_common.move_file(src, dest)
            self.assertIn("in use by another program", str(cm.exception))
            self.assertTrue(src.is_file())
            self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()
