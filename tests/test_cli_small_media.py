from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
import sys
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.cli import _delete_small_direct_videos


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


if __name__ == "__main__":
    unittest.main()
