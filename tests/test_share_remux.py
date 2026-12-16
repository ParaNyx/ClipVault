"""H3 regression tests: share must never upload the original file.

Adapted from repro-143/A/drivers/h3_share.py: a browser-ready h264 MP4
with two audio tracks and private format metadata (comment/title) used to
be handed to the uploader byte-identical to the original. The uploader is
stubbed and copies whatever it was given, because the remux temp file is
deleted again once share_file returns.
"""
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import clip_common
import share


def _tool_or_none(name):
    found = shutil.which(name)
    if found:
        return found
    try:
        return clip_common.find_tool(name)
    except Exception:
        return None


TOOL_FFMPEG = _tool_or_none("ffmpeg")
TOOL_FFPROBE = _tool_or_none("ffprobe")


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _probe_full(path):
    r = subprocess.run([TOOL_FFPROBE, "-v", "error", "-show_entries",
                        "stream=index,codec_type,codec_name,width,height:format_tags:format=duration,format_name",
                        "-show_entries", "stream_tags", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise AssertionError(f"ffprobe failed on {path}: {r.stderr[-300:]}")
    return json.loads(r.stdout)


def _counts(probe):
    counts = {"video": 0, "audio": 0}
    for s in probe.get("streams", []):
        if s.get("codec_type") in counts:
            counts[s["codec_type"]] += 1
    return counts


def _format_tag_keys(probe):
    tags = (probe.get("format") or {}).get("tags") or {}
    return {str(k).lower() for k in tags}


class _CapturingUploader:
    def __init__(self, td):
        self.td = Path(td)
        self.calls = []

    def __call__(self, filepath, progress_cb=None):
        dest = self.td / f"captured-{len(self.calls)}.mp4"
        shutil.copyfile(filepath, dest)
        self.calls.append({"path": str(filepath), "copy": dest, "sha": _sha(dest)})
        return "https://files.catbox.moe/fake1234.mp4"


@unittest.skipUnless(TOOL_FFMPEG and TOOL_FFPROBE, "ffmpeg/ffprobe not found (PATH or find_tool)")
class TestShareRemux(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = Path(tempfile.mkdtemp(prefix="cv-share-remux-"))
        cls.src = cls.td / "shareme.mp4"
        cmd = [TOOL_FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
               "-f", "lavfi", "-i", "color=blue:s=320x180:r=30:d=3",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
               "-f", "lavfi", "-i", "sine=frequency=880:duration=3",
               "-map", "0:v", "-map", "1:a", "-map", "2:a",
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
               "-metadata", "comment=recorded on JOSH-PC C:/Users/realname",
               "-metadata", "title=MyPrivateClipTitle",
               "-metadata:s:a:0", "title=game", "-metadata:s:a:1", "title=mic",
               str(cls.src)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"share fixture build failed: {r.stderr[-400:]}")
        cls.src_probe = _probe_full(cls.src)
        cls.src_sha = _sha(cls.src)

        cls.silent = cls.td / "silent.mp4"
        cmd = [TOOL_FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
               "-f", "lavfi", "-i", "color=blue:s=320x180:r=30:d=2",
               "-map", "0:v",
               "-c:v", "libx264", "-pix_fmt", "yuv420p",
               "-metadata", "comment=recorded on JOSH-PC C:/Users/realname",
               "-metadata", "title=MyPrivateClipTitle",
               str(cls.silent)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"silent fixture build failed: {r.stderr[-400:]}")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.td, ignore_errors=True)

    def _share(self, src):
        uploader = _CapturingUploader(self.td)
        with mock.patch.object(share, "upload_catbox", uploader), \
                mock.patch.object(share, "_confirm_serves", lambda url, progress_cb=None: True):
            result = share.share_file(src)
        return result, uploader

    def test_browser_ready_share_remuxes_first_audio_only_and_strips_metadata(self):
        # Fixture sanity: the original really is browser-ready h264 MP4
        # with 2 audio tracks and the private tags the repro planted.
        self.assertEqual(_counts(self.src_probe), {"video": 1, "audio": 2})
        self.assertIn("comment", _format_tag_keys(self.src_probe))
        self.assertIn("title", _format_tag_keys(self.src_probe))

        result, uploader = self._share(self.src)
        self.assertEqual(len(uploader.calls), 1)
        captured = uploader.calls[0]
        self.assertNotEqual(captured["path"], str(self.src))
        self.assertNotEqual(captured["sha"], self.src_sha)
        self.assertFalse(result["compressed"])  # remux, not a re-encode
        self.assertEqual(result["size"], captured["copy"].stat().st_size)
        self.assertEqual(result["source_size"], self.src.stat().st_size)

        uploaded_probe = _probe_full(captured["copy"])
        self.assertEqual(_counts(uploaded_probe), {"video": 1, "audio": 1})
        video = [s for s in uploaded_probe["streams"] if s["codec_type"] == "video"][0]
        src_video = [s for s in self.src_probe["streams"] if s["codec_type"] == "video"][0]
        self.assertEqual(video["codec_name"], "h264")
        self.assertEqual((video.get("width"), video.get("height")),
                         (src_video.get("width"), src_video.get("height")))
        tag_keys = _format_tag_keys(uploaded_probe)
        self.assertNotIn("comment", tag_keys)
        self.assertNotIn("title", tag_keys)

    def test_no_audio_browser_ready_share_remuxes_video_only(self):
        result, uploader = self._share(self.silent)
        self.assertEqual(len(uploader.calls), 1)
        captured = uploader.calls[0]
        self.assertNotEqual(captured["path"], str(self.silent))
        self.assertNotEqual(captured["sha"], _sha(self.silent))
        uploaded_probe = _probe_full(captured["copy"])
        self.assertEqual(_counts(uploaded_probe), {"video": 1, "audio": 0})
        tag_keys = _format_tag_keys(uploaded_probe)
        self.assertNotIn("comment", tag_keys)
        self.assertNotIn("title", tag_keys)

    def test_corrupt_input_errors_without_calling_uploader(self):
        corrupt = self.td / "corrupt.mp4"
        corrupt.write_bytes(b"this is not a video file at all")
        uploader = _CapturingUploader(self.td)
        with mock.patch.object(share, "upload_catbox", uploader), \
                mock.patch.object(share, "_confirm_serves", lambda url, progress_cb=None: True):
            with self.assertRaises((RuntimeError, ValueError)):
                share.share_file(corrupt)
        self.assertEqual(uploader.calls, [])

    def test_non_browser_ready_mkv_share_uploads_clean_copy_not_original(self):
        mkv = self.td / "clip.mkv"
        cmd = [TOOL_FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
               "-f", "lavfi", "-i", "color=blue:s=320x180:r=30:d=2",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
               "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
               "-map", "0:v", "-map", "1:a", "-map", "2:a",
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
               "-metadata", "comment=recorded on JOSH-PC C:/Users/realname",
               "-metadata", "title=MyPrivateClipTitle",
               str(mkv)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        result, uploader = self._share(mkv)
        self.assertEqual(len(uploader.calls), 1)
        captured = uploader.calls[0]
        self.assertNotEqual(captured["path"], str(mkv))
        self.assertNotEqual(captured["sha"], _sha(mkv))
        uploaded_probe = _probe_full(captured["copy"])
        self.assertEqual(_counts(uploaded_probe), {"video": 1, "audio": 1})
        tag_keys = _format_tag_keys(uploaded_probe)
        self.assertNotIn("comment", tag_keys)
        self.assertNotIn("title", tag_keys)


if __name__ == "__main__":
    unittest.main()
