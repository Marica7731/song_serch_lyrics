import tempfile
import unittest
from pathlib import Path
import sys
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.transcribe.multi_model as multi_model
from app.songfind.prompt_builder import build_transcription_quality_warnings, build_web_prompt
from app.transcribe.multi_model import (
    TXT_PROMPT_MAIN,
    TXT_PROMPT_INDEX,
    _primary_srt_path,
    _process_video_for_compare,
    _resume_start_index_from_existing_srts,
    _srt_to_plain_text,
    _write_parallel_prompt_index,
    build_existing_srt_prompt_summary,
    write_srt,
)


def _default_primary_label():
    spec = multi_model.parse_model_specs(None)[0]
    return f"{spec['engine']}.{spec['model_size']}"


class ParallelPromptIndexTests(unittest.TestCase):
    def test_low_quality_text_is_retained_without_quality_retry(self):
        bad = {
            "text": "Sound Hodori\n" * 8,
            "engine": "faster_whisper",
            "model_size": "medium",
            "confidence": 0.0,
            "segments": [],
        }
        good = {
            "text": "외로운 날들이여 모두 다 안녕",
            "engine": "faster_whisper",
            "model_size": "medium",
            "language": "ko",
            "confidence": 0.8,
            "segments": [],
        }
        config = {
            "asr": {"language": "ja"},
            "songfind": {
                "quality_retry_max_attempts": 1,
                "quality_retry_time_budget_sec": 120,
                "quality_retry_models": "faster_whisper:large-v3",
            },
        }
        medium = {"engine": "faster_whisper", "model_size": "medium"}

        with mock.patch.object(
            multi_model,
            "_transcribe_with_spec",
            side_effect=[bad, good],
        ) as transcribe:
            result, result_path, retry = multi_model._transcribe_with_quality_retry(
                Path("V1-0001_sample.wav"),
                "V1-0001_sample.wav",
                medium,
                config,
                "cuda",
                mock.Mock(),
            )

        self.assertEqual(result, bad)
        self.assertEqual(result_path, "V1-0001_sample.wav")
        self.assertFalse(retry["rerun_used"])
        self.assertEqual(retry["rerun_reason"], "known_garbage")
        self.assertTrue(retry["model_output_present"])
        self.assertEqual(retry["retry_suppressed_reason"], "model_output_present")
        transcribe.assert_called_once()

    def test_repeated_phrase_text_is_retained_without_quality_retry(self):
        bad = {
            "text": "お疲れ様でした" * 12,
            "engine": "faster_whisper",
            "model_size": "medium",
            "language": "ja",
            "confidence": 0.0,
            "segments": [],
        }
        still_bad = dict(bad)
        still_bad["text"] = "より良い認識結果"
        config = {
            "asr": {"language": "ja"},
            "songfind": {
                "quality_retry_max_attempts": 2,
                "quality_retry_time_budget_sec": 120,
                "quality_retry_models": "faster_whisper:large-v3",
            },
        }
        medium = {"engine": "faster_whisper", "model_size": "medium"}

        with mock.patch.object(
            multi_model,
            "_transcribe_with_spec",
            side_effect=[bad, still_bad],
        ) as transcribe:
            result, _result_path, retry = multi_model._transcribe_with_quality_retry(
                Path("V1-0001_sample.wav"),
                "V1-0001_sample.wav",
                medium,
                config,
                "cuda",
                mock.Mock(),
            )

        self.assertEqual(result, bad)
        self.assertFalse(retry["rerun_used"])
        self.assertTrue(retry["model_output_present"])
        self.assertEqual(retry["retry_suppressed_reason"], "model_output_present")
        transcribe.assert_called_once()

    def test_empty_output_retries_once_with_same_model_and_auto_language(self):
        empty = {
            "text": "",
            "engine": "faster_whisper",
            "model_size": "medium",
            "language": "ja",
            "confidence": 0.0,
            "segments": [],
        }
        good = {
            "text": "雨上がりの街を歩いて君の声を思い出す明日の夜も歌う",
            "engine": "faster_whisper",
            "model_size": "medium",
            "language": "ja",
            "confidence": 0.8,
            "segments": [],
        }
        config = {
            "asr": {"language": "ja"},
            "songfind": {
                "quality_retry_max_attempts": 2,
                "quality_retry_time_budget_sec": 120,
                "quality_retry_models": "faster_whisper:large-v3",
            },
        }
        medium = {"engine": "faster_whisper", "model_size": "medium"}

        with mock.patch.object(
            multi_model,
            "_transcribe_with_spec",
            side_effect=[empty, good],
        ) as transcribe:
            result, _result_path, retry = multi_model._transcribe_with_quality_retry(
                Path("V1-0001_sample.wav"),
                "V1-0001_sample.wav",
                medium,
                config,
                "cuda",
                mock.Mock(),
            )

        self.assertEqual(result, good)
        self.assertTrue(retry["rerun_used"])
        self.assertFalse(retry["model_output_present"])
        self.assertEqual(retry["rerun_language"], "ja")
        self.assertEqual(transcribe.call_count, 2)
        self.assertEqual(
            [call.args[1]["model_size"] for call in transcribe.call_args_list],
            ["medium", "medium"],
        )
        self.assertEqual(
            [call.kwargs["config"]["asr"]["language"] for call in transcribe.call_args_list],
            ["ja", "auto"],
        )

    def test_post_decode_error_keeps_raw_transcript_and_timestamped_srt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "V1-0001_sample.wav"
            audio.write_bytes(b"wav")
            (root / "srt").mkdir()
            text = "雨上がりの街を歩いて君の声を思い出す"
            transcription = {
                "text": text,
                "segments": [{"start": 0.0, "end": 2.0, "text": text}],
                "engine": "faster_whisper",
                "model_size": "medium",
                "device": "cuda:0",
                "confidence": 0.8,
            }
            retry_info = {
                "rerun_reason": "",
                "rerun_used": False,
                "rerun_input_path": "",
                "rerun_model": "",
                "rerun_language": "",
                "model_output_present": True,
                "retry_suppressed_reason": "",
            }
            logger = mock.Mock()
            with (
                mock.patch.object(
                    multi_model,
                    "_transcribe_with_quality_retry",
                    return_value=(transcription, str(audio), retry_info),
                ),
                mock.patch.object(
                    multi_model,
                    "ensure_segments_for_srt",
                    side_effect=RuntimeError("segment validation failed"),
                ),
            ):
                output = _process_video_for_compare(
                    str(audio),
                    [{"engine": "faster_whisper", "model_size": "medium"}],
                    {},
                    "cuda",
                    "faster_whisper.medium",
                    root / "prep",
                    root / "screenshots",
                    root / "srt",
                    logger,
                )
            model = output["file_result"]["models"][0]
            self.assertEqual(model["text"], text)
            self.assertTrue(model["model_output_present"])
            self.assertEqual(model["segments"], 1)
            self.assertIn("segment validation failed", model["error"])
            self.assertTrue(Path(model["srt_path"]).is_file(), logger.warning.call_args_list)
            self.assertIn(text, Path(model["srt_path"]).read_text(encoding="utf-8"))

    def test_audio_input_skips_extract_before_separation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            audio = Path(temp_dir) / "V1-0001_sample.wav"
            audio.write_bytes(b"wav")
            config = {
                "separation": {"enabled": True, "model": "htdemucs"},
                "audio": {"sample_rate": 16000, "mono": True},
            }
            with (
                mock.patch.object(multi_model, "extract_audio") as extract,
                mock.patch.object(multi_model, "separate_vocals", return_value="vocals.wav") as separate,
            ):
                input_path, prep = multi_model._prepare_transcription_input(
                    audio,
                    config,
                    Path(temp_dir) / "cache",
                    mock.Mock(),
                )

        self.assertEqual(input_path, "vocals.wav")
        self.assertTrue(prep["input_is_audio"])
        extract.assert_not_called()
        separate.assert_called_once()

    def test_web_prompt_moves_feat_guest_to_artist_field(self):
        text = build_web_prompt(
            [
                {
                    "file_name": "sample.mp4",
                    "models": [{"engine": "existing_srt", "model_size": "test", "text": "歌詞"}],
                    "segments": ["歌詞"],
                }
            ]
        )

        self.assertIn("`紋白蝶 - 東京スカパラダイスオーケストラ feat.石原慎也(Saucy Dog)`", text)
        self.assertIn("春を待つ - Islet feat. 倚水", text)
        self.assertNotIn("不得把 `feat.` 从标题移入歌手字段", text)
        self.assertNotIn("未确定文件", text)
        self.assertIn("前前前世", text)
        self.assertIn("スパークル", text)
        self.assertIn("まだこの世界は僕を飼いならしてたいみたいだ", text)
        self.assertIn("易混曲必须二次判定", text)
        self.assertIn("有合理且无冲突的候选即可定稿", text)
        self.assertIn("禁止采用评论 `[en]` 翻译段、罗马音标题或海外商店 localized title", text)
        self.assertIn("官方原标题本来就是拉丁字母（如 `IRIS OUT`）时原样保留", text)
        self.assertNotIn("建议搜索片段", text)
        self.assertNotIn("## Verification", text)

    def test_prompt_quality_warning_detects_polluted_text(self):
        warnings = build_transcription_quality_warnings(
            [
                {
                    "engine": "openai_whisper",
                    "model_size": "medium",
                    "text": (
                        "10ヶ月前にタイムマシンを使いたい気持ちです。"
                        "10ヶ月前に頑張ると決めたのに、もう10ヶ月経っているので、とってもびっくりです。"
                        "babe Sephiray Period comment même invested next while школ"
                    ),
                }
            ]
        )

        self.assertTrue(any("转写疑似污染" in warning for warning in warnings))

    def test_progress_context_text_is_short_and_visible(self):
        context = {
            "folder_video_id": "CYKCsHiTz3E",
            "folder_index": 4,
            "folder_count": 10,
            "total_completed_before": 62,
            "total_files": 209,
        }

        self.assertIn("video=CYKCsHiTz3E", multi_model._folder_context_text(context))
        self.assertIn("folder=4/10", multi_model._folder_context_text(context))
        self.assertIn("total_progress=107/209", multi_model._global_started_progress_text(context, 45))

    def test_asr_incomplete_status_keeps_failed_state_at_full_count(self):
        status = multi_model._asr_incomplete_status(
            3,
            3,
            failed_count=1,
            failed_files=["V1-0003_sample.mp4"],
        )

        self.assertIn("ASR 未完成", status)
        self.assertIn("失败 01 个", status)
        self.assertIn("V1-0003_sample.mp4", status)

    def test_resume_start_uses_first_missing_srt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_root = root / "srt"
            srt_root.mkdir()
            files = []
            for idx in range(1, 6):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
            for video in files[:4]:
                write_srt(
                    _primary_srt_path(srt_root, video, "moss.q4mix-v2"),
                    [{"start": 0.0, "end": 1.0, "text": "ok"}],
                )

            self.assertEqual(
                _resume_start_index_from_existing_srts(files, srt_root, "moss.q4mix-v2"),
                4,
            )

    def test_resume_ignores_empty_or_malformed_last_srt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_root = root / "srt"
            srt_root.mkdir()
            files = []
            for idx in range(1, 5):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
            write_srt(
                _primary_srt_path(srt_root, files[0], "openai_whisper.medium"),
                [{"start": 0.0, "end": 1.0, "text": "ok"}],
            )
            _primary_srt_path(srt_root, files[1], "openai_whisper.medium").write_text("", encoding="utf-8")
            _primary_srt_path(srt_root, files[2], "openai_whisper.medium").write_text("partial", encoding="utf-8")

            self.assertEqual(
                _resume_start_index_from_existing_srts(files, srt_root, "openai_whisper.medium"),
                1,
            )

    def test_low_quality_detects_mixed_foreign_noise(self):
        text = (
            "10ヶ月前にタイムマシンを使いたい気持ちです。"
            "10ヶ月前に頑張ると決めたのに、もう10ヶ月経っているので、とってもびっくりです。"
            "9ヶ月前の一周圏には小学校の babe うたな Sephirayに1ラ Period comment même に蛮 "
            "invested next while 9ヶ月後の школ 分からずに タイムマシンに売られて また戻ってくるよ"
        )

        self.assertEqual(
            multi_model._low_quality_transcription_reason({"text": text}),
            "mixed_foreign_noise",
        )

    def test_low_quality_allows_normal_english_words_in_japanese_song(self):
        text = (
            "これは日本語の歌詞として自然に続いている文章です。"
            "君と歩いた道を思い出して、明日もまた歌いたいと思う。"
        ) * 5 + " baby love dream forever tonight"

        self.assertNotEqual(
            multi_model._low_quality_transcription_reason({"text": text}),
            "mixed_foreign_noise",
        )

    def test_low_quality_detects_repeated_clause(self):
        text = (
            "10ヶ月前にタイムマシンを使いたい気持ちです。"
            "10ヶ月前に頑張ると決めたのに、もう10ヶ月経っているので、とってもびっくりです。"
        ) * 4

        self.assertEqual(
            multi_model._low_quality_transcription_reason({"text": text}),
            "repeated_clause",
        )

    def test_resume_keeps_timestamped_polluted_srt_as_weak_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_root = root / "srt"
            srt_root.mkdir()
            files = []
            for idx in range(1, 4):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
            write_srt(
                _primary_srt_path(srt_root, files[0], "openai_whisper.medium"),
                [{"start": 0.0, "end": 1.0, "text": "これは正常な歌詞として扱える日本語の文章です。次の行も自然な歌詞です。"}],
            )
            write_srt(
                _primary_srt_path(srt_root, files[1], "openai_whisper.medium"),
                [
                    {
                        "start": 0.0,
                        "end": 1.0,
                        "text": (
                            "10ヶ月前にタイムマシンを使いたい気持ちです。"
                            "10ヶ月前に頑張ると決めたのに、もう10ヶ月経っているので、とってもびっくりです。"
                            "babe Sephiray Period comment même invested next while школ"
                        ),
                    }
                ],
            )

            self.assertEqual(
                _resume_start_index_from_existing_srts(files, srt_root, "openai_whisper.medium"),
                2,
            )

    def test_resume_keeps_normal_repeated_chorus(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_root = root / "srt"
            srt_root.mkdir()
            video = root / "V1-0001_sample.mp4"
            video.write_bytes(b"dummy")
            repeated = "歌い続けるよ 明日もまた会おうね。" * 8
            write_srt(
                _primary_srt_path(srt_root, str(video), "openai_whisper.medium"),
                [{"start": 0.0, "end": 1.0, "text": repeated}],
            )

            self.assertEqual(
                _resume_start_index_from_existing_srts(
                    [str(video)], srt_root, "openai_whisper.medium"
                ),
                1,
            )

    def test_srt_to_plain_text_strips_indices_and_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            srt_path = Path(tmp) / "sample.srt"
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n歌詞 A\n\n2\n00:00:01,000 --> 00:00:02,000\n歌詞 B\n",
                encoding="utf-8",
            )

            self.assertEqual(_srt_to_plain_text(srt_path), "歌詞 A\n歌詞 B")

    def test_parallel_prompt_index_does_not_overwrite_single_main_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_prompt = root / TXT_PROMPT_MAIN
            main_prompt.write_text("文件: sample.mp4\n转写文本:\n[openai_whisper.medium] 歌詞\n", encoding="utf-8")

            _write_parallel_prompt_index(root, [str(main_prompt.resolve())], [], total_files=1, chunk_sizes=[1])

            self.assertIn("转写文本:", main_prompt.read_text(encoding="utf-8"))
            self.assertIn("Prompt parts", (root / TXT_PROMPT_INDEX).read_text(encoding="utf-8"))

    def test_batch_transcribe_compare_progress_callback_after_each_file_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "V1-0001_sample.mp4"
            second = root / "V1-0002_sample.mp4"
            first.write_bytes(b"dummy")
            second.write_bytes(b"dummy")
            calls = []

            original = multi_model._process_video_for_compare

            def fake_process(file_path, *_args, **_kwargs):
                name = Path(file_path).name
                prompt_item = multi_model._fallback_prompt_item(name, "测试")
                return {
                    "file_result": {
                        "file_path": str(Path(file_path).resolve()),
                        "models": prompt_item["models"],
                        "screenshots": [],
                    },
                    "merged_lines": [f"===== {name} =====", prompt_item["segments"][0], ""],
                    "summary_rows": [],
                    "prompt_item": prompt_item,
                }

            try:
                multi_model._process_video_for_compare = fake_process
                multi_model.batch_transcribe_compare(
                    str(root),
                    recursive=False,
                    files_override=[str(first), str(second)],
                    num_workers=1,
                    write_codex_prompts=False,
                    progress_callback=calls.append,
                )
            finally:
                multi_model._process_video_for_compare = original

            self.assertEqual([call["completed"] for call in calls], [1, 2])
            self.assertIn("ASR 未完成", calls[0].get("asr_prompt_status", ""))
            self.assertNotIn("asr_prompt_status", calls[1])
            self.assertTrue(all(call["web_search_prompt_files"] for call in calls))
            for call in calls:
                text = Path(call["web_search_prompt_files"][0]).read_text(encoding="utf-8")
                self.assertIn("转写文本:", text)

    def test_batch_transcribe_compare_resumes_from_previous_srt(self):
        primary_label = _default_primary_label()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_root = root / "_lyrics_compare"
            srt_root = output_root / "srt"
            srt_root.mkdir(parents=True)
            files = []
            for idx in range(1, 6):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
            for video in files[:4]:
                write_srt(
                    _primary_srt_path(srt_root, video, primary_label),
                    [{"start": 0.0, "end": 1.0, "text": "ok"}],
                )
            processed = []
            original = multi_model._process_video_for_compare

            def fake_process(file_path, *_args, **_kwargs):
                processed.append(Path(file_path).name)
                name = Path(file_path).name
                prompt_item = multi_model._fallback_prompt_item(name, "测试")
                return {
                    "file_result": {
                        "file_path": str(Path(file_path).resolve()),
                        "models": prompt_item["models"],
                        "screenshots": [],
                    },
                    "merged_lines": [f"===== {name} =====", prompt_item["segments"][0], ""],
                    "summary_rows": [],
                    "prompt_item": prompt_item,
                }

            try:
                multi_model._process_video_for_compare = fake_process
                multi_model.batch_transcribe_compare(
                    str(root),
                    recursive=False,
                    files_override=files,
                    num_workers=1,
                    write_codex_prompts=False,
                )
            finally:
                multi_model._process_video_for_compare = original

            self.assertEqual(
                processed,
                ["V1-0005_sample.mp4"],
            )
            prompt_text = (output_root / TXT_PROMPT_MAIN).read_text(encoding="utf-8")
            self.assertIn("V1-0001_sample.mp4", prompt_text)
            self.assertIn("V1-0005_sample.mp4", prompt_text)
            self.assertIn(f"existing_srt.{primary_label}", prompt_text)
            self.assertNotIn("前面第 1 到", prompt_text)

    def test_existing_srt_prefill_preserves_exact_complete_prompt_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_root = root / "_lyrics_compare"
            srt_root = output_root / "srt"
            srt_root.mkdir(parents=True)
            files = []
            for idx in range(1, 3):
                audio = root / f"V1-{idx:04d}_sample.wav"
                audio.write_bytes(b"wav")
                files.append(str(audio))
                write_srt(
                    _primary_srt_path(srt_root, audio, "openai_whisper.medium"),
                    [{"start": 0.0, "end": 1.0, "text": f"正常な歌詞 {idx}"}],
                )
            prompt = output_root / TXT_PROMPT_MAIN
            prompt.write_text(
                "\n\n".join(
                    f"文件: {Path(file_path).name}\n转写文本:\n[existing_srt] 正常な歌詞"
                    for file_path in files
                )
                + "\n",
                encoding="utf-8",
            )
            before_bytes = prompt.read_bytes()
            before_mtime = prompt.stat().st_mtime_ns

            summary = multi_model.build_existing_srt_prompt_summary(
                str(root),
                recursive=False,
                primary_model="openai_whisper.medium",
                files_override=files,
            )

            self.assertTrue(summary["existing_prompt_reused"])
            self.assertEqual(prompt.read_bytes(), before_bytes)
            self.assertEqual(prompt.stat().st_mtime_ns, before_mtime)

    def test_batch_transcribe_compare_skips_non_contiguous_existing_srts(self):
        primary_label = _default_primary_label()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_root = root / "_lyrics_compare"
            srt_root = output_root / "srt"
            srt_root.mkdir(parents=True)
            files = []
            for idx in range(1, 5):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
            for video in [files[0], files[2], files[3]]:
                write_srt(
                    _primary_srt_path(srt_root, video, primary_label),
                    [{"start": 0.0, "end": 1.0, "text": "ok"}],
                )
            write_srt(
                _primary_srt_path(srt_root, files[0], primary_label),
                [
                    {
                        "start": 0.0,
                        "end": 1.0,
                        "text": (
                            "10ヶ月前にタイムマシンを使いたい気持ちです。"
                            "10ヶ月前に頑張ると決めたのに、もう10ヶ月経っているので、とってもびっくりです。"
                            "babe Sephiray Period comment même invested next while школ"
                        ),
                    }
                ],
            )
            processed = []
            original = multi_model._process_video_for_compare

            def fake_process(file_path, *_args, **_kwargs):
                processed.append(Path(file_path).name)
                name = Path(file_path).name
                prompt_item = multi_model._fallback_prompt_item(name, "测试")
                return {
                    "file_result": {
                        "file_path": str(Path(file_path).resolve()),
                        "models": prompt_item["models"],
                        "screenshots": [],
                    },
                    "merged_lines": [f"===== {name} =====", prompt_item["segments"][0], ""],
                    "summary_rows": [],
                    "prompt_item": prompt_item,
                }

            try:
                multi_model._process_video_for_compare = fake_process
                multi_model.batch_transcribe_compare(
                    str(root),
                    recursive=False,
                    files_override=files,
                    num_workers=1,
                    write_codex_prompts=False,
                )
            finally:
                multi_model._process_video_for_compare = original

            self.assertEqual(processed, ["V1-0002_sample.mp4"])
            prompt_text = (output_root / TXT_PROMPT_MAIN).read_text(encoding="utf-8")
            self.assertIn("V1-0001_sample.mp4", prompt_text)
            self.assertIn("V1-0002_sample.mp4", prompt_text)
            self.assertIn("V1-0003_sample.mp4", prompt_text)
            self.assertIn("V1-0004_sample.mp4", prompt_text)

    def test_batch_transcribe_compare_skips_asr_when_all_srts_are_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_root = root / "_lyrics_compare"
            srt_root = output_root / "srt"
            srt_root.mkdir(parents=True)
            files = []
            for idx in range(1, 4):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
                write_srt(
                    _primary_srt_path(srt_root, video, "openai_whisper.medium"),
                    [{"start": 0.0, "end": 1.0, "text": f"lyrics {idx}"}],
                )
            original = multi_model._process_video_for_compare

            def fail_process(*_args, **_kwargs):
                raise AssertionError("complete SRT prefix should not run ASR")

            try:
                multi_model._process_video_for_compare = fail_process
                multi_model.batch_transcribe_compare(
                    str(root),
                    recursive=False,
                    files_override=files,
                    num_workers=1,
                    write_codex_prompts=False,
                )
            finally:
                multi_model._process_video_for_compare = original

            prompt_text = (output_root / TXT_PROMPT_MAIN).read_text(encoding="utf-8")
            self.assertIn("V1-0001_sample.mp4", prompt_text)
            self.assertIn("V1-0003_sample.mp4", prompt_text)

    def test_existing_srt_prompt_prefill_includes_all_complete_srts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_root = root / "_lyrics_compare" / "srt"
            srt_root.mkdir(parents=True)
            files = []
            for idx in range(1, 4):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
                write_srt(
                    _primary_srt_path(srt_root, video, "openai_whisper.medium"),
                    [{"start": 0.0, "end": 1.0, "text": f"lyrics {idx}"}],
                )

            summary = build_existing_srt_prompt_summary(str(root), primary_model="openai_whisper.medium")

            self.assertEqual(summary["existing_srt_prefill_count"], 3)
            self.assertEqual(summary["resume_start_index"], 3)
            self.assertNotIn("asr_prompt_status", summary)
            prompt_text = Path(summary["web_search_prompt_files"][0]).read_text(encoding="utf-8")
            self.assertIn("V1-0001_sample.mp4", prompt_text)
            self.assertIn("V1-0002_sample.mp4", prompt_text)
            self.assertIn("V1-0003_sample.mp4", prompt_text)

    def test_existing_srt_prompt_prefill_respects_files_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_root = root / "_lyrics_compare" / "srt"
            srt_root.mkdir(parents=True)
            files = []
            for idx in range(1, 3):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
                write_srt(
                    _primary_srt_path(srt_root, video, "openai_whisper.medium"),
                    [{"start": 0.0, "end": 1.0, "text": f"lyrics {idx}"}],
                )

            summary = build_existing_srt_prompt_summary(
                str(root),
                primary_model="openai_whisper.medium",
                files_override=[files[0]],
            )

            self.assertEqual(summary["existing_srt_prefill_count"], 1)
            prompt_text = Path(summary["web_search_prompt_files"][0]).read_text(encoding="utf-8")
            self.assertIn("V1-0001_sample.mp4", prompt_text)
            self.assertNotIn("V1-0002_sample.mp4", prompt_text)

    def test_existing_srt_prompt_prefill_reports_missing_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_root = root / "_lyrics_compare" / "srt"
            srt_root.mkdir(parents=True)
            files = []
            for idx in range(1, 4):
                video = root / f"V1-{idx:04d}_sample.mp4"
                video.write_bytes(b"dummy")
                files.append(str(video))
            for video in files[:2]:
                write_srt(
                    _primary_srt_path(srt_root, video, "openai_whisper.medium"),
                    [{"start": 0.0, "end": 1.0, "text": "ok"}],
                )
            _primary_srt_path(srt_root, files[2], "openai_whisper.medium").write_text(
                "1\n00:00:00,000 -->\n",
                encoding="utf-8",
            )

            summary = build_existing_srt_prompt_summary(str(root), primary_model="openai_whisper.medium")

            self.assertEqual(summary["existing_srt_prefill_count"], 2)
            self.assertEqual(summary["resume_start_index"], 3)
            self.assertIn("已回填有正文 SRT 02/03", summary["asr_prompt_status"])
            self.assertIn("仍缺 01 个有正文 SRT", summary["asr_prompt_status"])
            prompt_text = Path(summary["web_search_prompt_files"][0]).read_text(encoding="utf-8")
            self.assertIn("V1-0001_sample.mp4", prompt_text)
            self.assertIn("V1-0002_sample.mp4", prompt_text)
            self.assertNotIn("V1-0003_sample.mp4", prompt_text)

    def test_existing_srt_prompt_keeps_terminal_low_quality_text_as_weak_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_root = root / "_lyrics_compare" / "srt"
            srt_root.mkdir(parents=True)
            files = []
            for idx in range(1, 3):
                audio = root / f"V1-{idx:04d}_sample.wav"
                audio.write_bytes(b"wav")
                files.append(str(audio))
            write_srt(
                _primary_srt_path(srt_root, files[0], "openai_whisper.medium"),
                [{"start": 0.0, "end": 2.0, "text": "これは正常な日本語の歌詞として続いている文章です"}],
            )
            weak_text = "あ" * 48
            write_srt(
                _primary_srt_path(srt_root, files[1], "openai_whisper.medium"),
                [{"start": 0.0, "end": 2.0, "text": weak_text}],
            )

            summary = build_existing_srt_prompt_summary(
                str(root),
                primary_model="openai_whisper.medium",
                files_override=files,
            )

            self.assertEqual(summary["existing_srt_prefill_count"], 2)
            self.assertTrue(summary["asr_prompt_status"].startswith(multi_model.TERMINAL_LOW_QUALITY_STATUS))
            self.assertIn("低质量失败证据 01/02", summary["asr_prompt_status"])
            prompt_text = Path(summary["web_search_prompt_files"][0]).read_text(encoding="utf-8")
            self.assertIn("V1-0001_sample.wav", prompt_text)
            self.assertIn("V1-0002_sample.wav", prompt_text)
            self.assertIn("转写疑似崩坏", prompt_text)
            self.assertIn("[existing_srt.openai_whisper.medium] ああ", prompt_text)
            self.assertIn(weak_text, _srt_to_plain_text(_primary_srt_path(srt_root, files[1], "openai_whisper.medium")))


if __name__ == "__main__":
    unittest.main()
