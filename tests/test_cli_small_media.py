from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
import sys
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.cli import _cleanup_ignored_rendered_slices, _delete_small_direct_videos


class SmallMediaDeletionTests(unittest.TestCase):
    def setUp(self):
        self.config = {"batch": {"exts": [".mkv", ".mp4"]}}

    def test_keeps_small_audio_only_container(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir) / "V1-0318_sample.mkv"
            media.write_bytes(b"audio")

            with mock.patch("app.cli._has_video_stream", return_value=False):
                deleted = _delete_small_direct_videos(
                    [temp_dir],
                    self.config,
                    max_mb=5,
                )

            self.assertEqual(deleted, [])
            self.assertTrue(media.is_file())

    def test_keeps_small_media_when_stream_probe_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir) / "V1-0318_sample.mkv"
            media.write_bytes(b"unknown")

            with mock.patch("app.cli._has_video_stream", return_value=None):
                deleted = _delete_small_direct_videos(
                    [temp_dir],
                    self.config,
                    max_mb=5,
                )

            self.assertEqual(deleted, [])
            self.assertTrue(media.is_file())

    def test_deletes_confirmed_small_video(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media = Path(temp_dir) / "V1-0318_sample.mp4"
            media.write_bytes(b"video")

            with mock.patch("app.cli._has_video_stream", return_value=True):
                deleted = _delete_small_direct_videos(
                    [temp_dir],
                    self.config,
                    max_mb=5,
                )

            self.assertEqual(deleted, [str(media)])
            self.assertFalse(media.exists())

    def test_render_cleanup_deletes_only_edl_ignored_event_from_complete_stable_folder(self):
        video_id = "n1IKEiOgZe4"
        with tempfile.TemporaryDirectory() as temp_dir:
            timeline_root = Path(temp_dir) / "timeline"
            audit_root = timeline_root / "comment_audit"
            audit_root.mkdir(parents=True)
            (audit_root / "precheck_latest.json").write_text(
                json.dumps({
                    "items": [{
                        "video_id": video_id,
                        "expected_count": 2,
                        "slice_decisions": [
                            {"event_number": 1, "decision": "needs_asr"},
                            {"event_number": 2, "decision": "ignored_small_slice"},
                        ],
                    }],
                }),
                encoding="utf-8",
            )
            root = Path(temp_dir) / "render"
            root.mkdir()
            folder = root / f"[2026-10-07][{video_id}]source name"
            other_folder = root / "[2026-10-07][abc123DEF45]other source"
            folder.mkdir()
            other_folder.mkdir()
            kept_part = folder / "V1-0001_valid.mp4"
            tiny_part = folder / "V1-0002_invalid.mp4"
            other_source = other_folder / "V1-0001_other.mp4"
            for file_path in (kept_part, tiny_part, other_source):
                file_path.write_bytes(b"small")
                os.utime(file_path, (1, 1))

            with (
                mock.patch("app.cli._has_video_stream", return_value=True),
                mock.patch("app.cli.time.time", return_value=100),
            ):
                result = _cleanup_ignored_rendered_slices(
                    timeline_root,
                    root,
                    self.config,
                    max_mb=5,
                    stable_seconds=8,
                )

            self.assertEqual([entry["path"] for entry in result["deleted"]], [str(tiny_part)])
            self.assertFalse(tiny_part.exists())
            self.assertTrue(kept_part.exists())
            self.assertTrue(other_source.exists())

    def test_render_cleanup_skips_incomplete_folder_without_deleting_anything(self):
        video_id = "n1IKEiOgZe4"
        with tempfile.TemporaryDirectory() as temp_dir:
            timeline_root = Path(temp_dir) / "timeline"
            audit_root = timeline_root / "comment_audit"
            audit_root.mkdir(parents=True)
            (audit_root / "precheck_latest.json").write_text(
                json.dumps({
                    "items": [{
                        "video_id": video_id,
                        "expected_count": 2,
                        "slice_decisions": [
                            {"event_number": 2, "decision": "ignored_small_slice"},
                        ],
                    }],
                }),
                encoding="utf-8",
            )
            root = Path(temp_dir) / "render"
            folder = root / f"[2026-10-07][{video_id}]source name"
            folder.mkdir(parents=True)
            tiny_part = folder / "V1-0002_invalid.mp4"
            tiny_part.write_bytes(b"small")

            result = _cleanup_ignored_rendered_slices(
                timeline_root,
                root,
                self.config,
                max_mb=5,
                stable_seconds=8,
            )

            self.assertEqual(result["deleted"], [])
            self.assertEqual(result["skipped"][0]["reason"], "render_parts_incomplete=1/2")
            self.assertTrue(tiny_part.exists())


if __name__ == "__main__":
    unittest.main()
