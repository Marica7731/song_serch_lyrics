from __future__ import annotations

import unittest
from unittest.mock import patch

from app.fallback.whisper_transformers_fallback import WhisperTransformersFallback
from app.pipeline import _fallback_factory


class WhisperTransformersFallbackTests(unittest.TestCase):
    def test_factory_uses_pinned_whisper_runtime_and_model_paths(self):
        config = {
            "asr": {"model_size": "ja_760m", "language": "ja"},
            "paths": {
                "whisper_ja_760m_runtime_python": "G:/asr/python.exe",
                "whisper_ja_760m_model_path": "G:/asr/model",
            },
        }

        runner = _fallback_factory("whisper_transformers", config)

        self.assertIsInstance(runner, WhisperTransformersFallback)
        self.assertEqual(runner.runtime_python, "G:/asr/python.exe")
        self.assertEqual(runner.model_path, "G:/asr/model")

    @patch("app.fallback.whisper_transformers_fallback.transcribe_ja")
    def test_transcribe_uses_selected_model_and_returns_normalized_result(self, transcribe):
        transcribe.return_value = {
            "text": "こんにちは、世界",
            "segments": [{"start": 0.0, "end": 1.0, "text": "こんにちは、世界"}],
            "confidence": 0.82,
        }
        runner = WhisperTransformersFallback(
            runtime_python="G:/asr/python.exe",
            model_path="G:/asr/model",
        )

        result = runner.transcribe("song.wav")

        self.assertEqual(result["engine"], "whisper_transformers")
        self.assertEqual(result["model_size"], "ja_760m")
        self.assertEqual(result["segments"][0]["start"], 0.0)
        self.assertEqual(result["confidence"], 0.82)
        transcribe.assert_called_once_with(
            "song.wav",
            engine="whisper_transformers",
            model_size="ja_760m",
            language="ja",
            device="auto",
            whisper_runtime_python="G:/asr/python.exe",
            whisper_model_path="G:/asr/model",
        )


if __name__ == "__main__":
    unittest.main()
