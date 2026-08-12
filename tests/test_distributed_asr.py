import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.transcribe import distributed


def _write_wav(path: Path, seconds: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16000)
        target.writeframes(b"\0\0" * 16000 * seconds)


def _write_usable_srt(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\n"
        "これは正常な日本語の歌詞として続いている文章です。\n",
        encoding="utf-8",
    )


class DistributedAsrTests(unittest.TestCase):
    def test_windows_ssh_transport_uses_wsl_authoritative_config(self):
        with mock.patch.object(distributed.os, "name", "nt"):
            command = distributed._ssh_base("vps-wdc", 8)

        self.assertEqual(command[:3], ["wsl.exe", "--exec", "ssh"])
        self.assertEqual(command[-1], "vps-wdc")

    def test_non_windows_ssh_transport_uses_native_ssh(self):
        with mock.patch.object(distributed.os, "name", "posix"):
            command = distributed._ssh_base("vps-wdc", 8)

        self.assertEqual(command[0], "ssh")
        self.assertNotIn("wsl.exe", command)

    def test_remote_runtime_and_all_caches_are_inside_single_task_directory(self):
        command = distributed._remote_ephemeral_run_command(
            "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-0123456789abcdef"
        )

        self.assertIn('python3 -m venv "$task/venv"', command)
        self.assertIn("--no-cache-dir", command)
        self.assertIn('HOME="$task/home"', command)
        self.assertIn('HF_HOME="$task/hf"', command)
        self.assertIn('XDG_CACHE_HOME="$task/cache"', command)
        self.assertIn('MLX_METAL_CACHE_DIR="$task/mlx-cache"', command)
        self.assertIn('rm -rf -- "$task"', command)
        self.assertIn('rmdir "$root"', command)
        self.assertNotIn("song-serch-lyrics-runtime", command)

    def test_short_batch_stays_on_windows_when_mac_cold_start_would_lose(self):
        tasks = [
            {"task_id": f"{index:016x}", "video_id": "aaa11111111", "order": index, "duration_seconds": duration}
            for index, duration in enumerate([300, 250, 180, 120, 60], 1)
        ]

        result = distributed.partition_tasks_by_duration(tasks, distributed.DEFAULT_REMOTE_SHARE)

        windows = {item["task_id"] for item in result["windows"]}
        mac = {item["task_id"] for item in result["mac"]}
        self.assertFalse(windows & mac)
        self.assertEqual(windows | mac, {item["task_id"] for item in tasks})
        self.assertEqual(mac, set())

    def test_long_batch_uses_both_hosts_and_balances_predicted_finish(self):
        tasks = [
            {
                "task_id": f"{index:016x}",
                "video_id": "aaa11111111",
                "order": index,
                "duration_seconds": 300 + index,
            }
            for index in range(1, 81)
        ]

        result = distributed.partition_tasks_by_duration(tasks, distributed.DEFAULT_REMOTE_SHARE)

        self.assertTrue(result["windows"])
        self.assertTrue(result["mac"])
        self.assertEqual(
            {item["task_id"] for item in result["windows"]}
            | {item["task_id"] for item in result["mac"]},
            {item["task_id"] for item in tasks},
        )
        windows_seconds = sum(item["duration_seconds"] for item in result["windows"])
        mac_seconds = sum(item["duration_seconds"] for item in result["mac"])
        windows_finish = (
            distributed.WINDOWS_FIXED_STARTUP_SECONDS
            + windows_seconds / distributed.WINDOWS_AUDIO_PER_WALL_SECOND
        )
        mac_finish = (
            distributed.MAC_FIXED_STARTUP_SECONDS
            + mac_seconds / distributed.MAC_AUDIO_PER_WALL_SECOND
        )
        self.assertLess(abs(windows_finish - mac_finish), 8.0)

    def test_remote_wrapper_removes_windows_transfer_staging_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "work"
            job_id = "0123456789abcdef"
            staging = work_root / distributed.TRANSFER_ROOT_NAME / job_id / "mac"
            staging.mkdir(parents=True)
            (staging / "partial.tar").write_bytes(b"partial")

            with mock.patch.object(
                distributed,
                "_run_remote_mac_tasks_impl",
                side_effect=distributed.DistributedAsrError("simulated failure"),
            ):
                with self.assertRaisesRegex(distributed.DistributedAsrError, "simulated"):
                    distributed.run_remote_mac_tasks(
                        [],
                        host="mac",
                        work_root=work_root,
                        repo_root=Path(tmp),
                        job_id=job_id,
                        primary_label="mlx_whisper.tiny",
                    )

            self.assertFalse(staging.exists())
            self.assertFalse(staging.parent.exists())
            self.assertFalse(staging.parent.parent.exists())

    def test_resume_only_assigns_missing_srt_and_keeps_fixed_required_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 3):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))
            required = distributed.build_required_tasks(
                {"aaa11111111": files},
                "faster_whisper.small",
            )
            _write_usable_srt(Path(required[0]["srt_path"]))
            seen = []

            def fake_windows(tasks, **_kwargs):
                seen.extend(task["task_id"] for task in tasks)
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": [task["task_id"] for task in tasks],
                    "failures": [],
                }

            with mock.patch.object(
                distributed,
                "probe_remote_mac",
                return_value={"host": "mac", "available": False, "error": "offline"},
            ), mock.patch.object(distributed, "run_windows_tasks", side_effect=fake_windows):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cpu",
                    config_path=None,
                    config_overrides=None,
                    primary_label="faster_whisper.small",
                    windows_workers=1,
                    remote_mode="auto",
                )

            self.assertEqual(result["required"], 2)
            self.assertEqual(result["resumed"], 1)
            self.assertEqual(seen, [required[1]["task_id"]])
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["required_count"], 2)
            self.assertEqual(manifest["status"], "complete")

    def test_mac_and_windows_results_are_disjoint_and_remote_cleanup_is_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 5):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))
            seen = {"windows": set(), "mac": set()}

            def complete(host, tasks):
                seen[host].update(task["task_id"] for task in tasks)
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "cleanup_verified": True,
                }

            with mock.patch.object(
                distributed,
                "probe_remote_mac",
                return_value={"host": "mac", "available": True, "os": "Darwin", "arch": "arm64"},
            ), mock.patch.object(
                distributed,
                "run_windows_tasks",
                side_effect=lambda tasks, **kwargs: complete("windows", tasks),
            ), mock.patch.object(
                distributed,
                "run_remote_mac_tasks",
                side_effect=lambda tasks, **kwargs: complete("mac", tasks),
            ):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cpu",
                    config_path=None,
                    config_overrides=None,
                    primary_label="faster_whisper.small",
                    windows_workers=1,
                    remote_mode="auto",
                    remote_host="mac",
                    remote_share=0.5,
                )

            self.assertFalse(seen["windows"] & seen["mac"])
            self.assertEqual(len(seen["windows"] | seen["mac"]), 4)
            self.assertTrue(result["remote_cleanup_verified"])


if __name__ == "__main__":
    unittest.main()
