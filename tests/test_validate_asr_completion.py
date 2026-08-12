from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "validate_asr_completion.py"
SPEC = importlib.util.spec_from_file_location("validate_asr_completion", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class ValidateAsrCompletionTests(unittest.TestCase):
    def _write_complete_fixture(self, root: Path) -> Path:
        asr_root = root / "asr-work"
        output_root = asr_root / "video"
        wav_root = asr_root / "wav"
        srt_root = output_root / "srt"
        output_root.mkdir(parents=True)
        wav_root.mkdir()
        srt_root.mkdir()

        outputs = []
        for index in range(2):
            wav_path = wav_root / f"segment-{index:02d}.wav"
            wav_path.write_bytes(b"RIFF fixture")
            outputs.append(wav_path)
            (srt_root / f"{wav_path.stem}.0.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n歌詞のテスト\n",
                encoding="utf-8",
            )

        prompt_path = output_root / "web-search-prompt.txt"
        prompt_path.write_text("Find the official song source.", encoding="utf-8")
        manifest_path = asr_root / "materialized_audio_slices.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "status": "complete",
                    "planned": len(outputs),
                    "completed": len(outputs),
                    "results": [
                        {
                            "output": str(path),
                            "status": "existing",
                            "bytes": path.stat().st_size,
                        }
                        for path in outputs
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        snapshot_path = asr_root / "precheck_latest.json"
        snapshot_path.write_text("{}", encoding="utf-8")
        final_json = {
            "root_dir": "E:\\clip\\a",
            "precheck_snapshot": str(snapshot_path),
            "precheck": {
                "video_count": 1,
                "needs_asr_count": 1,
                "needs_title_review_count": 0,
                "outputs": [str(prompt_path)],
                "items": [
                    {
                        "slice_decisions": [
                            {
                                "decision": "needs_asr",
                                "local_file_path": str(path),
                            }
                            for path in outputs
                        ]
                    }
                ],
            },
            "results": [
                {
                    "root_dir": str(output_root),
                    "output_root": str(output_root),
                    "web_search_prompt_files": [str(prompt_path)],
                }
            ],
        }
        log_path = root / "persistent.log"
        log_path.write_text(
            "[wrapper] started fixture\n"
            + json.dumps(final_json, ensure_ascii=False)
            + "\n[wrapper] exit_code=-1073740791\n",
            encoding="utf-8",
        )
        return log_path

    def test_complete_teardown_log_is_normalizable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = self._write_complete_fixture(root)
            target = root / "normalized.log"

            report = MODULE.normalize_completion_log(source, target)

            self.assertTrue(report["normalizable"])
            self.assertEqual(report["planned"], 2)
            self.assertEqual(report["wav_count"], 2)
            self.assertEqual(report["srt_count"], 2)
            self.assertEqual(MODULE._read_exit_code(source.read_text(encoding="utf-8")), -1073740791)
            self.assertEqual(MODULE._read_exit_code(target.read_text(encoding="utf-8")), 0)

    def test_complete_log_with_terminal_low_quality_evidence_is_normalizable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = self._write_complete_fixture(root)
            prompt = root / "asr-work" / "video" / "web-search-prompt.txt"
            prompt.write_text(
                "ASR 完成（含低质量失败证据）：质量通过 1/2，低质量失败证据 1/2。\n"
                "低质量正文已保留为弱证据，请继续联网核对歌名。\n",
                encoding="utf-8",
            )
            target = root / "normalized-low-quality.log"

            report = MODULE.normalize_completion_log(source, target)

            self.assertTrue(report["normalizable"])
            self.assertEqual(report["srt_count"], 2)
            self.assertEqual(MODULE._read_exit_code(target.read_text(encoding="utf-8")), 0)

    def test_incomplete_run_cannot_be_normalized(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = self._write_complete_fixture(root)
            next(root.glob("asr-work/video/srt/*.srt")).unlink()
            target = root / "normalized.log"

            with self.assertRaises(MODULE.CompletionValidationError):
                MODULE.normalize_completion_log(source, target)

            self.assertFalse(target.exists())
            self.assertEqual(MODULE._read_exit_code(source.read_text(encoding="utf-8")), -1073740791)

    def test_normalization_cannot_overwrite_original_evidence(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = self._write_complete_fixture(Path(temp_dir))

            with self.assertRaisesRegex(MODULE.CompletionValidationError, "different"):
                MODULE.normalize_completion_log(source, source)


if __name__ == "__main__":
    unittest.main()
