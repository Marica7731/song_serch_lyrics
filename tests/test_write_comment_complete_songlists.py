import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import TimelineEvent

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "write_comment_complete_songlists.py"
SPEC = importlib.util.spec_from_file_location("write_comment_complete_songlists", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
_format_date = MODULE._format_date
_display_name = MODULE._display_name
render_songlist = MODULE.render_songlist


class WriteCommentCompleteSonglistsTests(unittest.TestCase):
    def test_formats_compact_upload_date(self):
        self.assertEqual(_format_date("20260725"), "2026-07-25")
        self.assertEqual(_format_date("2026-07-25"), "2026-07-25")
        self.assertEqual(_format_date(""), "")

    def test_extracts_channel_name_from_video_folder(self):
        item = {
            "folder_name": "[2026-07-25][abc123DEF45]稀羽すう - Suu Usuwa -【 #歌枠 】昼下がり",
        }

        self.assertEqual(_display_name(item, ""), "稀羽すう - Suu Usuwa -")
        self.assertEqual(_display_name(item, "Official Channel"), "Official Channel")
        self.assertEqual(
            _display_name({}, "", "[2026-07-25][abc123DEF45]稀羽すう【歌枠】"),
            "稀羽すう",
        )

    def test_renders_three_matching_song_blocks(self):
        item = {
            "video_id": "abc123DEF45",
            "folder_name": "",
            "expected_count": 1,
            "decision": "verified_complete",
            "slice_decisions": [
                {
                    "event_number": 7,
                    "source_in": "0:12:34",
                    "source_out": "0:16:40",
                    "song": "Song",
                    "artist": "Artist",
                    "decision": "verified_source",
                    "evidence": "https://example.com/song",
                }
            ],
        }
        events = [
            TimelineEvent(
                7,
                "Timeline 1",
                "abc123DEF45",
                "source.mp4",
                "0:00:00",
                "0:04:06",
                "0:12:34",
                "0:16:40",
            )
        ]

        filename, text = render_songlist(
            item,
            events,
            date="2026-07-25",
            channel="Example Channel",
        )

        self.assertEqual(filename, "歌单_[2026-07-25][abc123DEF45]_VTuber.md")
        self.assertEqual(text.count("```text"), 3)
        self.assertEqual(text.count("\n## "), 1)
        self.assertIn("命名用歌单：\n\n```text", text)
        self.assertIn("### 开始时间索引", text)
        self.assertIn("### 起止时间索引", text)
        self.assertIn("01. Song - Artist", text)
        self.assertIn("0:12:34 01. Song / Artist", text)
        self.assertIn("0:12:34 ~ 0:16:40 01. Song / Artist", text)
        self.assertIn("### 独立核验证据", text)
        self.assertIn(
            "- 01. Song / Artist | https://example.com/song",
            text,
        )
        self.assertIn("`Timeline 1.ale` + `Timeline 1.edl`，事件 #7", text)

    def test_avoids_biliup_false_multi_section_video_id(self):
        item = {
            "video_id": "abc123DEF45",
            "folder_name": "",
            "expected_count": 1,
            "decision": "verified_complete",
            "slice_decisions": [
                {
                    "event_number": 7,
                    "source_in": "0:12:34",
                    "source_out": "0:16:40",
                    "song": "Kilimanjaro",
                    "artist": "Artist",
                    "decision": "verified_source",
                    "evidence": "https://example.com/kilimanjaro",
                }
            ],
        }
        events = [
            TimelineEvent(
                7,
                "Timeline 1",
                "abc123DEF45",
                "source.mp4",
                "0:00:00",
                "0:04:06",
                "0:12:34",
                "0:16:40",
            )
        ]

        _filename, text = render_songlist(
            item,
            events,
            date="2026-07-25",
            channel="Example Channel",
        )

        self.assertEqual(
            text.count("\n## "),
            1,
            "仅保留一个二级标题，避免 11 字符歌名被 biliup 误判为多视频 section ID",
        )
        self.assertIn("01. Kilimanjaro - Artist", text)

    def test_rejects_non_complete_item(self):
        item = {
            "video_id": "abc123DEF45",
            "expected_count": 1,
            "decision": "needs_asr",
            "slice_decisions": [],
        }

        with self.assertRaisesRegex(ValueError, "rows 0 != expected 1"):
            render_songlist(item, [], date="2026-07-25", channel="")

    def test_rejects_unresolved_artist(self):
        item = {
            "video_id": "abc123DEF45",
            "expected_count": 1,
            "decision": "comment_candidate_complete",
            "slice_decisions": [
                {
                    "source_in": "0:12:34",
                    "source_out": "0:16:40",
                    "song": "Song",
                    "artist": "未記載",
                    "decision": "use_comment",
                }
            ],
        }

        with self.assertRaisesRegex(ValueError, "歌名或歌手未确认"):
            render_songlist(item, [], date="2026-07-25", channel="")

    def test_renders_explicit_unconfirmed_row_when_allowed(self):
        item = {
            "video_id": "abc123DEF45",
            "folder_name": "",
            "expected_count": 1,
            "decision": "needs_asr",
            "slice_decisions": [
                {
                    "event_number": 7,
                    "source_in": "0:12:34",
                    "source_out": "0:16:40",
                    "song": "",
                    "artist": "",
                    "decision": "needs_asr",
                }
            ],
        }
        events = [
            TimelineEvent(
                7,
                "Timeline 1",
                "abc123DEF45",
                "source.mp4",
                "0:00:00",
                "0:04:06",
                "0:12:34",
                "0:16:40",
            )
        ]

        _filename, text = render_songlist(
            item,
            events,
            date="2026-07-25",
            channel="Example Channel",
            allow_unconfirmed=True,
        )

        self.assertIn("01. 未确认 - 未确认", text)
        self.assertIn(
            "EDL 事件 #7，`0:12:34 ~ 0:16:40`：歌名或歌手未确认。",
            text,
        )
        self.assertIn("无法唯一确认的字段明确写为 `未确认`", text)

    def test_renders_verified_asr_completion(self):
        item = {
            "video_id": "abc123DEF45",
            "folder_name": "",
            "expected_count": 1,
            "decision": "needs_asr",
            "slice_decisions": [
                {
                    "event_number": 7,
                    "source_in": "0:12:34",
                    "source_out": "0:16:40",
                    "song": "DAYBREAK FRONTLINE",
                    "artist": "Orangestar feat.IA",
                    "decision": "verified_asr",
                    "evidence": "https://www.youtube.com/watch?v=example",
                }
            ],
        }
        events = [
            TimelineEvent(
                7,
                "Timeline 1",
                "abc123DEF45",
                "source.mp4",
                "0:00:00",
                "0:04:06",
                "0:12:34",
                "0:16:40",
            )
        ]

        _filename, text = render_songlist(
            item,
            events,
            date="2026-07-25",
            channel="Example Channel",
            allow_needs_asr=True,
        )

        self.assertIn("01. DAYBREAK FRONTLINE - Orangestar feat.IA", text)
        self.assertIn("独立来源证据核验", text)

    def test_rejects_complete_comment_candidate_without_independent_evidence(self):
        item = {
            "video_id": "abc123DEF45",
            "expected_count": 1,
            "decision": "comment_candidate_complete",
            "slice_decisions": [
                {
                    "source_in": "0:12:34",
                    "source_out": "0:16:40",
                    "song": "Song",
                    "artist": "Artist",
                    "decision": "use_comment",
                }
            ],
        }

        with self.assertRaisesRegex(ValueError, "缺少独立核验证据"):
            render_songlist(item, [], date="2026-07-25", channel="")

    def test_rejects_verified_synth_song_without_voice(self):
        item = {
            "video_id": "abc123DEF45",
            "expected_count": 1,
            "decision": "verified_complete",
            "slice_decisions": [
                {
                    "source_in": "0:12:34",
                    "source_out": "0:16:40",
                    "song": "DAYBREAK FRONTLINE",
                    "artist": "Orangestar",
                    "decision": "verified_source",
                    "evidence": "https://example.com/daybreak-frontline",
                }
            ],
        }

        with self.assertRaisesRegex(ValueError, "P主 feat.音源"):
            render_songlist(item, [], date="2026-07-25", channel="")


if __name__ == "__main__":
    unittest.main()
