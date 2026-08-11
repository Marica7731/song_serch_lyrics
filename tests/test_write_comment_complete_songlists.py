import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
write_songlists = MODULE.write_songlists


class WriteCommentCompleteSonglistsTests(unittest.TestCase):
    def test_main_returns_nonzero_when_any_result_is_blocked(self):
        stdout = io.StringIO()
        with (
            patch.object(
                MODULE,
                "write_songlists",
                return_value=[
                    {"video_id": "complete", "blocked": False, "written": True},
                    {"video_id": "pending", "blocked": True, "written": False},
                ],
            ),
            patch.object(MODULE.sys, "argv", [str(SCRIPT_PATH), "precheck.json", "--video-id", "pending"]),
            contextlib.redirect_stdout(stdout),
        ):
            code = MODULE.main()

        self.assertEqual(code, 2)
        self.assertTrue(json.loads(stdout.getvalue())["written"][1]["blocked"])

    def test_cli_subprocess_returns_nonzero_for_blocked_video(self):
        video_id = "abc123DEF45"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "Timeline 1.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "Heading\nFPS\t60\n\nColumn\nName\tSource File Path\tDisplay Name\n\nData\n"
                f"[2026-07-25][{video_id}]source.mp4\t\t[{video_id}]source.mp4\n",
                encoding="utf-8",
            )
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps(
                    {
                        "root_dir": str(root),
                        "items": [
                            {
                                "video_id": video_id,
                                "date": "2026-07-25",
                                "expected_count": 1,
                                "slice_decisions": [
                                    {
                                        "event_number": 1,
                                        "source_in": "0:00:00",
                                        "source_out": "0:01:00",
                                        "song": "",
                                        "artist": "",
                                        "decision": "needs_asr",
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    str(precheck),
                    "--video-id",
                    video_id,
                    "--root-dir",
                    str(root),
                    "--output-dir",
                    str(root),
                    "--info-dir",
                    str(root),
                    "--overwrite",
                ],
                cwd=SCRIPT_PATH.parents[1],
                capture_output=True,
                text=False,
                timeout=20,
                check=False,
            )

        stderr = completed.stderr.decode("utf-8", errors="replace")
        stdout = completed.stdout.decode("utf-8", errors="replace")
        self.assertEqual(completed.returncode, 2, stderr)
        self.assertTrue(json.loads(stdout)["written"][0]["blocked"])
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
        self.assertEqual(text.count("\n## "), 3)
        self.assertIn("## 主歌单\n\n```text", text)
        self.assertIn("## 开始时间版索引", text)
        self.assertIn("## 起止时间版索引", text)
        self.assertIn("01. Song - Artist", text)
        self.assertIn("0:12:34 01. Song / Artist", text)
        self.assertIn("0:12:34 ~ 0:16:40 01. Song / Artist", text)
        self.assertNotIn("独立核验证据", text)
        self.assertNotIn("https://example.com/song", text)
        self.assertNotIn("Timeline 1.ale", text)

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
            3,
            "只保留三个固定歌单二级标题；视频 section 身份由一级标题中的方括号 ID 判定",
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

    def test_blocks_unverified_artist_as_pending(self):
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

        with self.assertRaisesRegex(ValueError, "尚未完成 ASR/联网核验"):
            render_songlist(item, [], date="2026-07-25", channel="")

    def test_refuses_pending_row_even_when_legacy_flag_is_allowed(self):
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

        with self.assertRaisesRegex(ValueError, "不会生成不完整歌单"):
            render_songlist(
                item,
                events,
                date="2026-07-25",
                channel="Example Channel",
                allow_unconfirmed=True,
            )

    def test_renders_explicit_unconfirmed_row_when_allowed(self):
        item = {
            "video_id": "abc123DEF45",
            "folder_name": "",
            "expected_count": 1,
            "decision": "needs_title_review",
            "slice_decisions": [
                {
                    "event_number": 7,
                    "source_in": "0:12:34",
                    "source_out": "0:16:40",
                    "song": "",
                    "artist": "",
                    "decision": "final_unconfirmed",
                    "status": "final_unconfirmed",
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
        self.assertIn("0:12:34 01. 未确认 / 未确认", text)
        self.assertNotIn("候选 未填写 / 未填写", text)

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
        self.assertNotIn("独立来源证据核验", text)
        self.assertNotIn("https://www.youtube.com/watch?v=example", text)

    def test_batch_write_isolates_pending_video_without_blocking_complete_video(self):
        first_id = "abc123DEF45"
        second_id = "xyz987LMN01"
        first_event = TimelineEvent(
            1,
            "Timeline 1",
            first_id,
            "source.mp4",
            "0:00:00",
            "0:04:06",
            "0:12:34",
            "0:16:40",
        )
        second_event = TimelineEvent(
            2,
            "Timeline 1",
            second_id,
            "source.mp4",
            "0:04:06",
            "0:08:12",
            "0:20:00",
            "0:24:06",
        )
        payload = {
            "root_dir": ".",
            "items": [
                {
                    "video_id": first_id,
                    "date": "2026-07-25",
                    "expected_count": 1,
                    "slice_decisions": [
                        {
                            "event_number": 1,
                            "source_in": "0:12:34",
                            "source_out": "0:16:40",
                            "song": "Song",
                            "artist": "Artist",
                            "decision": "verified_source",
                            "evidence": "https://example.com/song",
                        }
                    ],
                },
                {
                    "video_id": second_id,
                    "date": "2026-07-25",
                    "expected_count": 1,
                    "slice_decisions": [
                        {
                            "event_number": 2,
                            "source_in": "0:20:00",
                            "source_out": "0:24:06",
                            "song": "",
                            "artist": "",
                            "decision": "needs_asr",
                        }
                    ],
                },
            ],
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            precheck = root / "precheck.json"
            precheck.write_text(json.dumps(payload), encoding="utf-8")
            first_path = root / f"歌单_[2026-07-25][{first_id}]_VTuber.md"
            with (
                patch.object(MODULE, "_resolve_timeline_pairs", return_value=[]),
                patch.object(
                    MODULE,
                    "_group_all_timeline_pairs",
                    return_value={first_id: [first_event], second_id: [second_event]},
                ),
            ):
                results = write_songlists(
                    precheck,
                    [first_id, second_id],
                    root_dir=root,
                    output_dir=root,
                    info_dir=root,
                    allow_unconfirmed=True,
                )
            self.assertTrue(first_path.exists())
            self.assertEqual([result["blocked"] for result in results], [False, True])
            self.assertIn("不会生成不完整歌单", results[1]["reason"])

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

        with self.assertRaisesRegex(ValueError, "尚未完成 ASR/联网核验"):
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
