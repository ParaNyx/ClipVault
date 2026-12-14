"""Synthetic-media integration tests for frame/audio extraction tiers.

Generates tiny controlled clips with ffmpeg (digital silence, low
background noise with a loud burst at a known timestamp) and runs the
real extract_frames pipeline over them, asserting the tier + loudness
gate behavior end to end. This covers the real ffmpeg parsing path
that the pure unit tests fake. Skipped when ffmpeg/ffprobe or Pillow
are unavailable (CI installs them explicitly).
"""
import array
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _write_wav(path, seconds, burst_at=None, background=0.02, seed=42):
    sr = 44100
    rng = random.Random(seed)
    frames = array.array("h")
    for i in range(int(seconds * sr)):
        t = i / sr
        sample = rng.uniform(-background, background) if background else 0.0
        if burst_at is not None and burst_at <= t < burst_at + 1.0:
            sample += 0.85 * math.sin(2 * math.pi * 880 * t)
        sample = max(-1.0, min(1.0, sample))
        frames.append(int(sample * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(frames.tobytes())


def _mux(ffmpeg, wav_path, seconds, out_path):
    cmd = [ffmpeg, "-y", "-f", "lavfi", "-i", f"color=c=black:s=320x180:r=10:d={seconds}",
           "-i", str(wav_path), "-map", "0:v", "-map", "1:a",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-shortest", str(out_path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg mux failed: {r.stderr[-500:]}")


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe not on PATH")
@unittest.skipUnless(__import__("importlib.util", fromlist=["util"]).find_spec("PIL"),
                     "Pillow not installed")
class TestSyntheticMediaTiers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="cv-synth-"))
        cls.inbox = cls.tmp / "inbox"
        cls.inbox.mkdir()
        _write_wav(cls.tmp / "silent.wav", 20, background=0.0)
        _write_wav(cls.tmp / "burst.wav", 28, burst_at=13.5)
        _write_wav(cls.tmp / "short.wav", 10, burst_at=5.0)
        _mux(FFMPEG, cls.tmp / "silent.wav", 20, cls.inbox / "silent20.mp4")
        _mux(FFMPEG, cls.tmp / "burst.wav", 28, cls.inbox / "burst28.mp4")
        _mux(FFMPEG, cls.tmp / "short.wav", 10, cls.inbox / "short10.mp4")
        env = dict(os.environ)
        env["PATH"] = str(Path(FFMPEG).parent) + os.pathsep + env.get("PATH", "")
        r = subprocess.run([sys.executable, str(TOOLS / "extract_frames.py"),
                            "--inbox", str(cls.inbox), "--workdir", str(cls.tmp / "work"),
                            "--min-age-sec", "0"],
                           capture_output=True, text=True, timeout=600, env=env)
        if r.returncode != 0:
            raise RuntimeError(f"extract_frames failed: {r.stdout[-500:]} {r.stderr[-500:]}")
        meta = json.loads((cls.tmp / "work" / "meta.json").read_text(encoding="utf-8"))
        cls.by_name = {Path(m["name"]).stem: m for m in meta}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _extra_timestamps(self, name, duration):
        out = []
        for lab in self.by_name[name].get("extra_frames") or []:
            if lab.startswith("a"):
                out.append(float(lab[1:]))
            else:
                out.append(duration * int(lab) / 100.0)
        return out

    def test_silent_mid_clip_gets_dense_but_no_audio_frames(self):
        extra = self.by_name["silent20"].get("extra_frames") or []
        self.assertIn("50", extra)
        self.assertFalse([lab for lab in extra if lab.startswith("a")], extra)

    def test_burst_mid_clip_gets_extra_frame_near_burst(self):
        extra = self.by_name["burst28"].get("extra_frames") or []
        self.assertTrue(extra)
        stamps = self._extra_timestamps("burst28", 28)
        self.assertTrue(any(abs(t - 13.5) <= 2.5 for t in stamps),
                        f"no extra frame near the 13.5s burst: {list(zip(extra, stamps))}")

    def test_short_clip_gets_dense_frames_no_audio(self):
        extra = self.by_name["short10"].get("extra_frames") or []
        self.assertTrue(extra)
        self.assertFalse([lab for lab in extra if lab.startswith("a")], extra)


if __name__ == "__main__":
    unittest.main()
