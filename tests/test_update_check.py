"""Unit tests for the update-checker version helpers in clip_common."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from clip_common import VERSION, is_newer_version, parse_version, pick_release_asset


class TestParseVersion(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(parse_version("1.1.5"), (1, 1, 5))

    def test_v_prefix(self):
        self.assertEqual(parse_version("v1.10.0"), (1, 10, 0))
        self.assertEqual(parse_version("V2.0"), (2, 0))

    def test_garbage(self):
        for bad in ("", "nightly", "v1.x.0", "1..2", None):
            self.assertIsNone(parse_version(bad), bad)


class TestIsNewer(unittest.TestCase):
    def test_newer(self):
        self.assertTrue(is_newer_version("v1.1.6", "1.1.5"))
        self.assertTrue(is_newer_version("v1.2.0", "1.1.5"))
        self.assertTrue(is_newer_version("v2.0.0", "1.1.5"))

    def test_not_newer(self):
        self.assertFalse(is_newer_version("v1.1.5", "1.1.5"))
        self.assertFalse(is_newer_version("v1.1.4", "1.1.5"))

    def test_numeric_not_lexical(self):
        # 10 > 9 numerically, even though "10" < "9" as text
        self.assertTrue(is_newer_version("v1.10.0", "1.9.9"))

    def test_shorter_padded_with_zeros(self):
        self.assertTrue(is_newer_version("1.2", "1.1.5"))
        self.assertFalse(is_newer_version("1.1", "1.1.0"))

    def test_default_current_is_version(self):
        self.assertFalse(is_newer_version("v" + VERSION, VERSION))
        self.assertTrue(is_newer_version("v99.0.0"))


class TestPickReleaseAsset(unittest.TestCase):
    ASSETS = [
        {"name": "ClipVault-v1.2.0.zip", "browser_download_url": "https://example.test/a.zip", "size": 123},
        {"name": "source.tar.gz", "browser_download_url": "https://example.test/b.tgz", "size": 456},
        {"name": "SHA256SUMS.txt", "browser_download_url": "https://example.test/c.txt", "size": 78},
    ]

    def test_picks_clipvault_zip(self):
        asset = pick_release_asset(self.ASSETS)
        self.assertEqual(asset["name"], "ClipVault-v1.2.0.zip")

    def test_case_insensitive(self):
        asset = pick_release_asset([{"name": "clipvault-v9.ZIP", "browser_download_url": "u"}])
        self.assertIsNotNone(asset)

    def test_none_when_no_zip(self):
        self.assertIsNone(pick_release_asset([]))
        self.assertIsNone(pick_release_asset(None))
        self.assertIsNone(pick_release_asset([{"name": "other.zip"}]))


if __name__ == "__main__":
    unittest.main()
