from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "materialize_edl_audio_slices.py"
)
SPEC = importlib.util.spec_from_file_location("materialize_edl_audio_slices", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class MaterializeEdlAudioSlicesTests(unittest.TestCase):
    def test_configure_stdio_uses_utf8_for_windows_console(self):
        stdout = mock.Mock()
        stderr = mock.Mock()
        with mock.patch.object(MODULE.sys, "stdout", stdout), mock.patch.object(
            MODULE.sys, "stderr", stderr
        ):
            MODULE._configure_stdio()
        stdout.reconfigure.assert_called_once_with(
            encoding="utf-8", errors="replace"
        )
        stderr.reconfigure.assert_called_once_with(
            encoding="utf-8", errors="replace"
        )

    def test_timecode_uses_frames(self):
        self.assertAlmostEqual(
            MODULE.timecode_to_seconds("00:05:13:44", 60.0),
            313.7333333333,
        )

    def test_build_plan_uses_source_path_and_global_event_number(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "[2026-07-24][h3mL2ea00KI]source.mp4"
            source.write_bytes(b"source")
            edl = root / "Timeline 124.edl"
            edl.write_text(
                "318  AX       V     C        "
                "00:05:13:44 00:08:08:57 00:00:00:00 00:02:55:13\n",
                encoding="utf-8",
            )
            ale = root / "Timeline 124.ale"
            ale.write_text(
                "Heading\nFPS\t60\n\nColumn\n"
                "Name\tSource File Path\tDisplay Name\n\nData\n"
                f"{source.name}\t{source}\t{source.name}\n",
                encoding="utf-8",
            )

            plan = MODULE.build_slice_plan(
                root=root,
                edl_path=edl,
                ale_path=ale,
                selected_video_ids={"h3mL2ea00KI"},
            )

            self.assertEqual(len(plan), 1)
            self.assertEqual(plan[0].event_number, 318)
            self.assertEqual(plan[0].source, str(source))
            self.assertAlmostEqual(plan[0].start_seconds, 313.7333333333)
            self.assertAlmostEqual(plan[0].duration_seconds, 175.2166666667)
            self.assertTrue(plan[0].output.endswith("V1-0318_h3mL2ea00KI.wav"))
            self.assertIn("ASR音频切片", plan[0].output)
            self.assertNotIn("恢复切片", plan[0].output)

            external_root = root / "_asr_work"
            external_plan = MODULE.build_slice_plan(
                root=root,
                edl_path=edl,
                ale_path=ale,
                selected_video_ids={"h3mL2ea00KI"},
                output_root=external_root,
                audio_format="wav",
            )
            self.assertTrue(external_plan[0].output.startswith(str(external_root)))
            self.assertNotIn(".mkv", external_plan[0].output)

    def test_rejects_ale_edl_count_mismatch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            edl = root / "sample.edl"
            edl.write_text(
                "001 AX V C 00:00:01:00 00:00:02:00 "
                "00:00:00:00 00:00:01:00\n",
                encoding="utf-8",
            )
            ale = root / "sample.ale"
            ale.write_text(
                "Heading\nFPS\t60\n\nColumn\n"
                "Name\tSource File Path\n\nData\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(MODULE.MaterializeError, "ALE 没有 Data 行"):
                MODULE.build_slice_plan(
                    root=root,
                    edl_path=edl,
                    ale_path=ale,
                    selected_video_ids={"h3mL2ea00KI"},
                )

    def test_build_plan_falls_back_to_local_event_file_when_ale_source_is_blank(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "[2026-07-26][s9MI4cUZ3WA]clip" / "V1-0121_[2026-07-26][s9MI4cUZ3WA]clip.mp4"
            source.parent.mkdir()
            source.write_bytes(b"source")
            edl = root / "Timeline 130.edl"
            edl.write_text(
                "121  AX       V     C        "
                "00:00:00:00 00:00:03:55 00:00:00:00 00:00:03:55\n"
                "122  AX       V     C        "
                "00:00:03:55 00:00:07:50 00:00:03:55 00:00:07:50\n",
                encoding="utf-8",
            )
            ale = root / "Timeline 130.ale"
            ale.write_text(
                "Heading\nFPS\t60\n\nColumn\n"
                "Name\tSource File Path\tDisplay Name\n\nData\n"
                "[2026-07-26][s9MI4cUZ3WA]clip.mp4\t\tclip.mp4\n"
                f"[2026-07-26][s9MI4cUZ3WA]clip.mp4\t{source}\tclip.mp4\n",
                encoding="utf-8",
            )
            ffprobe = root / "ffprobe.exe"
            completed = mock.Mock(
                returncode=0,
                stdout=json.dumps(
                    {"format": {"duration": "600.0"}}
                ).encode("utf-8"),
                stderr=b"",
            )
            with mock.patch.object(MODULE.subprocess, "run", return_value=completed):
                plan = MODULE.build_slice_plan(
                    root=root,
                    edl_path=edl,
                    ale_path=ale,
                    selected_video_ids={"s9MI4cUZ3WA"},
                    ffprobe=ffprobe,
                )

            self.assertEqual(plan[0].source, str(source))

    def test_build_plan_derives_composite_slice_source_position_from_offset(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "[2026-08-13][RQzJjzBFm2A]stream.mp4"
            source.write_bytes(b"source")
            edl = root / "Timeline 157.edl"
            # 017 普通行提供 src/rec 偏移；018 复合片段(src==rec) src_in 是时间轴。
            edl.write_text(
                "017  AX       V     C        "
                "00:30:29:56 00:31:12:09 02:46:16:56 02:46:59:09\n"
                "018  AX       V     C        "
                "02:48:33:36 02:51:25:55 02:48:33:36 02:51:25:55\n"
                "*ASC_SOP (1.000000 1.000000 1.000000)"
                "(0.000000 0.000000 0.000000)(1.000000 1.000000 1.000000)\n",
                encoding="utf-8",
            )
            ale = root / "Timeline 157.ale"
            ale.write_text(
                "Heading\nFPS\t60\n\nColumn\n"
                "Name\tSource File Path\tDisplay Name\n\nData\n"
                f"{source.name}\t{source}\tstream\n"
                f"{source.name}\t{source}\tstream\n",
                encoding="utf-8",
            )
            ffprobe = root / "ffprobe.exe"
            completed = mock.Mock(
                returncode=0,
                stdout=json.dumps({"format": {"duration": "30000.0"}}).encode("utf-8"),
                stderr=b"",
            )
            with mock.patch.object(MODULE.subprocess, "run", return_value=completed):
                plan = MODULE.build_slice_plan(
                    root=root,
                    edl_path=edl,
                    ale_path=ale,
                    selected_video_ids={"RQzJjzBFm2A"},
                    ffprobe=ffprobe,
                )
            # 017 普通行：src_in=1829.933 rec=9976 offset=-8146.067
            ev18 = next(p for p in plan if p.event_number == 18)
            # 018 复合：src_in=10113.6(时间轴) -> 源内 = 10113.6 + (-8146.067) ≈ 1967.53
            self.assertAlmostEqual(ev18.start_seconds, 10113.6 - 8146.0667, places=1)
            self.assertAlmostEqual(ev18.duration_seconds, 172.3, places=1)
            self.assertEqual(ev18.source, str(source))


    def test_materialize_uses_fast_input_seek_and_completes_manifest(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.mp4"
            output = root / "slices" / "V1-0318_h3mL2ea00KI.wav"
            ffmpeg = root / "ffmpeg.exe"
            ffprobe = root / "ffprobe.exe"
            manifest = root / "manifest.json"
            source.write_bytes(b"source")
            ffmpeg.write_bytes(b"ffmpeg")
            ffprobe.write_bytes(b"ffprobe")
            plan = [
                MODULE.SlicePlan(
                    event_number=318,
                    video_id="h3mL2ea00KI",
                    source=str(source),
                    output=str(output),
                    src_in_timecode="00:05:13:44",
                    src_out_timecode="00:08:08:57",
                    start_seconds=313.733333,
                    duration_seconds=175.216667,
                )
            ]

            completed = mock.Mock(returncode=0, stdout=b"", stderr=b"")
            with (
                mock.patch.object(MODULE.subprocess, "run", return_value=completed) as run,
                mock.patch.object(
                    MODULE,
                    "_probe_output",
                    return_value={
                        "bytes": 1234,
                        "actual_duration_seconds": 175.216,
                        "duration_error_seconds": -0.000667,
                        "audio_only": True,
                    },
                ),
            ):
                report = MODULE.materialize(
                    plan=plan,
                    ffmpeg=ffmpeg,
                    manifest_path=manifest,
                    timeout_seconds=180,
                    overwrite=True,
                )

            command = run.call_args.args[0]
            self.assertLess(command.index("-ss"), command.index("-i"))
            self.assertEqual(command[command.index("-i") + 1], str(source))
            self.assertEqual(command[command.index("-ss") + 1], "313.733333")
            self.assertIn("-ar", command)
            self.assertEqual(command[command.index("-ar") + 1], "16000")
            self.assertEqual(report["status"], "complete")
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "complete")
            self.assertEqual(saved["schema_version"], 2)
            self.assertEqual(len(saved["task_fingerprint"]), 64)
            self.assertEqual(len(saved["results"][0]["item_fingerprint"]), 64)
            self.assertEqual(saved["completed"], 1)
            self.assertEqual(saved["created"], 1)
            self.assertEqual(saved["results"][0]["duration_seconds"], 175.216667)
            self.assertEqual(saved["results"][0]["actual_duration_seconds"], 175.216)
            self.assertEqual(saved["results"][0]["duration_error_seconds"], -0.000667)
            self.assertAlmostEqual(
                saved["max_abs_duration_error_seconds"],
                0.000667,
            )
            self.assertAlmostEqual(
                saved["mean_abs_duration_error_seconds"],
                0.000667,
            )

    def test_probe_rejects_duration_drift_over_one_tenth_second(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            output = root / "slice.mkv"
            output.write_bytes(b"slice")
            completed = mock.Mock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "streams": [{"codec_type": "audio"}],
                        "format": {"duration": "10.101"},
                    }
                ).encode("utf-8"),
                stderr=b"",
            )
            with mock.patch.object(MODULE.subprocess, "run", return_value=completed):
                with self.assertRaisesRegex(MODULE.MaterializeError, "时长异常"):
                    MODULE._probe_output(root / "ffprobe.exe", output, 10.0)

    def test_probe_raises_corrupt_for_empty_duration(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            output = root / "slice.wav"
            output.write_bytes(b"\x00" * 78)
            completed = mock.Mock(
                returncode=0,
                stdout=json.dumps(
                    {
                        "streams": [{"codec_type": "audio"}],
                        "format": {"duration": "0.000"},
                    }
                ).encode("utf-8"),
                stderr=b"",
            )
            with mock.patch.object(MODULE.subprocess, "run", return_value=completed):
                with self.assertRaises(MODULE.CorruptOutputError):
                    MODULE._probe_output(root / "ffprobe.exe", output, 172.317)

    def test_materialize_rebuilds_truncated_existing_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.mp4"
            output = root / "slices" / "V1-0318_h3mL2ea00KI.wav"
            ffmpeg = root / "ffmpeg.exe"
            ffprobe = root / "ffprobe.exe"
            manifest = root / "manifest.json"
            source.write_bytes(b"source")
            ffmpeg.write_bytes(b"ffmpeg")
            ffprobe.write_bytes(b"ffprobe")
            output.parent.mkdir(parents=True)
            output.write_bytes(b"\x00" * 78)  # truncated leftover from an interrupted run
            plan = [
                MODULE.SlicePlan(
                    event_number=318,
                    video_id="h3mL2ea00KI",
                    source=str(source),
                    output=str(output),
                    src_in_timecode="00:05:13:44",
                    src_out_timecode="00:08:08:57",
                    start_seconds=313.733333,
                    duration_seconds=175.216667,
                )
            ]

            completed = mock.Mock(returncode=0, stdout=b"", stderr=b"")
            probe_ok = {
                "bytes": 1234,
                "actual_duration_seconds": 175.216,
                "duration_error_seconds": -0.000667,
                "audio_only": True,
            }
            with (
                mock.patch.object(MODULE.subprocess, "run", return_value=completed) as run,
                mock.patch.object(
                    MODULE,
                    "_probe_output",
                    side_effect=[
                        MODULE.CorruptOutputError("输出时长为空: slice.wav"),
                        probe_ok,
                    ],
                ),
            ):
                report = MODULE.materialize(
                    plan=plan,
                    ffmpeg=ffmpeg,
                    manifest_path=manifest,
                    timeout_seconds=180,
                    overwrite=False,
                )

            # The corrupted leftover must be deleted and regenerated via ffmpeg.
            self.assertEqual(report["results"][0]["status"], "created")
            self.assertEqual(report["created"], 1)
            self.assertEqual(run.call_count, 1)
            self.assertFalse(output.exists())

    def test_batch_prune_recycles_only_unrelated_recovery_directories(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "work"
            current = root / "[2026-07-29][aaa11111111]恢复切片"
            stale = root / "[2026-07-27][bbb22222222]恢复切片"
            current.mkdir(parents=True)
            stale.mkdir()

            with mock.patch.object(MODULE, "_send_to_recycle_bin") as recycle:
                report = MODULE.recycle_unrelated_recovery_directories(
                    root,
                    {"aaa11111111"},
                )

            recycle.assert_called_once_with(stale)
            self.assertEqual(report["kept"], [str(current.resolve())])
            self.assertEqual(len(report["recycled"]), 1)

    def test_batch_prune_recycles_only_verified_stale_legacy_workspaces(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "work"
            root.mkdir()

            legacy_audio = root / "audio_timeline144_gaps_20260804"
            legacy_audio.mkdir()
            (legacy_audio / "workspace_cleanup.json").write_text("{}", encoding="utf-8")
            (legacy_audio / "materialized_audio_slices.json").write_text(
                json.dumps(
                    {
                        "results": [
                            {
                                "video_id": "bbb22222222",
                                "output": str(
                                    legacy_audio
                                    / "[2026-08-01][bbb22222222]恢复切片"
                                    / "V1-0001_bbb22222222.wav"
                                ),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            legacy_asr = root / "asr_results_A_20260804"
            (legacy_asr / "srt").mkdir(parents=True)
            (legacy_asr / "_cache").mkdir()
            (legacy_asr / "run.log").write_text("generated", encoding="utf-8")
            (legacy_asr / "srt" / "V1-0002_ccc33333333.model.srt").write_text(
                "generated",
                encoding="utf-8",
            )

            legacy_retry = root / "retry_large_v3_20260729"
            (legacy_retry / "srt").mkdir(parents=True)
            (legacy_retry / "_cache").mkdir()
            (legacy_retry / "srt" / "V1-0003_ddd44444444.model.srt").write_text(
                "generated",
                encoding="utf-8",
            )

            current_legacy = root / "asr_results_current_20260812"
            (current_legacy / "srt").mkdir(parents=True)
            (current_legacy / "_cache").mkdir()
            (current_legacy / "run.log").write_text("generated", encoding="utf-8")
            (current_legacy / "srt" / "V1-0004_aaa11111111.model.srt").write_text(
                "generated",
                encoding="utf-8",
            )

            unverified = root / "asr_results_notes_20260804"
            unverified.mkdir()
            (unverified / "personal.txt").write_text("keep", encoding="utf-8")
            unrelated = root / "user_audio_archive"
            unrelated.mkdir()
            (unrelated / "recording.wav").write_bytes(b"keep")

            with mock.patch.object(MODULE, "_send_to_recycle_bin") as recycle:
                report = MODULE.recycle_unrelated_recovery_directories(
                    root,
                    {"aaa11111111"},
                )

            recycled_paths = {call.args[0] for call in recycle.call_args_list}
            self.assertEqual(
                recycled_paths,
                {legacy_audio, legacy_asr, legacy_retry},
            )
            self.assertEqual(len(report["legacy_recycled"]), 3)
            self.assertEqual(len(report["legacy_kept"]), 1)
            self.assertEqual(
                report["legacy_kept"][0]["path"],
                str(current_legacy.resolve()),
            )
            self.assertEqual(len(report["ignored"]), 1)
            self.assertEqual(
                report["ignored"][0]["path"],
                str(unverified.resolve()),
            )
            self.assertNotIn(unrelated, recycled_paths)

    def test_workspace_resume_requires_matching_plan_manifest(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "work"
            source = Path(temp_dir) / "source.mp4"
            output = root / "[2026-07-29][aaa11111111]恢复切片" / "V1-0007_aaa11111111.wav"
            manifest = root / "materialized_audio_slices.json"
            output.parent.mkdir(parents=True)
            source.write_bytes(b"source")
            output.write_bytes(b"wav")
            item = MODULE.SlicePlan(
                event_number=7,
                video_id="aaa11111111",
                source=str(source),
                output=str(output),
                src_in_timecode="00:00:10:00",
                src_out_timecode="00:00:20:00",
                start_seconds=10.0,
                duration_seconds=10.0,
            )
            manifest.write_text(
                json.dumps(
                    {
                        "results": [
                            {
                                **MODULE.asdict(item),
                                "item_fingerprint": MODULE.plan_item_fingerprint(item),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.object(MODULE, "_send_to_recycle_bin") as recycle:
                report = MODULE.prepare_materialization_workspace(
                    root,
                    [item],
                    manifest,
                )

            recycle.assert_not_called()
            self.assertEqual(report["resumable"], [str(output.resolve())])

    def test_complete_legacy_workspace_is_renamed_without_losing_srt_cache(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "work"
            source = Path(temp_dir) / "source.mp4"
            source.write_bytes(b"source")
            legacy_dir = root / "[2026-08-10][aaa11111111]恢复切片"
            current_dir = root / "[2026-08-10][aaa11111111]ASR音频切片"
            legacy_output = legacy_dir / "V1-0007_aaa11111111.wav"
            legacy_output.parent.mkdir(parents=True)
            legacy_output.write_bytes(b"R" * 128)
            (legacy_dir / "_lyrics_compare" / "srt").mkdir(parents=True)
            (legacy_dir / "_lyrics_compare" / "srt" / "keep.srt").write_text(
                "keep",
                encoding="utf-8",
            )
            current_item = MODULE.SlicePlan(
                event_number=7,
                video_id="aaa11111111",
                source=str(source),
                output=str(current_dir / legacy_output.name),
                src_in_timecode="00:00:10:00",
                src_out_timecode="00:00:20:00",
                start_seconds=10.0,
                duration_seconds=10.0,
            )
            legacy_item = MODULE.SlicePlan(
                **{**MODULE.asdict(current_item), "output": str(legacy_output)}
            )
            manifest = root / "materialized_audio_slices.json"
            manifest.write_text(
                json.dumps({"results": [{**MODULE.asdict(legacy_item)}]}),
                encoding="utf-8",
            )

            with mock.patch.object(MODULE, "_send_to_recycle_bin") as recycle:
                report = MODULE.prepare_materialization_workspace(
                    root,
                    [current_item],
                    manifest,
                )

            recycle.assert_not_called()
            self.assertFalse(legacy_dir.exists())
            self.assertTrue((current_dir / legacy_output.name).is_file())
            self.assertTrue((current_dir / "_lyrics_compare" / "srt" / "keep.srt").is_file())
            self.assertEqual(len(report["migrated"]), 1)


if __name__ == "__main__":
    unittest.main()


class CompositeSliceZeroStartTests(unittest.TestCase):
    """Composite/insert EDL rows (src=0 placeholder) cut from the original source.

    A row like ``007 AX V C 00:00:00:00 00:04:14:26 01:09:49:29 01:14:03:55``
    has src=0 as a placeholder; the audio slice must still come from the
    original footage (same-video source), never from a DaVinci render slice.
    """

    def test_zero_start_insert_row_uses_same_video_source(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "[2026-08-18][RFFfmeevJWo]stream.mp4"
            source.write_bytes(b"source")
            edl = root / "Timeline 164.edl"
            edl.write_text(
                "006  AX       V     C        "
                "00:10:00:00 00:14:00:00 01:16:00:00 01:20:00:00\n"
                "007  AX       V     C        "
                "00:00:00:00 00:04:14:26 01:09:49:29 01:14:03:55\n"
                "*ASC_SOP (1.000000 1.000000 1.000000)"
                "(0.000000 0.000000 0.000000)(1.000000 1.000000 1.000000)\n",
                encoding="utf-8",
            )
            ale = root / "Timeline 164.ale"
            ale.write_text(
                "Heading\nFPS\t60\n\nColumn\n"
                "Name\tSource File Path\tDisplay Name\n\nData\n"
                f"[2026-08-18][RFFfmeevJWo]stream\t{source}\t006\n"
                f"[2026-08-18][RFFfmeevJWo]stream\t\t007\n",
                encoding="utf-8",
            )
            ffprobe = root / "ffprobe.exe"
            completed = mock.Mock(
                returncode=0,
                stdout=json.dumps({"format": {"duration": "30000.0"}}).encode("utf-8"),
                stderr=b"",
            )
            with mock.patch.object(MODULE.subprocess, "run", return_value=completed):
                plan = MODULE.build_slice_plan(
                    root=root,
                    edl_path=edl,
                    ale_path=ale,
                    selected_video_ids={"RFFfmeevJWo"},
                    ffprobe=ffprobe,
                )
            ev7 = next(p for p in plan if p.event_number == 7)
            # 缺源行补齐为同视频原片；src=0 占位且 offset 修正为负时不改动，
            # 保持从源开头按 EDL 时长切（原片时长足够时内容正确）。
            self.assertEqual(ev7.source, str(source))
            self.assertAlmostEqual(ev7.duration_seconds, 254.433333, places=3)


class MissingSourceRowFallsBackToSameVideoSourceTests(unittest.TestCase):
    """ALE 个别行漏 Source File Path 时，用同视频其他行的源路径补齐。"""

    def test_blank_source_row_reuses_same_video_source(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "[2026-09-06][rWP88z7QN1Q]stream.mp4"
            source.write_bytes(b"source")
            edl = root / "Timeline 191.edl"
            edl.write_text(
                "020  AX       V     C        "
                "00:03:47:34 00:08:30:32 02:00:44:00 02:05:27:00\n"
                "021  AX       V     C        "
                "00:08:30:32 00:12:00:00 02:05:27:00 02:08:56:00\n",
                encoding="utf-8",
            )
            ale = root / "Timeline 191.ale"
            # 事件 20（第1行）缺 Source File Path；事件 21（第2行）有源。
            ale.write_text(
                "Heading\nFPS\t60\n\nColumn\n"
                "Name\tSource File Path\tDisplay Name\n\nData\n"
                f"[2026-09-06][rWP88z7QN1Q]stream\t\t20\n"
                f"[2026-09-06][rWP88z7QN1Q]stream\t{source}\t21\n",
                encoding="utf-8",
            )
            ffprobe = root / "ffprobe.exe"
            completed = mock.Mock(
                returncode=0,
                stdout=json.dumps({"format": {"duration": "10800.0"}}).encode("utf-8"),
                stderr=b"",
            )
            with mock.patch.object(MODULE.subprocess, "run", return_value=completed):
                plan = MODULE.build_slice_plan(
                    root=root,
                    edl_path=edl,
                    ale_path=ale,
                    selected_video_ids={"rWP88z7QN1Q"},
                    ffprobe=ffprobe,
                )
            self.assertEqual(len(plan), 2)
            # 缺源的事件 20 复用同视频源，且用 EDL 源时间正常切（未整片）。
            ev20 = next(p for p in plan if p.event_number == 20)
            self.assertEqual(ev20.source, str(source))
            self.assertAlmostEqual(ev20.start_seconds, 227.5666667, places=3)
            self.assertAlmostEqual(ev20.duration_seconds, 282.9666667, places=3)
