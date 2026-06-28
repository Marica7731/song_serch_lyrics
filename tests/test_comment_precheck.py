import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import _comment_source_drift_seconds


class CommentSourceDriftTests(unittest.TestCase):
    def test_ignores_zero_source_time_for_compound_clips(self):
        self.assertIsNone(_comment_source_drift_seconds("0:12:29", "00:00:00:00"))

    def test_allows_hour_offset_between_comment_and_edl(self):
        self.assertEqual(_comment_source_drift_seconds("1:12:29", "00:12:29:00"), 0)


if __name__ == "__main__":
    unittest.main()
