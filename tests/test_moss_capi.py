from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.transcribe.multi_model import parse_model_specs
from scripts.moss_capi_common import format_srt_time, parse_moss_transcript, write_srt


class MossCapiTests(unittest.TestCase):
    def test_model_default_is_q4mix_v2(self):
        self.assertEqual(parse_model_specs(None), [{"engine": "moss", "model_size": "q4mix-v2"}])

    def test_parses_moss_native_timestamps_and_speaker_markers(self):
        segments = parse_moss_transcript("[0.120][S1]こんにちは[1.840][1.900][S1]さようなら[3.100]")

        self.assertEqual(
            segments,
            [
                {"start": 0.12, "end": 1.84, "speaker": "S1", "text": "こんにちは"},
                {"start": 1.9, "end": 3.1, "speaker": "S1", "text": "さようなら"},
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


if __name__ == "__main__":
    unittest.main()
