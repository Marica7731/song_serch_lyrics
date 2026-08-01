import sys
import types
import unittest
from unittest import mock

from app.lyrics import openai_whisper_runner as runner


class OpenAIWhisperDecodeTests(unittest.TestCase):
    def test_first_pass_uses_bounded_greedy_decode(self):
        fake_whisper = types.ModuleType("whisper")
        fake_model = mock.Mock()
        fake_model.transcribe.return_value = {
            "language": "ja",
            "segments": [
                {"start": 0.0, "end": 1.0, "text": "歌", "avg_logprob": -0.1}
            ],
        }
        with mock.patch.dict(sys.modules, {"whisper": fake_whisper}), mock.patch.object(
            runner, "_load_model", return_value=fake_model
        ):
            result = runner.transcribe_ja_openai_whisper(
                "slice.wav",
                model_size="small",
                language="ja",
                device="cpu",
                model_root="D:/music_id_models",
            )

        kwargs = fake_model.transcribe.call_args.kwargs
        self.assertEqual(kwargs["temperature"], 0)
        self.assertEqual(kwargs["beam_size"], 1)
        self.assertEqual(kwargs["best_of"], 1)
        self.assertFalse(kwargs["condition_on_previous_text"])
        self.assertEqual(result["segments"], [{
            "start": 0.0,
            "end": 1.0,
            "text": "歌",
            "confidence": 0.98,
        }])


if __name__ == "__main__":
    unittest.main()
