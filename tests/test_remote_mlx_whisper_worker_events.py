import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import remote_mlx_whisper_worker as worker


class _RecordingStderr(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.flush_calls = 0

    def flush(self) -> None:
        self.flush_calls += 1
        super().flush()


def _write_manifest(root: Path, *, job_id: str = "job-safe-123") -> Path:
    manifest_path = root / "job.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "job_id": job_id,
                "model": "mock-mlx-model",
                "language": "auto",
                "items": [
                    {
                        "task_id": "1111111111111111",
                        "source_name": "C:\\private\\credentials\\V1-0001_safe.wav",
                        "input": "audio/1111111111111111.wav",
                    },
                    {
                        "task_id": "2222222222222222",
                        "source_name": "V1-0002_safe.wav",
                        "input": "audio/2222222222222222.wav",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return manifest_path


def _transcription(text: str) -> dict:
    return {
        "text": text,
        "language": "ja",
        "segments": [{"start": 0.0, "end": 1.25, "text": text}],
    }


def _parse_events(stderr_text: str) -> list[dict]:
    lines = [line for line in stderr_text.splitlines() if line]
    for line in lines:
        if not line.startswith(worker.EVENT_PREFIX):
            raise AssertionError(f"unexpected stderr line: {line!r}")
    return [json.loads(line[len(worker.EVENT_PREFIX) :]) for line in lines]


class RemoteMlxWhisperWorkerEventTests(unittest.TestCase):
    def test_success_events_are_ordered_counted_flushed_and_stdout_clean(self):
        fake_mlx = SimpleNamespace(
            transcribe=mock.Mock(
                side_effect=[
                    _transcription("PRIVATE LYRICS ONE"),
                    _transcription("PRIVATE LYRICS TWO"),
                ]
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = _write_manifest(root)
            stderr = _RecordingStderr()
            stdout = io.StringIO()
            with mock.patch.dict(sys.modules, {"mlx_whisper": fake_mlx}), mock.patch.object(
                worker, "_load_pcm_wav", return_value=object()
            ), redirect_stderr(stderr), redirect_stdout(stdout):
                report = worker.run(manifest_path, root / "output")

        events = _parse_events(stderr.getvalue())
        self.assertEqual(
            [event["event"] for event in events],
            [
                "worker_started",
                "task_started",
                "task_finished",
                "task_started",
                "task_finished",
                "worker_finished",
            ],
        )
        self.assertEqual(stdout.getvalue(), "")
        self.assertGreaterEqual(stderr.flush_calls, len(events))
        self.assertEqual(report["planned"], 2)
        self.assertEqual(report["completed"], 2)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(events[0]["completed"], 0)
        self.assertEqual(events[2]["completed"], 1)
        self.assertEqual(events[4]["completed"], 2)
        self.assertEqual(events[-1]["failed_attempts"], 0)
        self.assertTrue(events[-1]["success"])
        self.assertEqual(events[1]["source_name"], "V1-0001_safe.wav")
        self.assertNotIn("C:\\private", stderr.getvalue())
        for event in events:
            self.assertEqual(event["schema_version"], 1)
            self.assertEqual(event["job_id"], "job-safe-123")
            self.assertEqual(event["host"], "mac")
            self.assertEqual(event["phase"], "asr")
            self.assertEqual(event["planned"], 2)
            self.assertNotIn("PRIVATE LYRICS", json.dumps(event))
            self.assertNotIn(str(root), json.dumps(event))

    def test_failed_item_emits_safe_failure_then_continues(self):
        fake_mlx = SimpleNamespace(
            transcribe=mock.Mock(
                side_effect=[
                    RuntimeError("credential SECRET at /private/task/audio.wav"),
                    _transcription("SECOND PRIVATE LYRICS"),
                ]
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = _write_manifest(root)
            stderr = _RecordingStderr()
            with mock.patch.dict(sys.modules, {"mlx_whisper": fake_mlx}), mock.patch.object(
                worker, "_load_pcm_wav", return_value=object()
            ), redirect_stderr(stderr):
                report = worker.run(manifest_path, root / "output")

        events = _parse_events(stderr.getvalue())
        task_finished = [event for event in events if event["event"] == "task_finished"]
        self.assertEqual(len(task_finished), 2)
        self.assertFalse(task_finished[0]["success"])
        self.assertEqual(task_finished[0]["completed"], 0)
        self.assertEqual(task_finished[0]["failed_attempts"], 1)
        self.assertTrue(task_finished[1]["success"])
        self.assertEqual(task_finished[1]["completed"], 1)
        self.assertEqual(task_finished[1]["failed_attempts"], 1)
        self.assertEqual(report["completed"], 1)
        self.assertEqual(report["failed"], 1)
        self.assertFalse(events[-1]["success"])
        event_stream = stderr.getvalue()
        self.assertNotIn("SECRET", event_stream)
        self.assertNotIn("/private/", event_stream)
        self.assertNotIn("SECOND PRIVATE LYRICS", event_stream)

    def test_main_stdout_remains_a_single_json_report(self):
        fake_mlx = SimpleNamespace(
            transcribe=mock.Mock(side_effect=[_transcription("ONE"), _transcription("TWO")])
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = _write_manifest(root, job_id="")
            stdout = io.StringIO()
            stderr = _RecordingStderr()
            argv = [
                "remote_mlx_whisper_worker.py",
                "--manifest",
                str(manifest_path),
                "--output-dir",
                str(root / "output"),
            ]
            with mock.patch.dict(sys.modules, {"mlx_whisper": fake_mlx}), mock.patch.object(
                worker, "_load_pcm_wav", return_value=object()
            ), mock.patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = worker.main()

        stdout_lines = stdout.getvalue().splitlines()
        self.assertEqual(exit_code, 0)
        self.assertEqual(len(stdout_lines), 1)
        report = json.loads(stdout_lines[0])
        self.assertEqual(report["completed"], 2)
        self.assertNotIn(worker.EVENT_PREFIX, stdout.getvalue())
        self.assertEqual(_parse_events(stderr.getvalue())[0]["job_id"], "")


if __name__ == "__main__":
    unittest.main()
