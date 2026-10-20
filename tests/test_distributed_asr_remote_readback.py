from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.transcribe import distributed


class RemoteResultReadbackTests(unittest.TestCase):
    def test_preserve_output_mode_leaves_completed_remote_results_for_readback(self) -> None:
        for runtime_kind in ("mlx_whisper", "moss_capi"):
            with self.subTest(runtime_kind=runtime_kind):
                command = distributed._remote_ephemeral_run_command(
                    "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-job/batch-0001",
                    runtime_kind=runtime_kind,
                    preserve_output=True,
                )
                self.assertNotIn("trap cleanup EXIT", command)
                self.assertNotIn("tar -cf - output", command)
                self.assertIn("exit $code", command)

    def test_terminal_mac_result_retries_only_archive_readback_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            result_tar = Path(temp_dir) / "result.tar"
            calls: list[dict[str, object]] = []
            progress: list[dict[str, object]] = []

            def fetch(_host, _command, **kwargs):
                calls.append(kwargs)
                if len(calls) < 3:
                    raise subprocess.TimeoutExpired(["ssh"], kwargs["timeout_seconds"])
                kwargs["stdout"].write(b"verified remote result archive")
                return subprocess.CompletedProcess(["ssh"], 0, stdout=None, stderr=b"")

            with mock.patch.object(distributed, "_run_ssh", side_effect=fetch):
                completed, attempts = distributed._fetch_remote_session_result_archive(
                    "mac",
                    "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-job/batch-0001",
                    result_tar,
                    connect_timeout_seconds=8,
                    job_id="0123456789abcdef",
                    batch_number=1,
                    progress_callback=progress.append,
                )

            self.assertEqual(completed.returncode, 0)
            self.assertEqual(attempts, 3)
            self.assertEqual(result_tar.read_bytes(), b"verified remote result archive")
            self.assertEqual(
                [call["timeout_seconds"] for call in calls],
                [distributed.REMOTE_RESULT_FETCH_TIMEOUT_SECONDS] * 3,
            )
            retries = [event for event in progress if event["event"] == "remote_result_readback_retry"]
            self.assertEqual(len(retries), 2)
            self.assertTrue(all(event["retry_after_seconds"] == 0 for event in retries))
            self.assertTrue(all(event["remote_task_preserved"] for event in retries))
            finished = next(event for event in progress if event["event"] == "remote_result_readback_complete")
            self.assertEqual(finished["readback_attempts"], 3)


if __name__ == "__main__":
    unittest.main()
