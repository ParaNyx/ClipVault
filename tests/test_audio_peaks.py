"""Tests for audio-peak selection (tools/clip_common.pick_audio_peaks)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from clip_common import pick_audio_peaks


class TestPickAudioPeaks(unittest.TestCase):
    def test_silent_track_all_minus_inf_yields_nothing(self):
        vals = [(float(t), -999.0) for t in range(0, 60, 5)]
        self.assertEqual(pick_audio_peaks(vals, 60), [])

    def test_quiet_track_below_floor_yields_nothing(self):
        # Finite but essentially silent (max -70 dB): no usable peaks.
        vals = [(float(t), -70.0 - (t % 3)) for t in range(1, 60)]
        self.assertEqual(pick_audio_peaks(vals, 60), [])

    def test_constant_hum_yields_nothing(self):
        # Loud but flat: nothing stands 8 dB above the median.
        vals = [(float(t), -20.0 - (t % 2)) for t in range(1, 120)]
        self.assertEqual(pick_audio_peaks(vals, 120), [])

    def test_standout_spikes_picked_and_sorted(self):
        vals = [(float(t), -30.0) for t in range(1, 60)]
        vals += [(10.0, -5.0), (25.0, -8.0), (40.0, -28.0)]  # -28 < median+8 (-22)
        self.assertEqual(pick_audio_peaks(vals, 60), [10.0, 25.0])

    def test_separation_and_limit(self):
        vals = [(1.0, -30.0), (10.0, -5.0), (12.0, -6.0), (20.0, -7.0), (30.0, -9.0)]
        # median -9 -> floor -1: nothing qualifies... use spikes above floor instead
        vals += [(15.0, -2.0), (16.0, -3.0)]
        # quiet background pulls median down
        vals += [(float(t), -40.0) for t in range(32, 58)]
        picked = pick_audio_peaks(vals, 60, limit=2)
        self.assertEqual(len(picked), 2)
        self.assertTrue(all(abs(a - b) >= 5 for a, b in zip(picked, picked[1:])))

    def test_out_of_duration_ignored(self):
        vals = [(0.0, -1.0), (59.0, -2.0), (60.0, -1.0), (61.0, -1.0)]
        vals += [(float(t), -35.0) for t in range(1, 59)]
        self.assertEqual(pick_audio_peaks(vals, 60), [59.0])

    def test_avoid_skips_covered_peaks_and_fills_slot(self):
        # Loudest peak at 10s is within 3s of an existing frame at 11s and
        # must be skipped during selection; the next loudest (20s) fills in.
        vals = [(float(t), -35.0) for t in range(1, 60)]
        vals += [(10.0, -2.0), (20.0, -4.0)]
        self.assertEqual(pick_audio_peaks(vals, 60, limit=1, avoid=[11.0]), [20.0])
        self.assertEqual(pick_audio_peaks(vals, 60, limit=1), [10.0])

    def test_scaled_avoid_radius_and_separation(self):
        vals = [(float(t), -35.0) for t in range(1, 60)]
        vals += [(10.0, -2.0), (12.0, -3.0), (20.0, -4.0)]
        # Default 3s avoid radius: peaks at 10s and 12s are both within
        # 3s of the existing frame at 11s, leaving only 20s.
        self.assertEqual(pick_audio_peaks(vals, 60, limit=3, avoid=[11.0]), [20.0])
        # Scaled windows for short clips: 0.5s radius keeps both spikes,
        # 1.5s separation still spaces them apart.
        self.assertEqual(
            pick_audio_peaks(vals, 60, limit=3, avoid=[11.0],
                             avoid_radius=0.5, min_separation=1.5),
            [10.0, 12.0, 20.0])

    def test_empty_input(self):
        self.assertEqual(pick_audio_peaks([], 60), [])
        self.assertEqual(pick_audio_peaks(None, 60), [])


if __name__ == "__main__":
    unittest.main()
