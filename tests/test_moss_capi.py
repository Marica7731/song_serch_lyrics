from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.transcribe.multi_model import parse_model_specs
from scripts.moss_capi_common import adaptive_timeout_budget, format_srt_time, parse_moss_transcript, sha256_file, write_srt, write_transcript_diagnostic


class MossCapiTests(unittest.TestCase):
    def test_adaptive_timeout_uses_weighted_rtf_of_prior_successful_audio(self):
        budget = adaptive_timeout_budget(
            20.0,
            [
                {"audio_seconds": 10.0, "inference_seconds": 5.0},
                {"audio_seconds": 30.0, "inference_seconds": 30.0},
            ],
        )

        self.assertEqual(budget["baseline_samples"], 2)
        self.assertAlmostEqual(budget["rtf"], 35.0 / 40.0)
        self.assertAlmostEqual(budget["expected_seconds"], 17.5)
        self.assertAlmostEqual(budget["timeout_seconds"], 35.0)

    def test_adaptive_timeout_uses_bounded_cold_start_without_history(self):
        budget = adaptive_timeout_budget(20.0, [], cold_start_timeout_seconds=300.0)

        self.assertEqual(budget["baseline_samples"], 0)
        self.assertEqual(budget["source"], "bounded_cold_start")
        self.assertEqual(budget["timeout_seconds"], 300.0)

    def test_adaptive_timeout_ignores_zero_duration_measurements(self):
        budget = adaptive_timeout_budget(
            20.0,
            [{"audio_seconds": 10.0, "inference_seconds": 0.0}],
            cold_start_timeout_seconds=300.0,
        )

        self.assertEqual(budget["baseline_samples"], 0)
        self.assertEqual(budget["source"], "bounded_cold_start")
        self.assertEqual(budget["timeout_seconds"], 300.0)

    def test_model_default_is_whisper_ja_760m(self):
        self.assertEqual(parse_model_specs(None), [{"engine": "whisper_transformers", "model_size": "ja_760m"}])

    def test_parses_moss_native_timestamps_and_speaker_markers(self):
        segments = parse_moss_transcript("[0.120][S1]こんにちは[1.840][1.900][S1]さようなら[3.100]")

        self.assertEqual(
            segments,
            [
                {"start": 0.12, "end": 1.84, "speaker": "S1", "text": "こんにちは"},
                {"start": 1.9, "end": 3.1, "speaker": "S1", "text": "さようなら"},
            ],
        )

    def test_parses_speakerless_music_annotations_as_acoustic_events(self):
        segments = parse_moss_transcript("[1.22][музыка][1.72][1.72][музыка][2.22]")

        self.assertEqual(
            segments,
            [
                {"start": 1.22, "end": 1.72, "speaker": None, "text": "музыка", "kind": "acoustic_event"},
                {"start": 1.72, "end": 2.22, "speaker": None, "text": "музыка", "kind": "acoustic_event"},
            ],
        )

    def test_preserves_speaker_timestamps_without_text_for_window_fallback(self):
        segments = parse_moss_transcript("[0.96][S01][1.02][1.02][S01][1.08]")

        self.assertEqual(
            segments,
            [
                {"start": 0.96, "end": 1.02, "speaker": "S01", "text": "", "kind": "empty_transcription"},
                {"start": 1.02, "end": 1.08, "speaker": "S01", "text": "", "kind": "empty_transcription"},
            ],
        )

    def test_srt_time_format_rounds_to_milliseconds(self):
        self.assertEqual(format_srt_time(3661.2346), "01:01:01,235")

    def test_writes_native_segments_as_srt(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "sample.srt"
            write_srt(target, [{"start": 0.12, "end": 1.84, "text": "歌詞"}])

            self.assertEqual(
                target.read_text(encoding="utf-8"),
                "1\n00:00:00,120 --> 00:00:01,840\n歌詞\n",
            )

    def test_raw_output_diagnostic_records_unparsed_model_text(self):
        with tempfile.TemporaryDirectory() as directory:
            diagnostic = write_transcript_diagnostic(
                Path(directory),
                "V1-0138_example",
                source_name="V1-0138_example.wav",
                model="moss:q4mix-v2",
                attempts=[{"language": "auto", "transcript_markers": "raw unparsed text", "segments": []}],
                error="no timestamped transcript",
            )

            path = Path(directory) / diagnostic["diagnostic_path"]
            payload = __import__("json").loads(path.read_text(encoding="utf-8"))
            self.assertTrue(diagnostic["raw_output_present"])
            self.assertEqual(payload["attempts"][0]["transcript_markers"], "raw unparsed text")
            self.assertEqual(payload["attempts"][0]["parsed_segment_count"], 0)
            self.assertEqual(diagnostic["diagnostic_sha256"], sha256_file(path))


if __name__ == "__main__":
    unittest.main()
