import io
import sys
import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.lyrics import asr_runner
from app.lyrics.asr_runner import (
    WHISPER_JA_760M_REVISION,
    WHISPER_JA_760M_CUDA_REFERENCE_RTF,
    _WHISPER_JA_760M_SERVER,
    _WhisperJa760mServer,
    _whisper_ja_760m_cuda_timeout_budget,
    transcribe_ja,
)
from app.transcribe.multi_model import _transcribe_with_spec, parse_model_specs
from scripts import whisper_ja_760m_worker as worker
from scripts.whisper_ja_760m_worker import _format_srt_time, _write_srt


class WhisperJa760mRouteTests(unittest.TestCase):
    def test_windows_server_logs_model_load_and_startup_seconds(self):
        output = io.StringIO()
        ready = json.dumps(
            {
                "event": "READY",
                "ok": True,
                "revision": WHISPER_JA_760M_REVISION,
                "device": "cuda:0",
                "load_seconds": 2.5,
            }
        )

        class FakeProcess:
            pid = 123

            def __init__(self):
                self.stdin = io.StringIO()
                self.stdout = io.StringIO(ready + "\n")

            def poll(self):
                return None

            def terminate(self):
                return None

            def wait(self, timeout=None):
                return 0

        process = FakeProcess()
        server = _WhisperJa760mServer()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            runtime_python = root / "python.exe"
            runtime_python.write_bytes(b"")
            model_dir = root / "model"
            model_dir.mkdir()
            (model_dir / "config.json").write_text("{}", encoding="utf-8")
            (model_dir / "model.safetensors").write_bytes(b"")
            with (
                mock.patch.object(asr_runner.subprocess, "Popen", return_value=process),
                mock.patch.object(worker.sys, "stdout", output),
            ):
                timings = server._start_locked(runtime_python, model_dir, "cuda:0")
            server._stop_locked()

        self.assertIn("model_load_seconds=2.500", output.getvalue())
        self.assertIn("startup_seconds=", output.getvalue())
        self.assertEqual(timings["model_load_seconds"], 2.5)
        self.assertGreaterEqual(timings["startup_seconds"], 0)

    def test_server_ready_reports_model_load_seconds(self):
        stdout = io.StringIO()
        with (
            mock.patch.object(worker, "_load_runtime", return_value=(SimpleNamespace(device="cuda:0"), None, None)),
            mock.patch.object(worker.sys, "stdin", io.StringIO("")),
            mock.patch.object(worker.sys, "stdout", stdout),
            mock.patch.object(worker.time, "perf_counter", side_effect=[10.0, 12.5]),
        ):
            self.assertEqual(worker._server(Path("unused"), "cuda"), 0)

        ready = json.loads(stdout.getvalue())
        self.assertEqual(ready["event"], "READY")
        self.assertEqual(ready["device"], "cuda:0")
        self.assertEqual(ready["load_seconds"], 2.5)

    def test_cuda_timeout_budget_keeps_calibrated_floor_and_headroom(self):
        budget = _whisper_ja_760m_cuda_timeout_budget(273.4, 0.023088)

        self.assertAlmostEqual(budget["rtf"], WHISPER_JA_760M_CUDA_REFERENCE_RTF)
        self.assertAlmostEqual(
            budget["expected_seconds"],
            273.4 * WHISPER_JA_760M_CUDA_REFERENCE_RTF,
        )
        self.assertGreater(budget["timeout_seconds"], 15.0)
        self.assertGreater(budget["timeout_seconds"], 14.205)

    def test_cuda_timeout_budget_has_headroom_for_resolve_gpu_contention(self):
        audio_seconds = 162.85
        budget = _whisper_ja_760m_cuda_timeout_budget(audio_seconds)

        self.assertAlmostEqual(
            budget["timeout_seconds"],
            audio_seconds * WHISPER_JA_760M_CUDA_REFERENCE_RTF * 4.5,
        )
        self.assertGreater(budget["timeout_seconds"], 19.0)

    def test_cuda_timeout_budget_tracks_a_slower_measured_runtime(self):
        budget = _whisper_ja_760m_cuda_timeout_budget(100.0, 0.08)

        self.assertAlmostEqual(budget["rtf"], 0.08)
        self.assertAlmostEqual(budget["timeout_seconds"], 36.0)

    def test_server_protocol_keeps_non_ascii_transcript_ascii_safe(self):
        stdout = io.StringIO()
        stdin = io.StringIO('{"id": 7, "audio_path": "vocals.wav", "language": "ja"}\n')
        with (
            mock.patch.object(worker, "_load_runtime", return_value=(SimpleNamespace(device="cuda:0"),)),
            mock.patch.object(worker, "_transcribe", return_value={"text": "夜に駆ける"}),
            mock.patch.object(worker.sys, "stdin", stdin),
            mock.patch.object(worker.sys, "stdout", stdout),
        ):
            self.assertEqual(worker._server(Path("model"), "cuda"), 0)

        lines = stdout.getvalue().splitlines()
        self.assertTrue(all(line.isascii() for line in lines))
        self.assertEqual(json.loads(lines[1]), {"id": 7, "ok": True, "result": {"text": "夜に駆ける"}})

    def test_server_protocol_preserves_worker_traceback_on_inference_failure(self):
        stdout = io.StringIO()
        stdin = io.StringIO('{"id": 8, "audio_path": "vocals.wav", "language": "ja"}\n')
        with (
            mock.patch.object(worker, "_load_runtime", return_value=(SimpleNamespace(device="mps"),)),
            mock.patch.object(
                worker,
                "_transcribe",
                side_effect=OverflowError("number too large to fit in target type"),
            ),
            mock.patch.object(worker.sys, "stdin", stdin),
            mock.patch.object(worker.sys, "stdout", stdout),
        ):
            self.assertEqual(worker._server(Path("unused"), "mps"), 0)

        response = json.loads(stdout.getvalue().splitlines()[1])
        self.assertFalse(response["ok"])
        self.assertIn("OverflowError", response["traceback"])
        self.assertIn("_transcribe", response["traceback"])

    def test_default_model_spec_is_explicit_and_does_not_fall_back_to_small(self):
        self.assertEqual(
            parse_model_specs(None),
            [{"engine": "whisper_transformers", "model_size": "ja_760m"}],
        )

    def test_asr_runner_uses_pinned_cuda_server_and_returns_model_identity(self):
        expected = {
            "text": "あの日の夢",
            "segments": [{"start": 0.0, "end": 1.2, "text": "あの日の夢"}],
            "revision": WHISPER_JA_760M_REVISION,
            "device": "cuda:0",
        }
        with mock.patch.object(_WHISPER_JA_760M_SERVER, "transcribe", return_value=expected) as run:
            result = _transcribe_with_spec(
                "G:/audio/sample.wav",
                {"engine": "whisper_transformers", "model_size": "ja_760m"},
                {
                    "asr": {"language": "ja"},
                    "paths": {
                        "whisper_ja_760m_runtime_python": "G:/candidate/python.exe",
                        "whisper_ja_760m_model_path": "G:/candidate/model",
                    },
                },
                "cuda",
            )

        self.assertEqual(result["revision"], WHISPER_JA_760M_REVISION)
        self.assertEqual(result["engine"], "whisper_transformers")
        self.assertEqual(result["model_size"], "ja_760m")
        run.assert_called_once_with(
            Path("G:/audio/sample.wav"),
            language="ja",
            runtime_python=Path("G:/candidate/python.exe"),
            model_path=Path("G:/candidate/model"),
            device="cuda",
        )

    def test_asr_runner_rejects_unknown_selector_instead_of_falling_back(self):
        with self.assertRaisesRegex(ValueError, "Unsupported Whisper-JA 760M model selector"):
            transcribe_ja("missing.wav", engine="whisper_transformers", model_size="small", device="cuda")

    def test_srt_export_preserves_native_timestamp_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.srt"
            method = _write_srt(
                path,
                [{"start": 1.25, "end": 2.5, "text": "あの日の夢"}],
                "あの日の夢",
                5.0,
            )

            self.assertEqual(method, "Whisper timestamp tokens (20 ms units)")
            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "1\n00:00:01,250 --> 00:00:02,500\nあの日の夢\n",
            )

    def test_timestamp_formatter_rounds_to_milliseconds(self):
        self.assertEqual(_format_srt_time(3661.2346), "01:01:01,235")

    def test_batch_session_reuses_model_and_timeout_history_across_batches(self):
        class FakeServer:
            def __init__(self):
                self.starts = 0
                self.stops = 0

            def start(self):
                self.starts += 1
                return 0.5 if self.starts == 1 else 0.0

            def transcribe(self, audio_path, language, timeout_seconds):
                return {
                    "text": "あの日の夢",
                    "segments": [{"start": 0.0, "end": 0.8, "text": "あの日の夢"}],
                    "inference_seconds": 0.2,
                    "device": "mps",
                }

            def stop(self):
                self.stops += 1

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio_dir = root / "audio"
            audio_dir.mkdir()
            audio_path = audio_dir / "0000000000000001.wav"
            with wave.open(str(audio_path), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16_000)
                audio.writeframes(b"\0\0" * 16_000)

            server = FakeServer()
            history = {"audio_seconds": 0.0, "inference_seconds": 0.0, "completed": 0.0}
            first_manifest = root / "batch-1.json"
            first_manifest.write_text(
                json.dumps(
                    {
                        "language": "ja",
                        "items": [{"task_id": "0000000000000001", "source_name": "first.wav", "input": "audio/0000000000000001.wav"}],
                    }
                ),
                encoding="utf-8",
            )
            first_output = root / "output-1"
            self.assertEqual(
                worker._batch(
                    first_manifest,
                    first_output,
                    root / "model",
                    "mps",
                    server=server,
                    history=history,
                    initial_load_seconds=12.0,
                ),
                0,
            )
            first_result = json.loads((first_output / "result.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(first_result["items"][0]["attempts"][0]["worker_load_seconds"], 12.5)

            second_manifest = root / "batch-2.json"
            second_manifest.write_text(
                json.dumps(
                    {
                        "language": "ja",
                        "items": [{"task_id": "0000000000000002", "source_name": "second.wav", "input": "audio/0000000000000001.wav"}],
                    }
                ),
                encoding="utf-8",
            )
            second_output = root / "output-2"
            self.assertEqual(
                worker._batch(
                    second_manifest,
                    second_output,
                    root / "model",
                    "mps",
                    server=server,
                    history=history,
                ),
                0,
            )
            second_result = json.loads((second_output / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(second_result["items"][0]["adaptive_timeout"]["baseline_samples"], 1)
            self.assertEqual(server.starts, 2)
            self.assertEqual(server.stops, 0)
            self.assertEqual(history["audio_seconds"], 2.0)

    def test_batch_result_keeps_remote_worker_traceback_for_failed_item(self):
        class FakeServer:
            def start(self):
                return 0.0

            def transcribe(self, audio_path, language, timeout_seconds):
                error = RuntimeError("OverflowError: number too large to fit in target type")
                error.remote_traceback = (
                    "Traceback (most recent call last):\n"
                    "  File \"worker.py\", line 77, in _transcribe\n"
                    "OverflowError: number too large to fit in target type"
                )
                raise error

            def stop(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio_dir = root / "audio"
            audio_dir.mkdir()
            audio_path = audio_dir / "sample.wav"
            with wave.open(str(audio_path), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16_000)
                audio.writeframes(b"\0\0" * 16_000)

            manifest = root / "batch.json"
            manifest.write_text(
                json.dumps(
                    {
                        "language": "ja",
                        "items": [
                            {"task_id": "0000000000000001", "source_name": "sample.wav", "input": "audio/sample.wav"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            output = root / "out"

            self.assertEqual(
                worker._batch(manifest, output, root / "model", "mps", server=FakeServer()),
                1,
            )

            payload = json.loads((output / "result.json").read_text(encoding="utf-8"))
            attempt = payload["items"][0]["attempts"][0]
            self.assertIn("OverflowError", attempt["traceback"])
            self.assertIn("line 77", attempt["traceback"])

    def test_timeout_retry_gets_larger_budget_and_success_updates_throughput_history(self):
        class FakeServer:
            def __init__(self):
                self.timeouts = []
                self.calls = 0
                self.starts = 0
                self.stops = 0

            def start(self):
                self.starts += 1
                return 0.0

            def transcribe(self, audio_path, language, timeout_seconds):
                self.timeouts.append(timeout_seconds)
                self.calls += 1
                if self.calls == 1:
                    raise TimeoutError("first attempt exceeded its adaptive budget")
                return {
                    "text": "あの日の夢",
                    "segments": [{"start": 0.0, "end": 0.8, "text": "あの日の夢"}],
                    "inference_seconds": 20.0 if self.calls == 2 else 0.25,
                    "device": "mps",
                }

            def stop(self):
                self.stops += 1

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio_dir = root / "audio"
            audio_dir.mkdir()
            audio_path = audio_dir / "sample.wav"
            with wave.open(str(audio_path), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16_000)
                audio.writeframes(b"\0\0" * 16_000)

            manifest = root / "batch.json"
            manifest.write_text(
                json.dumps(
                    {
                        "language": "ja",
                        "items": [
                            {"task_id": "0000000000000001", "source_name": "first.wav", "input": "audio/sample.wav"},
                            {"task_id": "0000000000000002", "source_name": "second.wav", "input": "audio/sample.wav"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            server = FakeServer()
            history = {"audio_seconds": 0.0, "inference_seconds": 0.0, "completed": 0.0}
            output = root / "out"

            self.assertEqual(worker._batch(manifest, output, root / "model", "mps", server=server, history=history), 0)

            payload = json.loads((output / "result.json").read_text(encoding="utf-8"))
            first, second = payload["items"]
            self.assertEqual(server.timeouts, [15.0, 30.0, 40.0])
            self.assertEqual(first["adaptive_timeout"]["retry_timeout_seconds"], 30.0)
            self.assertEqual([attempt["timeout_seconds"] for attempt in first["attempts"]], [15.0, 30.0])
            self.assertEqual(second["adaptive_timeout"]["baseline_samples"], 1)
            self.assertEqual(second["adaptive_timeout"]["rtf"], 20.0)
            self.assertEqual(history["audio_seconds"], 2.0)
            self.assertEqual(history["inference_seconds"], 20.25)
            self.assertEqual(server.stops, 1)

    def test_mps_cold_start_timeout_uses_same_model_measured_reference(self):
        class FakeServer:
            def __init__(self):
                self.timeouts = []

            def start(self):
                return 0.0

            def transcribe(self, audio_path, language, timeout_seconds):
                self.timeouts.append(timeout_seconds)
                return {
                    "text": "あの日の夢",
                    "segments": [{"start": 0.0, "end": 0.8, "text": "あの日の夢"}],
                    "inference_seconds": 58.0,
                    "device": "mps",
                }

            def stop(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio_dir = root / "audio"
            audio_dir.mkdir()
            audio_path = audio_dir / "sample.wav"
            with wave.open(str(audio_path), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16_000)
                audio.writeframes(b"\0\0" * 16_000)

            manifest = root / "batch.json"
            manifest.write_text(
                json.dumps(
                    {
                        "language": "ja",
                        "items": [{"task_id": "0000000000000001", "source_name": "sample.wav", "input": "audio/sample.wav"}],
                    }
                ),
                encoding="utf-8",
            )
            server = FakeServer()
            with mock.patch.object(worker, "_duration_seconds", return_value=250.0):
                self.assertEqual(worker._batch(manifest, root / "out", root / "model", "mps", server=server), 0)

            payload = json.loads((root / "out" / "result.json").read_text(encoding="utf-8"))
            timeout = 250.0 * worker.MAC_REFERENCE_RTF * 2.0
            self.assertAlmostEqual(server.timeouts[0], timeout)
            self.assertGreater(server.timeouts[0], 100.0)
            self.assertEqual(payload["items"][0]["adaptive_timeout"]["baseline_samples"], 0)
            self.assertAlmostEqual(payload["items"][0]["adaptive_timeout"]["rtf"], worker.MAC_REFERENCE_RTF)


if __name__ == "__main__":
    unittest.main()
