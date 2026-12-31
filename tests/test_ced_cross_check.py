#!/usr/bin/env python3
"""Unit tests for app.songfind.ced_cross_check."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.songfind.ced_cross_check import compare_intervals, parse_songlist_text  # noqa: E402


class TestCedCrossCheck(unittest.TestCase):
    def test_parse_songlist_text(self) -> None:
        text = """1. 01:00:55 - 01:04:13 すずめ / RADWIMPS
02:00-05:30 Lemon / 米津玄師
invalid line
"""
        songs = parse_songlist_text(text)
        self.assertEqual(len(songs), 2)
        self.assertEqual(songs[0]["start"], 3655.0)
        self.assertEqual(songs[0]["end"], 3853.0)
        self.assertEqual(songs[1]["start"], 120.0)

    def test_flags_missed_intro_truncation_and_missed_song(self) -> None:
        # Matches the real patterns from GPT's comparison report (suzume, Ahoy!!, missed main segment)
        songlist = [
            {"index": 1, "start": 3655.0, "end": 3853.0, "label": "すずめ"},
            {"index": 2, "start": 2000.0, "end": 2304.0, "label": "Ahoy!!"},
        ]
        ced_main = [
            {"index": 1, "start": 3614.4, "end": 3851.2},   # 40.6s earlier intro
            {"index": 2, "start": 2000.6, "end": 2208.0},   # truncated 96s before spoken bridge
            {"index": 3, "start": 5686.8, "end": 5921.8},   # unmatched main singing segment
        ]
        ced_short = [
            {"start": 2244.0, "end": 2301.0, "duration": 57.0},
        ]
        report = compare_intervals(songlist, ced_main, ced_short)
        self.assertEqual(report["paired_count"], 2)
        self.assertEqual(len(report["missed_song_candidates"]), 1)
        self.assertEqual(report["missed_song_candidates"][0]["index"], 3)
        self.assertEqual(len(report["intro_outro_diffs"]), 2)
        self.assertAlmostEqual(report["intro_outro_diffs"][0]["delta_start_sec"], -40.6, places=1)
        self.assertEqual(len(report["possible_spoken_truncations"]), 1)
        self.assertEqual(report["possible_spoken_truncations"][0]["song_index"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
