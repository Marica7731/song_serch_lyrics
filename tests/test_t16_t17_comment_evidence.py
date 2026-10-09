import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.cli import _base_parser, _build_edl_timeline_text, _load_biliup_context_json
from app.songfind.comment_precheck import _parse_timestamp_songs


class T16T17CommentEvidenceTests(unittest.TestCase):
    def test_dated_announcements_do_not_inherit_last_song_timestamp(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "1:53:31 プラチナ / 坂本真綾",
                        "※次回の配信は、10/11(日)22時～定期配信！弾き語り",
                        "※10月21日(水)は翠雨しのの誕生日です！",
                        "※10/31(土)『はじまりとその先を紡ぐ歌枠リレー』に出演します",
                        "※11/21(土) LightUpNotes音楽フェスに出演します",
                    ]
                )
            ]
        )

        self.assertEqual(
            [(song.time, song.title, song.artist) for song in songs],
            [("1:53:31", "プラチナ", "坂本真綾")],
        )

    def test_unmapped_comment_is_exposed_separately_without_edl_part_mapping(self):
        video_id = "ca-xFSA7cbA"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 17.ale").write_text("fixture", encoding="utf-8")
            (root / "Timeline 17.edl").write_text("fixture", encoding="utf-8")
            audit_dir = root / "comment_audit"
            audit_dir.mkdir()
            (audit_dir / f"{video_id}.raw_vs_parser.json").write_text(
                json.dumps(
                    {
                        "video_id": video_id,
                        "slice_decisions": [
                            {
                                "event_number": 53,
                                "song": "ないものねだり",
                                "artist": "KANA-BOON",
                                "decision": "use_comment",
                            }
                        ],
                        "code_extra_comments": [
                            {
                                "time": "1:26:50",
                                "title": "盛者必衰の理、お断り",
                                "artist": "KANA-BOON",
                                "reason": "接近某个 EDL source out，未唯一映射",
                                "raw": "01:26:50 14. 盛者必衰の理、お断り / KANA-BOON",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            ale_rows = [{"Name": f"[2026-10-09][{video_id}] source.mp4"}]
            events = [
                {
                    "index": 53,
                    "src_in_timecode": "00:00:00:00",
                    "src_out_timecode": "00:00:10:00",
                }
            ]
            with mock.patch(
                "scripts.materialize_edl_audio_slices.parse_ale_rows", return_value=ale_rows
            ), mock.patch(
                "scripts.materialize_edl_audio_slices.timecode_to_seconds", side_effect=[0, 10]
            ), mock.patch(
                "app.songfind.comment_precheck.parse_edl_events", return_value=events
            ), mock.patch(
                "app.songfind.comment_precheck.parse_ale_frame_rate", return_value=60
            ):
                text = _build_edl_timeline_text(root, [video_id])

        self.assertIn("| V1-0053 |", text)
        self.assertIn("ないものねだり / KANA-BOON", text)
        self.assertIn("未映射到 EDL 的评论候选（低置信度，不得直接绑定分 P）", text)
        self.assertIn("1:26:50 盛者必衰の理、お断り / KANA-BOON", text)
        self.assertIn("未唯一映射", text)
        self.assertNotRegex(text, r"\| V1-0053 \|[^\n]*盛者必衰")

    def test_mapped_comment_is_not_repeated_as_unmapped_candidate(self):
        video_id = "HzZZweAN71Q"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 16.ale").write_text("fixture", encoding="utf-8")
            (root / "Timeline 16.edl").write_text("fixture", encoding="utf-8")
            audit_dir = root / "comment_audit"
            audit_dir.mkdir()
            (audit_dir / f"{video_id}.raw_vs_parser.json").write_text(
                json.dumps(
                    {
                        "video_id": video_id,
                        "slice_decisions": [
                            {
                                "event_number": 40,
                                "song": "プラチナ",
                                "artist": "坂本真綾",
                                "decision": "use_comment",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (audit_dir / "precheck_latest.json").write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "video_id": video_id,
                                "extra_comments": [
                                    {
                                        "time": "1:53:31",
                                        "title": "プラチナ",
                                        "artist": "坂本真綾",
                                        "reason": "未匹配到任何 EDL source 起点",
                                    }
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            ale_rows = [{"Name": f"[2026-10-09][{video_id}] source.mp4"}]
            events = [
                {
                    "index": 40,
                    "src_in_timecode": "00:00:00:00",
                    "src_out_timecode": "00:00:10:00",
                }
            ]
            with mock.patch(
                "scripts.materialize_edl_audio_slices.parse_ale_rows", return_value=ale_rows
            ), mock.patch(
                "scripts.materialize_edl_audio_slices.timecode_to_seconds", side_effect=[0, 10]
            ), mock.patch(
                "app.songfind.comment_precheck.parse_edl_events", return_value=events
            ), mock.patch(
                "app.songfind.comment_precheck.parse_ale_frame_rate", return_value=60
            ):
                text = _build_edl_timeline_text(root, [video_id])

        self.assertIn("| V1-0040 |", text)
        self.assertIn("プラチナ / 坂本真綾", text)
        self.assertNotIn("1:53:31 プラチナ / 坂本真綾", text)

    def test_merge_cli_accepts_multiple_timelines_and_mcp_context_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            context_path = root / "context.json"
            context_path.write_text(
                json.dumps(
                    {
                        "result": {
                            "structuredContent": {
                                "items": [{"video_id": "abc123DEF45"}],
                                "naming_prompt": "actual Biliup naming context",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            context = _load_biliup_context_json(context_path)
            args = _base_parser().parse_args(
                [
                    "merge-gpt-prompt",
                    "asr.txt",
                    "--timeline-root",
                    "timeline16",
                    "--timeline-root",
                    "timeline17",
                    "--biliup-context-json",
                    str(context_path),
                ]
            )

        self.assertEqual(context["items"][0]["video_id"], "abc123DEF45")
        self.assertEqual(args.timeline_root, ["timeline16", "timeline17"])
        self.assertEqual(args.biliup_context_json, str(context_path))


if __name__ == "__main__":
    unittest.main()
