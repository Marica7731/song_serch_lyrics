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
                "00:00:00:00 00:00:03:55 00:00:00:00 00:00:03:55\n",
                encoding="utf-8",
            )
            ale = root / "Timeline 130.ale"
            ale.write_text(
                "Heading\nFPS\t60\n\nColumn\n"
                "Name\tSource File Path\tDisplay Name\n\nData\n"
                "[2026-07-26][s9MI4cUZ3WA]clip.mp4\t\tclip.mp4\n",
                encoding="utf-8",
            )

            plan = MODULE.build_slice_plan(
                root=root,
                edl_path=edl,
                ale_path=ale,
                selected_video_ids={"s9MI4cUZ3WA"},
            )

            self.assertEqual(plan[0].source, str(source))

    def test_materialize_seeks_after_input_and_completes_manifest(self):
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
            self.assertLess(command.index("-i"), command.index("-ss"))
            self.assertEqual(command[command.index("-i") + 1], str(source))
            self.assertEqual(command[command.index("-ss") + 1], "313.733333")
            self.assertIn("-ar", command)
            self.assertEqual(command[command.index("-ar") + 1], "16000")
            self.assertEqual(report["status"], "complete")
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "complete")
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


if __name__ == "__main__":
    unittest.main()
