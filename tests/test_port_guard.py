"""Tests for the duplicate-server port guard (tools/serve_index.py)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import serve_index
from serve_index import parse_vault_version, running_vault_version, vault_version_conflict


class TestParseVaultVersion(unittest.TestCase):
    def test_extracts_version_from_pill_text(self):
        body = "<span>Clip Vault v1.2.10</span>"
        self.assertEqual(parse_vault_version(body), "1.2.10")

    def test_no_pill_returns_none(self):
        self.assertIsNone(parse_vault_version("<html>something else</html>"))
        self.assertIsNone(parse_vault_version(""))


class TestVaultVersionConflict(unittest.TestCase):
    def test_nothing_running_is_no_conflict(self):
        self.assertFalse(vault_version_conflict(None, "1.3.2"))

    def test_same_version_is_no_conflict(self):
        self.assertFalse(vault_version_conflict("1.3.2", "1.3.2"))

    def test_different_version_conflicts(self):
        self.assertTrue(vault_version_conflict("1.2.10", "1.3.2"))

    def test_unrecognized_response_conflicts(self):
        self.assertTrue(vault_version_conflict("", "1.3.2"))


class _FakeResp:
    def __init__(self, body):
        self._body = body

    def read(self, _n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestRunningVaultVersion(unittest.TestCase):
    def test_returns_served_version(self):
        fake = lambda url, timeout=None: _FakeResp(b"Clip Vault v1.3.2 (you have v1.3.1)")
        with mock.patch.object(serve_index.urllib.request, "urlopen", fake):
            self.assertEqual(running_vault_version(8765), "1.3.2")

    def test_response_without_pill_returns_empty_string(self):
        fake = lambda url, timeout=None: _FakeResp(b"<html>not clipvault</html>")
        with mock.patch.object(serve_index.urllib.request, "urlopen", fake):
            self.assertEqual(running_vault_version(8765), "")

    def test_connection_failure_returns_none(self):
        def boom(url, timeout=None):
            raise OSError("connection refused")
        with mock.patch.object(serve_index.urllib.request, "urlopen", boom):
            self.assertIsNone(running_vault_version(8765))


if __name__ == "__main__":
    unittest.main()
