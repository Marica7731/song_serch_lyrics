import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (
    CommentSong,
    TimelineEvent,
    VideoPrecheck,
    _comment_source_drift_seconds,
    _extract_video_date,
    _extract_video_id,
    _format_video_section,
    _parse_timestamp_songs,
    _select_best_comment_songs,
)


class CommentSourceDriftTests(unittest.TestCase):
    def test_ignores_zero_source_time_for_compound_clips(self):
        self.assertIsNone(_comment_source_drift_seconds("0:12:29", "00:00:00:00"))

    def test_allows_hour_offset_between_comment_and_edl(self):
        self.assertEqual(_comment_source_drift_seconds("1:12:29", "00:12:29:00"), 0)

    def test_extracts_id_from_trailing_bracket_video_folder(self):
        name = "[20260628]【歌枠】お久しぶりに歌います〜！【清楚系_酢酸かのん】#vtuber[1ywlL3nRhl0]"
        self.assertEqual(_extract_video_id(name), "1ywlL3nRhl0")
        self.assertEqual(_extract_video_date(name), "2026-06-28")

    def test_selects_one_comment_source_instead_of_merging_multiple_comments(self):
        events = [
            TimelineEvent(idx, "Timeline 1", "videoid", "source.mp4", time, time, time, time)
            for idx, time in enumerate(["0:03:07", "0:10:55", "0:14:27", "0:22:03", "0:28:24"], 1)
        ]
        complete_source = [
            CommentSong("0:03:06", "SUN", "星野源", ""),
            CommentSong("0:10:54", "Mornin’ Bell", "稀羽すう", ""),
            CommentSong("0:14:26", "銀河鉄道999", "ゴダイゴ", ""),
            CommentSong("0:22:03", "雨傘", "TOKIO", ""),
            CommentSong("0:28:24", "Midtown Glow", "稀羽すう", ""),
        ]
        alternate_comment = [CommentSong("0:21:59", "雨傘", "TOKIO", "")]

        self.assertEqual(_select_best_comment_songs([alternate_comment, complete_source], events), complete_source)

    def test_parses_timestamp_before_song_index_without_truncating_minutes(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "08:53      01.  曖昧劣情Lover (Aimai Retsujou Lover) // 電ポルP (koyori)",
                        "17:48      02.  エイリアンズ (Aliens) // キリンジ (Kirinji)",
                        "26:16      03.  This Love // Angela Aki",
                        "1:03:30    08. 蝶々結び (Choucho Musubi) // Aimer",
                    ]
                )
            ]
        )

        self.assertEqual([song.time for song in songs], ["0:08:53", "0:17:48", "0:26:16", "1:03:30"])
        self.assertEqual([song.title for song in songs], ["曖昧劣情Lover", "エイリアンズ", "This Love", "蝶々結び"])
        self.assertEqual([song.artist for song in songs], ["電ポルP", "キリンジ", "Angela Aki", "Aimer"])

    def test_prompt_lists_source_time_before_record_reference(self):
        event = TimelineEvent(
            2,
            "Timeline 61",
            "videoid",
            "source.mp4",
            rec_in="0:34:03",
            rec_out="0:37:00",
            src_in="0:02:49",
            src_out="0:05:46",
        )
        section = "\n".join(
            _format_video_section(
                VideoPrecheck(
                    video_id="videoid",
                    date="2026-06-28",
                    folder_name="video",
                    expected_count=1,
                    local_file_count=1,
                    comment_song_count=1,
                    missing_artist_count=0,
                    decision="comment_ok",
                    reasons=[],
                    events=[event],
                    comment_songs=[CommentSong("0:02:49", "Song", "Artist", "")],
                )
            )
        )

        self.assertLess(section.index("EDL source in/out"), section.index("EDL record in/out"))
        self.assertIn("0:02:49 ~ 0:05:46", section)
        self.assertIn("0:34:03 ~ 0:37:00", section)


if __name__ == "__main__":
    unittest.main()
