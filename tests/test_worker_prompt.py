"""Guard tests for sorter prompt wording (tools/WORKER.md)."""
import unittest
from pathlib import Path

WORKER = Path(__file__).resolve().parent.parent / "tools" / "WORKER.md"


class TestWorkerPrompt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKER.read_text(encoding="utf-8")

    def test_long_clip_description_nudge_present(self):
        self.assertIn("aim for 25-32 words", self.text)
        self.assertIn("stay under 35 words", self.text)

    def test_dense_pass_mandatory_for_every_clip(self):
        self.assertIn("For every clip this dense pass is mandatory", self.text)

    def test_redescribe_mode_present(self):
        self.assertIn("Redescribe mode", self.text)
        self.assertIn("redescribe-decisions.json", self.text)


if __name__ == "__main__":
    unittest.main()
