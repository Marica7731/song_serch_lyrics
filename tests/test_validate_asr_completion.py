from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.validate_asr_completion import (
    CompletionValidationError,
    _read_exit_code,
    _validate_precheck,
    _validate_prompts,
    normalize_completion_log,
)


class ValidateAsrCompletionTests(unittest.TestCase):
    def _write_complete_fixture(self, root: Path) -> Path:
        asr_root = root / "asr-work"
        output_root = asr_root / "video"
        wav_root = asr_root / "wav"
        srt_root = output_root / "srt"
        srt_root.mkdir(parents=True)
        wav_root.mkdir()

        outputs = []
        decisions = []
        manifest_rows = []
        for index in range(2):
            event_number = index + 1
            wav_path = wav_root / f"segment-{event_number:02d}.wav"
            wav_path.write_bytes(b"RIFF fixture")
            outputs.append(wav_path)
            (srt_root / f"{wav_path.stem}.0.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n歌詞のテスト\n",
                encoding="utf-8",
            )
            decisions.append({
                "event_number": event_number,
                "decision": "needs_asr",
                "local_file_path": str(wav_path),
            })
            manifest_rows.append({
                "video_id": "video-id-001",
                "event_number": event_number,
                "output": str(wav_path),
                "status": "existing",
                "bytes": wav_path.stat().st_size,
            })

        prompt_path = output_root / "web-search-prompt.txt"
        prompt_path.write_text("Find the official song source.", encoding="utf-8")
        manifest_path = asr_root / "materialized_audio_slices.json"
        manifest_path.write_text(
            json.dumps({
                "status": "complete",
                "planned": len(outputs),
                "completed": len(outputs),
                "results": manifest_rows,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        snapshot_path = asr_root / "precheck_latest.json"
        snapshot_path.write_text("{}", encoding="utf-8")
        final_json = {
            "root_dir": str(asr_root),
            "precheck_snapshot": str(snapshot_path),
            "precheck": {
                "video_count": 1,
                "needs_asr_count": 1,
                "needs_title_review_count": 0,
                "outputs": [str(prompt_path)],
                "items": [{
                    "video_id": "video-id-001",
                    "slice_decisions": decisions,
                }],
            },
            "results": [{
                "root_dir": str(output_root),
                "output_root": str(output_root),
                "files": len(outputs),
                "web_search_prompt_files": [str(prompt_path)],
            }],
        }
        log_path = root / "persistent.log"
        log_path.write_text(
            "[wrapper] started fixture\n"
            + json.dumps(final_json, ensure_ascii=False)
            + "\n[wrapper] exit_code=-1073740791\n",
            encoding="utf-8",
        )
        return log_path

    def test_audio_first_ignores_empty_video_placeholder_with_external_prompt(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            prompt = Path(temp_dir) / "web_search_prompt.txt"
            prompt.write_text("逐段 ASR 搜歌提示词", encoding="utf-8")
            final_json = {
                "results": [
                    {
                        "root_dir": "E:/delivery/[2026-10-03][k26jOMmYWQ0]",
                        "files": 0,
                        "web_search_prompt_files": [],
                        "asr_prompt_status": "ASR 未完成：未发现本地视频文件。",
                    },
                    {
                        "root_dir": "E:/asr/[2026-10-03][k26jOMmYWQ0]ASR音频切片",
                        "files": 11,
                        "web_search_prompt_files": [str(prompt)],
                    },
                ]
            }

            self.assertEqual(_validate_prompts(final_json), 1)

    def test_nonempty_asr_result_without_prompt_still_fails(self):
        final_json = {
            "results": [
                {
                    "root_dir": "E:/asr/video",
                    "files": 1,
                    "web_search_prompt_files": [],
                }
            ]
        }

        with self.assertRaisesRegex(CompletionValidationError, "no prompt files"):
            _validate_prompts(final_json)

    def test_zero_file_results_without_any_prompt_still_fail(self):
        final_json = {
            "results": [
                {
                    "root_dir": "E:/delivery/video",
                    "files": 0,
                    "web_search_prompt_files": [],
                }
            ]
        }

        with self.assertRaisesRegex(CompletionValidationError, "no ASR prompt files"):
            _validate_prompts(final_json)

    def test_all_mode_accepts_pending_title_review_and_matches_every_event(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            snapshot = root / "precheck.json"
            snapshot.write_text("{}", encoding="utf-8")
            wav_paths = [root / "V1-0001_video.wav", root / "V1-0002_video.wav"]
            for path in wav_paths:
                path.write_bytes(b"wav")
            decisions = [
                {
                    "event_number": 1,
                    "decision": "needs_title_review",
                    "local_file_path": str(wav_paths[0]),
                },
                {
                    "event_number": 2,
                    "decision": "use_comment",
                    "local_file_path": str(wav_paths[1]),
                },
            ]
            final_json = {
                "precheck_snapshot": str(snapshot),
                "precheck": {
                    "video_count": 1,
                    "needs_asr_count": 0,
                    "needs_title_review_count": 1,
                    "items": [{"video_id": "video-id-001", "slice_decisions": decisions}],
                    "outputs": [],
                },
            }
            manifest = {
                "results": [
                    {"video_id": "video-id-001", "event_number": 1},
                    {"video_id": "video-id-001", "event_number": 2},
                ]
            }
            outputs = {path.resolve().as_posix().casefold() for path in wav_paths}

            report = _validate_precheck(final_json, manifest, outputs)

            self.assertEqual(report["asr_mode"], "all")
            self.assertEqual(report["needs_title_review_count"], 1)
            self.assertEqual(report["materialized_events"], 2)

    def test_needs_asr_mode_matches_only_required_event_and_audio_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            snapshot = root / "precheck.json"
            snapshot.write_text("{}", encoding="utf-8")
            wav_path = root / "V1-0001_video.wav"
            wav_path.write_bytes(b"wav")
            decisions = [
                {
                    "event_number": 1,
                    "decision": "needs_asr",
                    "local_file_path": str(wav_path),
                },
                {
                    "event_number": 2,
                    "decision": "use_comment",
                    "local_file_path": str(root / "rendered.mp4"),
                },
            ]
            final_json = {
                "precheck_snapshot": str(snapshot),
                "precheck": {
                    "video_count": 1,
                    "needs_asr_count": 1,
                    "needs_title_review_count": 0,
                    "items": [{"video_id": "video-id-001", "slice_decisions": decisions}],
                    "outputs": [],
                },
            }
            manifest = {"results": [{"video_id": "video-id-001", "event_number": 1}]}
            outputs = {wav_path.resolve().as_posix().casefold()}

            report = _validate_precheck(final_json, manifest, outputs)

            self.assertEqual(report["asr_mode"], "needs_asr")
            self.assertEqual(report["needs_asr_slices"], 1)

    def test_complete_teardown_log_is_normalizable_without_overwriting_evidence(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = self._write_complete_fixture(root)
            target = root / "normalized.log"

            report = normalize_completion_log(source, target)

            self.assertTrue(report["normalizable"])
            self.assertEqual(report["planned"], 2)
            self.assertEqual(report["wav_count"], 2)
            self.assertEqual(report["srt_count"], 2)
            self.assertEqual(_read_exit_code(source.read_text(encoding="utf-8")), -1073740791)
            self.assertEqual(_read_exit_code(target.read_text(encoding="utf-8")), 0)

    def test_terminal_low_quality_evidence_is_normalizable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = self._write_complete_fixture(root)
            prompt = root / "asr-work" / "video" / "web-search-prompt.txt"
            prompt.write_text(
                "ASR 完成（含低质量失败证据）：质量通过 1/2，低质量正文保留为弱证据。\n",
                encoding="utf-8",
            )

            report = normalize_completion_log(source, root / "normalized-low-quality.log")

            self.assertTrue(report["normalizable"])
            self.assertEqual(report["srt_count"], 2)

    def test_incomplete_teardown_log_cannot_be_normalized(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = self._write_complete_fixture(root)
            next((root / "asr-work" / "video" / "srt").glob("segment-01.*.srt")).unlink()
            target = root / "normalized.log"

            with self.assertRaises(CompletionValidationError):
                normalize_completion_log(source, target)

            self.assertFalse(target.exists())
            self.assertEqual(_read_exit_code(source.read_text(encoding="utf-8")), -1073740791)

    def test_normalization_cannot_overwrite_original_evidence(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = self._write_complete_fixture(Path(temp_dir))

            with self.assertRaisesRegex(CompletionValidationError, "different"):
                normalize_completion_log(source, source)


if __name__ == "__main__":
    unittest.main()
