import io
import json
import sys
import tempfile
import time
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


def _write_low_quality_srt(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\n" + ("あ" * 48) + "\n",
        encoding="utf-8",
    )


class DistributedAsrTests(unittest.TestCase):
    def test_default_remote_model_is_same_moss_weight(self):
        self.assertEqual(distributed.DEFAULT_REMOTE_MODEL, "moss:q4mix-v2")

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

    def test_streaming_ssh_forwards_structured_mac_event_without_polluting_tar_stdout(self):
        event = {
            "schema_version": 1,
            "job_id": "0123456789abcdef",
            "event": "task_started",
            "host": "mac",
            "phase": "asr",
            "planned": 1,
            "completed": 0,
            "failed_attempts": 0,
            "task_id": "1111111111111111",
            "source_name": "sample.wav",
            "current_task_ids": ["1111111111111111"],
        }

        class FakeProcess:
            def __init__(self):
                self.stderr = io.BytesIO(
                    (distributed.REMOTE_EVENT_PREFIX + json.dumps(event) + "\nremote diagnostic\n").encode("utf-8")
                )
                self.returncode = 0

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        seen = []
        tar_target = io.BytesIO()
        with mock.patch.object(distributed.subprocess, "Popen", return_value=FakeProcess()):
            completed = distributed._run_ssh_streaming(
                "mac",
                "remote command",
                connect_timeout_seconds=8,
                timeout_seconds=30,
                stdout=tar_target,
                job_id="0123456789abcdef",
                planned=1,
                progress_callback=seen.append,
            )

        self.assertEqual(completed.returncode, 0)
        self.assertEqual(tar_target.getvalue(), b"")
        self.assertEqual([item["event"] for item in seen], ["task_started"])
        self.assertEqual(seen[0]["source_name"], "sample.wav")
        self.assertIn(b"remote diagnostic", completed.stderr)

    def test_streaming_ssh_emits_bounded_heartbeat_before_remote_batch_returns(self):
        class SlowStderr:
            def __init__(self):
                self.closed = False

            def readline(self):
                time.sleep(0.15)
                self.closed = True
                return b""

        class SlowProcess:
            def __init__(self):
                self.stderr = SlowStderr()
                self.returncode = None

            def poll(self):
                if self.stderr.closed:
                    self.returncode = 0
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = 0
                return self.returncode

            def kill(self):
                self.returncode = -9

        seen = []
        with mock.patch.object(distributed.subprocess, "Popen", return_value=SlowProcess()):
            completed = distributed._run_ssh_streaming(
                "mac",
                "remote command",
                connect_timeout_seconds=8,
                timeout_seconds=30,
                stdout=io.BytesIO(),
                job_id="0123456789abcdef",
                planned=2,
                progress_callback=seen.append,
                heartbeat_seconds=0.1,
            )

        self.assertEqual(completed.returncode, 0)
        self.assertEqual([event["event"] for event in seen], ["heartbeat"])
        self.assertEqual(seen[0]["phase"], "runtime_setup")
        self.assertEqual(seen[0]["planned"], 2)

    def test_remote_runtime_and_all_caches_are_inside_single_task_directory(self):
        command = distributed._remote_ephemeral_run_command(
            "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-0123456789abcdef"
        )

        self.assertIn('python3 -m venv "$task/venv"', command)
        self.assertIn("--no-cache-dir", command)
        # 默认源装包失败后必须回退国内镜像重试（pypi.org 直连会被 SSL 重置）。
        self.assertIn(" || ", command)
        self.assertIn("pypi.tuna.tsinghua.edu.cn", command)
        # Mac 访问 huggingface.co 被重置：持久模型缓存存在时必须离线加载。
        self.assertIn('if [ -d "$model_cache/hub" ]; then', command)
        self.assertIn("HF_HUB_OFFLINE=1", command)
        self.assertIn("song-serch-lyrics-models/hf-hub", command)
        self.assertIn('HOME="$task/home"', command)
        self.assertIn('HF_HOME="$task/hf"', command)
        self.assertIn('XDG_CACHE_HOME="$task/cache"', command)
        self.assertIn('MLX_METAL_CACHE_DIR="$task/mlx-cache"', command)
        self.assertIn('mkfifo "$task/worker.stderr.pipe"', command)
        self.assertIn('tee output/worker.stderr.log', command)
        self.assertIn("tar -cf - output", command)
        self.assertIn('rm -rf -- "$task"', command)
        self.assertIn('rmdir "$root"', command)
        self.assertIn("trap cleanup EXIT;", command)
        self.assertIn("trap 'exit 129' HUP;", command)
        self.assertIn("trap 'exit 130' INT;", command)
        self.assertIn("trap 'exit 143' TERM;", command)
        self.assertNotIn("trap cleanup EXIT HUP INT TERM", command)
        self.assertNotIn("song-serch-lyrics-runtime", command)

    def test_moss_remote_runtime_uses_persistent_identical_model_without_pip(self):
        command = distributed._remote_ephemeral_run_command(
            "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-0123456789abcdef",
            runtime_kind="moss_capi",
        )

        self.assertIn("python3 remote_worker.py", command)
        self.assertIn(distributed.REMOTE_MOSS_LIBRARY, command)
        self.assertIn(distributed.REMOTE_MOSS_MODEL, command)
        self.assertIn("--threads 8", command)
        self.assertIn("tar -cf - output", command)
        self.assertIn('DYLD_LIBRARY_PATH=', command)
        self.assertNotIn("pip install", command)

    def test_legacy_exhausted_fallback_is_resumed_as_terminal_low_quality_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            audio = work_root / "video" / "V1-0001_aaa11111111.wav"
            _write_wav(audio, 1)
            required = distributed.build_required_tasks(
                {"aaa11111111": [str(audio)]},
                "faster_whisper.small",
            )
            fingerprint = distributed.required_task_fingerprint(required, "faster_whisper.small")
            task = required[0]
            _write_low_quality_srt(Path(task["srt_path"]))
            previous = {
                "task_fingerprint": fingerprint,
                "status": "incomplete",
                "finished_at": 1.0,
                "remaining_task_ids": [task["task_id"]],
                "hosts": {"windows_fallback": {"planned": 1, "failed": 1}},
            }
            (work_root / distributed.RUN_MANIFEST_NAME).write_text(
                json.dumps(previous),
                encoding="utf-8",
            )

            with mock.patch.object(distributed, "run_windows_tasks") as windows, mock.patch.object(
                distributed,
                "run_remote_mac_tasks",
            ) as mac:
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": [str(audio)]},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cpu",
                    config_path=None,
                    config_overrides=None,
                    primary_label="faster_whisper.small",
                    windows_workers=1,
                    remote_mode="off",
                )

            windows.assert_not_called()
            mac.assert_not_called()
            self.assertEqual(result["resumed"], 1)
            self.assertEqual(result["quality_passed"], 0)
            self.assertEqual(result["low_quality_evidence"], 1)
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "complete_with_low_quality")
            self.assertEqual(manifest["remaining_task_ids"], [])
            self.assertEqual(manifest["low_quality_evidence_task_ids"], [task["task_id"]])

    def test_incomplete_run_reuses_low_quality_evidence_and_only_retries_missing_srt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            audio_paths = [
                work_root / "video" / "V1-0001_aaa11111111.wav",
                work_root / "video" / "V1-0002_aaa11111111.wav",
            ]
            for audio in audio_paths:
                _write_wav(audio, 1)
            required = distributed.build_required_tasks(
                {"aaa11111111": [str(audio) for audio in audio_paths]},
                "moss.q4mix-v2",
            )
            weak_task, missing_task = required
            _write_low_quality_srt(Path(weak_task["srt_path"]))
            fingerprint = distributed.required_task_fingerprint(required, "moss.q4mix-v2")
            previous = {
                "task_fingerprint": fingerprint,
                "status": "incomplete",
                "finished_at": 1.0,
                "low_quality_evidence_task_ids": [weak_task["task_id"]],
                "remaining_task_ids": [missing_task["task_id"]],
                "hosts": {"windows_fallback": {"planned": 1, "failed": 1}},
            }

            carried = distributed._previous_terminal_low_quality_task_ids(previous, fingerprint, required)
            pending = [
                task
                for task in distributed.pending_tasks(required)
                if task["task_id"] not in carried
            ]

            self.assertEqual(carried, {weak_task["task_id"]})
            self.assertEqual([task["task_id"] for task in pending], [missing_task["task_id"]])

    def test_auto_review_no_transcript_failure_is_not_sent_to_same_model_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            audio_paths = [
                work_root / "video" / "V1-0001_aaa11111111.wav",
                work_root / "video" / "V1-0002_aaa11111111.wav",
            ]
            for audio in audio_paths:
                _write_wav(audio, 1)
            required = distributed.build_required_tasks(
                {"aaa11111111": [str(audio) for audio in audio_paths]},
                "moss.q4mix-v2",
            )
            terminal_task, retryable_task = required
            host_results = {
                "windows": {
                    "failures": [
                        {
                            "task_id": terminal_task["task_id"],
                            "error": (
                                "RuntimeError: MOSS returned no timestamped transcription segments "
                                "after one language=auto review"
                            ),
                        }
                    ]
                }
            }

            self.assertEqual(
                distributed._terminal_no_transcript_task_ids(host_results),
                {terminal_task["task_id"]},
            )
            self.assertEqual(
                [task["task_id"] for task in distributed._windows_fallback_tasks(required, set(), host_results)],
                [retryable_task["task_id"]],
            )

    def test_windows_progress_reports_active_task_and_terminal_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "V1-0001_aaa11111111.wav"
            _write_wav(audio, 1)
            task = distributed.build_required_tasks(
                {"aaa11111111": [str(audio)]},
                "faster_whisper.small",
            )[0]
            events = []

            def fake_process(*_args, **_kwargs):
                _write_usable_srt(Path(task["srt_path"]))
                return {}

            config = {"paths": {"output_root": str(root)}}
            with mock.patch.object(distributed, "load_config", return_value=config), mock.patch.object(
                distributed,
                "setup_logger",
                return_value=mock.Mock(),
            ), mock.patch.object(
                distributed,
                "_process_video_for_compare",
                side_effect=fake_process,
            ):
                result = distributed.run_windows_tasks(
                    [task],
                    model_specs=[],
                    device="cpu",
                    config_path=None,
                    config_overrides=None,
                    primary_label="faster_whisper.small",
                    num_workers=1,
                    progress_callback=events.append,
                    phase="fallback",
                )

            self.assertEqual(result["completed"], 1)
            self.assertEqual([event["event"] for event in events], [
                "host_started",
                "task_started",
                "task_finished",
                "host_finished",
            ])
            self.assertEqual(events[1]["current_task_ids"], [task["task_id"]])
            self.assertEqual(events[2]["current_task_ids"], [])
            self.assertTrue(events[2]["success"])
            self.assertEqual(events[-1]["completed"], 1)
            self.assertEqual(events[-1]["phase"], "fallback")

    def test_allocation_event_is_visible_before_first_host_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            audio = work_root / "video" / "V1-0001_aaa11111111.wav"
            _write_wav(audio, 1)
            events = []

            def fake_windows(tasks, **kwargs):
                callback = kwargs["progress_callback"]
                callback({"event": "host_started", "host": "windows", "phase": "primary", "planned": 1})
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                return {"planned": 1, "completed": 1, "failed": 0}

            with mock.patch.object(distributed, "run_windows_tasks", side_effect=fake_windows):
                distributed.run_distributed_audio_asr(
                    {"aaa11111111": [str(audio)]},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cpu",
                    config_path=None,
                    config_overrides=None,
                    primary_label="faster_whisper.small",
                    windows_workers=1,
                    remote_mode="off",
                    progress_callback=events.append,
                )

            self.assertEqual(events[0]["event"], "allocation")
            self.assertEqual(events[0]["assignments"], {"windows": 1, "mac": 0})
            self.assertEqual(events[1]["event"], "host_started")
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "complete")

    def test_short_batch_uses_faster_mac_for_q4mix(self):
        tasks = [
            {"task_id": f"{index:016x}", "video_id": "aaa11111111", "order": index, "duration_seconds": duration}
            for index, duration in enumerate([300, 250, 180, 120, 60], 1)
        ]

        result = distributed.partition_tasks_by_duration(tasks, distributed.DEFAULT_REMOTE_SHARE)

        windows = {item["task_id"] for item in result["windows"]}
        mac = {item["task_id"] for item in result["mac"]}
        self.assertFalse(windows & mac)
        self.assertEqual(windows | mac, {item["task_id"] for item in tasks})
        self.assertTrue(mac)
        self.assertTrue(windows)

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
        self.assertLess(abs(windows_finish - mac_finish), 40.0)

    def test_throughput_history_is_ignored_when_it_belongs_to_another_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            distributed._record_host_throughput(root, "windows", 10, 100, model="faster_whisper.small")
            distributed._record_host_throughput(root, "mac", 20, 100, model="faster_whisper.small")
            self.assertIsNone(distributed._measured_remote_share(root, model="moss.q4mix-v2"))

            distributed._record_host_throughput(root, "windows", 10, 100, model="moss.q4mix-v2")
            distributed._record_host_throughput(root, "mac", 20, 100, model="moss.q4mix-v2")
            self.assertAlmostEqual(distributed._measured_remote_share(root, model="moss.q4mix-v2"), 1 / 3)

    def test_q4mix_cuda_profile_does_not_reuse_old_cpu_calibration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            distributed._record_host_throughput(root, "windows", 10, 100, model="moss.q4mix-v2")
            distributed._record_host_throughput(root, "mac", 20, 100, model="moss.q4mix-v2")
            profile = distributed._throughput_model_key("moss.q4mix-v2", "moss:q4mix-v2")

            self.assertNotEqual(profile, "moss.q4mix-v2")
            self.assertIsNone(distributed._measured_remote_share(root, model=profile))
            self.assertAlmostEqual(distributed.DEFAULT_REMOTE_SHARE, 0.2276, places=3)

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

    def test_shared_pool_lets_first_finisher_claim_remaining_work(self):
        tasks = [
            {"task_id": f"{index:016x}", "video_id": "aaa11111111", "order": index, "duration_seconds": 100.0}
            for index in range(1, 13)
        ]
        pool: list[dict] = []
        mac_first = distributed._split_pool_batch(tasks, pool, distributed.POOL_RESERVE_FRACTION)
        win_first = distributed._split_pool_batch([], pool, distributed.POOL_RESERVE_FRACTION)
        # 初始两批不相交，未分配的任务进入共享池。
        mac_ids = {item["task_id"] for item in mac_first}
        win_ids = {item["task_id"] for item in win_first}
        self.assertFalse(mac_ids & win_ids)
        self.assertEqual(len(mac_first) + len(pool), len(tasks))
        self.assertTrue(pool)

        # 先完成的一方从池中领取一批（过半或全取），直到池空。
        taken: list[dict] = []
        while pool:
            batch = distributed._take_pool_batch(pool)
            self.assertTrue(batch)
            taken.extend(batch)
        self.assertFalse(pool)
        self.assertEqual(
            len(taken) + len(mac_first) + len(win_first),
            len(tasks),
        )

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
            ), mock.patch.object(
                distributed,
                "partition_tasks_by_duration",
                side_effect=lambda tasks, _share: {
                    "windows": list(tasks[:2]),
                    "mac": list(tasks[2:]),
                },
            ):
                progress_events = []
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
                    progress_callback=progress_events.append,
                )

            self.assertFalse(seen["windows"] & seen["mac"])
            self.assertEqual(len(seen["windows"] | seen["mac"]), 4)
            self.assertTrue(result["remote_cleanup_verified"])
            host_metrics = json.loads(
                (work_root / distributed.THROUGHPUT_METRICS_NAME).read_text(encoding="utf-8")
            )
            self.assertEqual(set(host_metrics), {"windows", "mac"})
            final_cleanup_events = [
                event for event in progress_events if event.get("event") == "final_cleanup_result"
            ]
            self.assertEqual(len(final_cleanup_events), 1)
            self.assertTrue(final_cleanup_events[0]["cleanup_verified"])


if __name__ == "__main__":
    unittest.main()
