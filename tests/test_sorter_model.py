"""Tests for sorter model resolution (tools/serve_index.py)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from serve_index import SORTER_MODEL_PREFERENCES, pick_sorter_model


class TestPickSorterModel(unittest.TestCase):
    def test_env_override_wins_even_if_unavailable(self):
        model, source = pick_sorter_model("anthropic/claude-sonnet-5-5", [])
        self.assertEqual((model, source), ("anthropic/claude-sonnet-5-5", "env"))

    def test_env_sentinels_mean_user_default(self):
        for sentinel in ("default", "none", "user", " DEFAULT "):
            model, source = pick_sorter_model(
                sentinel, ["opencode/minimax-m3-free"])
            self.assertEqual((model, source), (None, "default"), sentinel)

    def test_preference_order_intersected_with_available(self):
        available = ["opencode/mimo-v2.5-free", "opencode/minimax-m3-free"]
        model, source = pick_sorter_model("", available)
        # minimax is first in the preference list, mimo second
        self.assertEqual((model, source), ("opencode/minimax-m3-free", "auto"))

    def test_skips_unavailable_preferences(self):
        model, source = pick_sorter_model("", ["opencode/kimi-k2.5-free"])
        self.assertEqual((model, source), ("opencode/kimi-k2.5-free", "auto"))

    def test_no_match_falls_back_to_default(self):
        model, source = pick_sorter_model("", ["opencode/big-pickle", "someone/text-only"])
        self.assertEqual((model, source), (None, "default"))

    def test_preferences_exclude_text_only_big_pickle(self):
        # Big Pickle is text-only (models.dev modalities: ["text"]) and
        # therefore can never be a sorter candidate.
        self.assertNotIn("opencode/big-pickle", SORTER_MODEL_PREFERENCES)
        for cand in SORTER_MODEL_PREFERENCES:
            self.assertTrue(cand.startswith("opencode/"), cand)


if __name__ == "__main__":
    unittest.main()
