from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.media.original_video_visual_evidence import (
    extract_direct_original_video_evidence,
    extract_edl_original_video_evidence,
)
from app.media.video_screenshots import extract_video_screenshots_for_range
from scripts import extract_edl_original_video_evidence as evidence_cli


class OriginalVideoVisualEvidenceTests(unittest.TestCase):
    @staticmethod
    def _write_timeline_pair(root: Path, source: Path, video_id: str) -> None:
        stem = "Timeline 18"
        (root / f"{stem}.edl").write_text(
            "005 AX V C 00:43:20:00 00:45:45:00 00:00:00:00 00:02:25:00\n",
            encoding="utf-8",
        )
        (root / f"{stem}.ale").write_text(
            "Heading\nFPS\t60\n\nColumn\n"
            "Name\tSource File Path\tDisplay Name\n\nData\n"
            f"[2026-10-10][{video_id}]source.mp4\t{source}\tsource\n",
            encoding="utf-8",
        )

    def test_range_capture_uses_original_path_and_absolute_source_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "original.mp4"
            source.write_bytes(b"source")
            output = root / "frames"
            calls: list[list[str]] = []

            def fake_run(command, **kwargs):
                calls.append(command)
                Path(command[-1]).write_bytes(b"jpeg")
                return mock.Mock(returncode=0)

            with mock.patch("app.media.video_screenshots.subprocess.run", side_effect=fake_run):
                screenshots = extract_video_screenshots_for_range(
                    str(source),
                    output,
                    start_seconds=100,
                    duration_seconds=10,
                    interval_sec=40,
                    max_samples=12,
                    name_prefix="event-0005",
                    ffmpeg_path="ffmpeg-test",
                )

            self.assertEqual(len(screenshots), 4)
            self.assertTrue(all("ffmpeg-test" == command[0] for command in calls))
            self.assertTrue(all(str(source) in command for command in calls))
            seek_values = [float(command[command.index("-ss") + 1]) for command in calls]
            self.assertEqual(seek_values, [100.0, 102.0, 105.0, 108.0])
            self.assertTrue(all("event-0005" in Path(command[-1]).name for command in calls))

    def test_edl_evidence_manifest_uses_original_source_and_event_key(self):
        video_id = "xa8nwPEI7h4"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "original.mp4"
            source.write_bytes(b"original")
            self._write_timeline_pair(root, source, video_id)
            output = root / "evidence"
            frames = [str(output / video_id / "Timeline 18" / "event-0005" / "frame.jpg")]
            with mock.patch.dict(
                sys.modules,
                {"app.songfind.comment_precheck": None, "scripts.materialize_edl_audio_slices": None},
            ), mock.patch(
                "app.media.original_video_visual_evidence.shutil.which",
                return_value="ffmpeg-test",
            ), mock.patch(
                "app.media.original_video_visual_evidence.extract_video_screenshots_for_range",
                return_value=frames,
            ) as capture:
                report = extract_edl_original_video_evidence(
                    root,
                    output,
                    video_ids=[video_id],
                    event_numbers=[5],
                )

            capture.assert_called_once()
            self.assertEqual(capture.call_args.args[0], str(source))
            manifest = json.loads((output / "original_video_visual_evidence.json").read_text(encoding="utf-8"))
            event = manifest["events"][0]
            self.assertEqual(report["status"], "complete")
            self.assertEqual((event["video_id"], event["event_number"]), (video_id, 5))
            self.assertEqual(event["timeline"], "Timeline 18")
            self.assertEqual(event["source_video"], str(source))
            self.assertEqual(event["source_start_seconds"], 2600.0)
            self.assertEqual(event["source_duration_seconds"], 145.0)
            self.assertEqual(event["screenshot_paths"], frames)
            self.assertIn("audio slices", manifest["excluded_inputs"])
            self.assertNotIn("ASR slices", manifest["excluded_inputs"])

    def test_direct_range_uses_absolute_original_time_without_edl_or_asr_modules(self):
        video_id = "xa8nwPEI7h4"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "original.mp4"
            source.write_bytes(b"original")
            output = root / "evidence"
            frames = [str(output / video_id / "direct_original_video_range" / "frame.jpg")]
            with mock.patch.dict(
                sys.modules,
                {"app.songfind.comment_precheck": None, "scripts.materialize_edl_audio_slices": None},
            ), mock.patch(
                "app.media.original_video_visual_evidence.extract_video_screenshots_for_range",
                return_value=frames,
            ) as capture:
                report = extract_direct_original_video_evidence(
                    source,
                    output,
                    video_id=video_id,
                    start_seconds=2600,
                    duration_seconds=145,
                    time_source="已确认歌单 00:43:20–00:45:45",
                )

            capture.assert_called_once()
            self.assertEqual(capture.call_args.kwargs["start_seconds"], 2600)
            self.assertEqual(capture.call_args.kwargs["duration_seconds"], 145)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["events"][0]["source_time_basis"], "已确认歌单 00:43:20–00:45:45")
            manifest_path = output / f"original_video_visual_evidence_direct_{video_id}.json"
            self.assertTrue(manifest_path.is_file())
            self.assertEqual(len(json.loads(manifest_path.read_text(encoding="utf-8"))["events"][0]["screenshot_paths"]), 1)

    def test_cli_does_not_replace_explicit_zero_sampling_values_with_defaults(self):
        report = {"status": "complete"}
        with mock.patch.object(
            evidence_cli,
            "extract_direct_original_video_evidence",
            return_value=report,
        ) as extract, mock.patch(
            "sys.argv",
            [
                "extract_edl_original_video_evidence.py",
                "--output-root",
                "G:/evidence",
                "--video-id",
                "xa8nwPEI7h4",
                "--video-path",
                "G:/source.mp4",
                "--start-seconds",
                "0",
                "--duration-seconds",
                "10",
                "--time-source",
                "test range",
                "--interval-sec",
                "0",
                "--max-samples",
                "0",
            ],
        ):
            self.assertEqual(evidence_cli.main(), 0)

        self.assertEqual(extract.call_args.kwargs["interval_sec"], 0)
        self.assertEqual(extract.call_args.kwargs["max_samples"], 0)

    def test_requires_explicit_full_source_id_and_matching_edl_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "完整 11 位"):
                extract_edl_original_video_evidence(root, root / "evidence")
            with self.assertRaisesRegex(ValueError, "完整 11 位"):
                extract_edl_original_video_evidence(
                    root,
                    root / "evidence",
                    video_ids=["not-a-valid-id"],
                )

            source = root / "original.mp4"
            self._write_timeline_pair(root, source, "xa8nwPEI7h4")
            with self.assertRaisesRegex(ValueError, "没有匹配"):
                extract_edl_original_video_evidence(
                    root,
                    root / "evidence",
                    video_ids=["xa8nwPEI7h4"],
                    event_numbers=[6],
                )


if __name__ == "__main__":
    unittest.main()
