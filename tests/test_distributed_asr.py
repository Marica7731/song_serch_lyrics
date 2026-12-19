import io
import json
import subprocess
import sys
import tempfile
import threading
import tarfile
import time
import unittest
import wave
from pathlib import Path
from typing import Any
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
    def test_mac_input_prepare_retries_dns_failure_after_successful_readonly_probe(self):
        dns_error = subprocess.CompletedProcess([], 255, b"", b"ssh: Could not resolve hostname mac.local: no address")
        success = subprocess.CompletedProcess([], 0, b"", b"")
        probe_result = {"available": True, "ssh_transport": "windows_openssh"}
        observe = mock.Mock()
        with mock.patch.object(distributed, "_run_ssh", side_effect=[dns_error, success]) as ssh, mock.patch.object(
            distributed, "probe_remote_mac", side_effect=[{"available": False}, probe_result]
        ) as probe, mock.patch.object(
            distributed.time, "sleep"
        ) as sleep:
            result = distributed._prepare_remote_session_input(
                "mac-alias", "/Users/be/test/batch", connect_timeout_seconds=5, on_reprobe=observe
            )
        self.assertIs(result, success)
        self.assertEqual(ssh.call_count, 2)
        self.assertEqual(ssh.call_args_list[1], ssh.call_args_list[0])
        self.assertEqual(probe.call_args_list, [mock.call("mac-alias", 5)] * 2)
        self.assertEqual(observe.call_args_list, [mock.call({"available": False}), mock.call(probe_result)])
        sleep.assert_called_once_with(distributed.MAC_PREFLIGHT_RETRY_INTERVAL_SECONDS)

    def test_mac_input_prepare_does_not_replay_unknown_or_unreachable_ssh_failure(self):
        for stderr, should_probe in (
            (b"ssh: Could not resolve hostname mac.local: no address", True),
            (b"Connection to mac.local closed by remote host", False),
        ):
            with self.subTest(stderr=stderr):
                failure = subprocess.CompletedProcess([], 255, b"", stderr)
                with mock.patch.object(distributed, "_run_ssh", return_value=failure) as ssh, mock.patch.object(
                    distributed, "probe_remote_mac", return_value={"available": False}
                ) as probe, mock.patch.object(distributed.time, "sleep"):
                    result = distributed._prepare_remote_session_input(
                        "mac-alias", "/Users/be/test/batch", connect_timeout_seconds=5, on_reprobe=mock.Mock()
                    )
                self.assertIs(result, failure)
                ssh.assert_called_once()
                self.assertEqual(probe.call_count, 3 if should_probe else 0)

    def test_atomic_json_write_retries_a_transient_windows_replace_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "manifest.json"
            original_replace = distributed.os.replace
            attempts = 0

            def replace_with_short_lock(source, destination):
                nonlocal attempts
                attempts += 1
                if attempts < 4:
                    raise PermissionError("simulated transient file lock")
                return original_replace(source, destination)

            with mock.patch.object(
                distributed.os, "replace", side_effect=replace_with_short_lock
            ), mock.patch.object(distributed.time, "sleep"):
                distributed._atomic_write_json(target, {"ok": True})

            self.assertEqual(attempts, 4)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})

    def setUp(self):
        profile_temp = tempfile.TemporaryDirectory()
        profile_patch = mock.patch.object(
            distributed,
            "PROJECT_THROUGHPUT_PROFILE_PATH",
            Path(profile_temp.name) / "profiles.json",
        )
        profile_patch.start()
        self.addCleanup(profile_patch.stop)
        self.addCleanup(profile_temp.cleanup)

    def test_atomic_json_writes_use_distinct_temporary_files_concurrently(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "distributed_asr_run.json"
            original_replace = distributed.os.replace
            replaced_sources = []
            replaced_lock = threading.Lock()

            def record_replace(source, destination):
                with replaced_lock:
                    replaced_sources.append(Path(source))
                return original_replace(source, destination)

            with mock.patch.object(distributed.os, "replace", side_effect=record_replace):
                with distributed.ThreadPoolExecutor(max_workers=8) as pool:
                    futures = [
                        pool.submit(distributed._atomic_write_json, target, {"index": index})
                        for index in range(32)
                    ]
                    for future in futures:
                        future.result()

            self.assertEqual(len(replaced_sources), 32)
            self.assertEqual(len(set(replaced_sources)), 32)
            self.assertIn(json.loads(target.read_text(encoding="utf-8"))["index"], range(32))
            self.assertEqual(list(Path(temp_dir).glob(".distributed_asr_run.json.*.tmp")), [])

    def test_atomic_json_write_retries_transient_permission_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "distributed_asr_run.json"
            original_replace = distributed.os.replace
            attempts = 0

            def flaky_replace(source, destination):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise PermissionError("transient Windows sharing violation")
                return original_replace(source, destination)

            with mock.patch.object(distributed.os, "replace", side_effect=flaky_replace):
                distributed._atomic_write_json(target, {"status": "running"})

            self.assertEqual(attempts, 2)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"status": "running"})
            self.assertEqual(list(Path(temp_dir).glob(".distributed_asr_run.json.*.tmp")), [])

    def test_default_remote_model_is_same_whisper_ja_760m_weight(self):
        self.assertEqual(distributed.DEFAULT_REMOTE_MODEL, "whisper_transformers:ja_760m")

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

    def test_whisper_ja_760m_remote_runtime_reuses_pinned_mps_environment_and_weights(self):
        command = distributed._remote_ephemeral_run_command(
            "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-0123456789abcdef",
            runtime_kind="whisper_transformers",
        )

        self.assertIn(distributed.WHISPER_JA_760M_REMOTE_PYTHON, command)
        self.assertIn(distributed.WHISPER_JA_760M_REMOTE_MODEL, command)
        self.assertIn("--device mps", command)
        self.assertIn("HF_HUB_OFFLINE=1", command)
        self.assertIn("TRANSFORMERS_OFFLINE=1", command)
        self.assertIn("tar -cf - output", command)
        self.assertNotIn("pip install", command)
        self.assertNotIn("mlx-whisper", command)

    def test_cohere_remote_runtime_reuses_pinned_mps_environment_and_weights(self):
        command = distributed._remote_ephemeral_run_command(
            "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-0123456789abcdef",
            runtime_kind="cohere_asr",
        )

        self.assertIn(distributed.COHERE_ASR_JA_REMOTE_PYTHON, command)
        self.assertIn(distributed.COHERE_ASR_JA_REMOTE_MODEL, command)
        self.assertIn(distributed.COHERE_ASR_JA_REMOTE_PROCESSOR, command)
        self.assertIn("--device mps", command)
        self.assertIn("HF_HUB_OFFLINE=1", command)
        self.assertIn("TRANSFORMERS_OFFLINE=1", command)
        self.assertIn('trap cleanup EXIT;', command)
        self.assertIn('rm -rf -- "$task"', command)
        self.assertNotIn("python3 -m venv", command)
        self.assertNotIn("pip install", command)

    def test_remote_wrapper_cleans_transfer_staging_but_preserves_source_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            job_id = "0123456789abcdef"
            source_wav = work_root / "video" / "V1-0001_aaa11111111.wav"
            source_wav.parent.mkdir(parents=True)
            source_wav.write_bytes(b"source wav remains")
            staging = work_root / distributed.TRANSFER_ROOT_NAME / job_id / "mac"
            staging.mkdir(parents=True)
            (staging / "input.tar").write_bytes(b"temporary upload")
            payload = {
                "planned": 1,
                "completed": 1,
                "failed": 0,
                "remote_batch_timing": {"input_archive_bytes": 16, "input_upload_seconds": 0.1},
            }

            with mock.patch.object(distributed, "_run_remote_mac_tasks_impl", return_value=payload):
                result = distributed.run_remote_mac_tasks(
                    [{"task_id": "0000000000000001", "audio_path": str(source_wav)}],
                    host="mac",
                    work_root=work_root,
                    repo_root=root,
                    job_id=job_id,
                    primary_label="cohere_asr.ja",
                )

            self.assertTrue(source_wav.is_file())
            self.assertEqual(source_wav.read_bytes(), b"source wav remains")
            self.assertFalse(staging.exists())
            self.assertIn("local_staging_cleanup_seconds", result["remote_batch_timing"])
            self.assertIn("total_mac_batch_seconds", result["remote_batch_timing"])

    def test_remote_mac_prefetch_bundles_and_uploads_without_worker_script_or_wav_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            wav = work_root / "video" / "V1-0001_aaa11111111.wav"
            _write_wav(wav, 1)

            class FakeSession:
                task_root = "/Users/be/codex-temp/song-serch-lyrics-tasks"
                remote_root = task_root + "/song-asr-0123456789abcdef"

                def __init__(self):
                    self.started = 0

                def start(self, _worker_script):
                    self.started += 1

            session = FakeSession()
            uploads = []

            def fake_ssh(_host, command, **kwargs):
                uploads.append((command, kwargs["stdin"].read()))
                return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=b"", stderr=b"")

            with mock.patch.object(distributed, "_run_ssh", side_effect=fake_ssh):
                prepared = distributed._prepare_remote_mac_whisper_batch(
                    [
                        {
                            "task_id": "0000000000000001",
                            "video_id": "aaa11111111",
                            "source_name": wav.name,
                            "file_path": str(wav),
                        }
                    ],
                    host="mac",
                    work_root=work_root,
                    repo_root=Path(__file__).resolve().parents[1],
                    job_id="0123456789abcdef",
                    primary_label="whisper_transformers.ja_760m",
                    language="ja",
                    task_root=session.task_root,
                    connect_timeout_seconds=8,
                    batch_number=2,
                    session=session,
                )

            self.assertEqual(session.started, 1)
            self.assertEqual(len(uploads), 1)
            self.assertIn("batch-0002/input.tar", uploads[0][0])
            with tarfile.open(prepared["archive"], "r") as archive:
                names = set(archive.getnames())
                manifest = json.load(archive.extractfile("job.json"))
            self.assertEqual(names, {"job.json", "audio/0000000000000001.wav"})
            self.assertEqual(manifest["language"], "ja")
            self.assertEqual(prepared["task_ids"], ["0000000000000001"])
            self.assertTrue(wav.is_file())
            self.assertEqual(len(uploads[0][1]), prepared["input_archive_bytes"])

    def test_prepared_mac_batch_cleanup_does_not_remove_concurrent_batch_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            batch_dir = work_root / distributed.TRANSFER_ROOT_NAME / "0123456789abcdef" / "mac" / "batch-0002"
            other_batch_dir = batch_dir.parent / "batch-0003"
            batch_dir.mkdir(parents=True)
            other_batch_dir.mkdir(parents=True)
            (batch_dir / "input.tar").write_bytes(b"batch two")
            (other_batch_dir / "input.tar").write_bytes(b"batch three")
            payload = {"planned": 1, "completed": 1, "failed": 0, "remote_batch_timing": {}}
            prepared = {"staging": str(batch_dir), "batch_number": 2, "task_ids": ["0000000000000001"]}

            with mock.patch.object(distributed, "_run_remote_mac_tasks_impl", return_value=payload):
                result = distributed.run_remote_mac_tasks(
                    [{"task_id": "0000000000000001", "audio_path": "unused.wav"}],
                    host="mac",
                    work_root=work_root,
                    repo_root=root,
                    job_id="0123456789abcdef",
                    primary_label="whisper_transformers.ja_760m",
                    batch_number=2,
                    session=object(),
                    prepared_batch=prepared,
                )

            self.assertFalse(batch_dir.exists())
            self.assertTrue((other_batch_dir / "input.tar").is_file())
            self.assertIn("local_staging_cleanup_seconds", result["remote_batch_timing"])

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
            self.assertEqual(manifest["pending_count"], 0)
            self.assertEqual(manifest["pending_count_at_start"], 0)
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
            pending = distributed.pending_tasks(required)

            self.assertEqual(carried, {weak_task["task_id"]})
            self.assertEqual([task["task_id"] for task in pending], [missing_task["task_id"]])

            called_task_ids = []

            def complete_missing(tasks, **_kwargs):
                called_task_ids.extend(task["task_id"] for task in tasks)
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                task_ids = [task["task_id"] for task in tasks]
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": task_ids,
                    "evidence_task_ids": task_ids,
                    "quality_passed": len(tasks),
                    "quality_failed": 0,
                }

            (work_root / distributed.RUN_MANIFEST_NAME).write_text(
                json.dumps(previous), encoding="utf-8"
            )
            with mock.patch.object(distributed, "run_windows_tasks", side_effect=complete_missing), mock.patch.object(
                distributed, "run_remote_mac_tasks"
            ) as mac:
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": [str(audio) for audio in audio_paths]},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="moss.q4mix-v2",
                    windows_workers=1,
                    remote_mode="off",
                )

            self.assertEqual(called_task_ids, [missing_task["task_id"]])
            mac.assert_not_called()
            self.assertEqual(result["resumed"], 1)
            self.assertEqual(result["newly_completed"], 1)
            self.assertEqual(result["quality_passed"], 1)
            self.assertEqual(result["low_quality_evidence"], 1)
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "complete_with_low_quality")
            self.assertEqual(manifest["remaining_task_ids"], [])
            self.assertEqual(manifest["pending_count"], 0)
            self.assertEqual(manifest["pending_count_at_start"], 1)

    def test_pending_tasks_uses_transcript_evidence_not_quality_heuristic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio_paths = [
                root / "V1-0001_aaa11111111.wav",
                root / "V1-0002_aaa11111111.wav",
                root / "V1-0003_aaa11111111.wav",
            ]
            for audio in audio_paths:
                _write_wav(audio, 1)
            required = distributed.build_required_tasks(
                {"aaa11111111": [str(path) for path in audio_paths]}, "moss.q4mix-v2"
            )
            _write_low_quality_srt(Path(required[0]["srt_path"]))
            _write_usable_srt(Path(required[1]["srt_path"]))

            self.assertEqual(distributed.pending_tasks(required), [required[2]])

    def test_terminal_no_transcript_resume_retries_missing_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            audio = work_root / "video" / "V1-0001_aaa11111111.wav"
            _write_wav(audio, 1)
            required = distributed.build_required_tasks({"aaa11111111": [str(audio)]}, "moss.q4mix-v2")
            fingerprint = distributed.required_task_fingerprint(required, "moss.q4mix-v2")
            decoder_fingerprint = distributed._decode_profile_fingerprint(
                primary_label="moss.q4mix-v2",
                model_specs=[],
                device="cuda",
                config_path=None,
                config_overrides=None,
                remote_mode="off",
                remote_model=distributed.DEFAULT_REMOTE_MODEL,
                language="auto",
            )
            task_id = required[0]["task_id"]
            (work_root / distributed.RUN_MANIFEST_NAME).write_text(
                json.dumps(
                    {
                        "task_fingerprint": fingerprint,
                        "decoder_fingerprint": decoder_fingerprint,
                        "terminal_no_transcript_task_ids": [task_id],
                    }
                ),
                encoding="utf-8",
            )

            def retry_with_srt(tasks, **_kwargs):
                self.assertEqual([task["task_id"] for task in tasks], [task_id])
                _write_usable_srt(Path(tasks[0]["srt_path"]))
                return {"planned": 1, "completed": 1, "failed": 0, "failures": []}

            with mock.patch.object(distributed, "run_windows_tasks", side_effect=retry_with_srt) as windows, mock.patch.object(
                distributed, "run_remote_mac_tasks"
            ) as mac:
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": [str(audio)]},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="moss.q4mix-v2",
                    windows_workers=1,
                    remote_mode="off",
                )

            windows.assert_called_once()
            mac.assert_not_called()
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["pending_count_at_start"], 1)
            self.assertEqual(manifest["terminal_no_transcript_task_ids"], [])
            self.assertEqual(manifest["remaining_task_ids"], [])
            self.assertEqual(manifest["status"], "complete")
            self.assertEqual(result["resolved_count"], 1)
            self.assertEqual(result["terminal_missing_count"], 0)
            self.assertEqual(result["status"], "complete")

    def test_zero_throughput_does_not_replace_last_valid_host_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp)
            previous = {"windows": {"model": "moss.q4mix-v2|cuda", "audio_seconds_per_wall_second": 5.0}}
            (work_root / distributed.THROUGHPUT_METRICS_NAME).write_text(json.dumps(previous), encoding="utf-8")

            distributed._record_host_throughput(work_root, "windows", 30, 0, model="moss.q4mix-v2|cuda")

            self.assertEqual(
                json.loads((work_root / distributed.THROUGHPUT_METRICS_NAME).read_text(encoding="utf-8")),
                previous,
            )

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

    def test_no_transcript_from_cuda_fallback_stays_incomplete_for_checkpoint_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            audio = work_root / "video" / "V1-0001_aaa11111111.wav"
            _write_wav(audio, 1)
            required = distributed.build_required_tasks(
                {"aaa11111111": [str(audio)]},
                "moss.q4mix-v2",
            )
            task_id = required[0]["task_id"]

            def mac_no_output(tasks, **_kwargs):
                self.assertEqual([task["task_id"] for task in tasks], [task_id])
                return {
                    "planned": 1,
                    "completed": 0,
                    "failed": 1,
                    "failures": [
                        {
                            "task_id": task_id,
                            "error": (
                                "RuntimeError: MOSS returned no timestamped transcription segments "
                                "after one language=auto review"
                            ),
                        }
                    ],
                    "cleanup_verified": True,
                }

            def cuda_no_output_after_auto_review(tasks, **kwargs):
                self.assertEqual(kwargs.get("phase"), "fallback")
                self.assertEqual([task["task_id"] for task in tasks], [task_id])
                return {
                    "planned": 1,
                    "completed": 0,
                    "failed": 1,
                    "failures": [
                        {
                            "task_id": task_id,
                            "error": (
                                "RuntimeError: MOSS returned no timestamped transcription segments "
                                "after one language=auto review"
                            ),
                        }
                    ],
                }

            with mock.patch.object(
                distributed,
                "probe_remote_mac",
                return_value={"host": "mac", "available": True, "os": "Darwin", "arch": "arm64"},
            ), mock.patch.object(
                distributed,
                "partition_tasks_by_duration",
                return_value={"windows": [], "mac": list(required)},
            ), mock.patch.object(
                distributed,
                "run_remote_mac_tasks",
                side_effect=mac_no_output,
            ) as mac, mock.patch.object(
                distributed,
                "run_windows_tasks",
                side_effect=cuda_no_output_after_auto_review,
            ) as windows:
                with self.assertRaisesRegex(distributed.DistributedAsrError, "没有带时间戳转写证据"):
                    distributed.run_distributed_audio_asr(
                        {"aaa11111111": [str(audio)]},
                        work_root=work_root,
                        repo_root=root,
                        model_specs=[],
                        device="cuda",
                        config_path=None,
                        config_overrides=None,
                        primary_label="moss.q4mix-v2",
                        windows_workers=1,
                        remote_mode="required",
                        remote_host="mac",
                        remote_share=0.5,
                    )

            self.assertEqual(mac.call_count, 1)
            self.assertEqual(windows.call_count, 1)
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "incomplete")
            self.assertEqual(manifest["remaining_task_ids"], [task_id])
            self.assertEqual(manifest["terminal_no_transcript_task_ids"], [task_id])
            self.assertEqual(manifest["terminal_missing_count"], 1)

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
                return {
                    "summary_rows": [
                        {
                            "inference_seconds": 2.5,
                            "attempted_inference_seconds": 2.5,
                            "model_load_seconds": 1.25,
                            "startup_seconds": 1.5,
                        }
                    ]
                }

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
            self.assertEqual(result["attempted_inference_seconds"], 2.5)
            self.assertEqual(result["model_load_seconds"], 1.25)
            self.assertEqual(result["startup_seconds"], 1.5)
            self.assertEqual([event["event"] for event in events], [
                "host_started",
                "task_started",
                "task_finished",
                "host_finished",
            ])
            self.assertEqual(events[1]["current_task_ids"], [task["task_id"]])
            self.assertEqual(events[2]["current_task_ids"], [])
            self.assertTrue(events[2]["success"])
            self.assertEqual(events[2]["attempted_inference_seconds"], 2.5)
            self.assertEqual(events[2]["model_load_seconds"], 1.25)
            self.assertEqual(events[-1]["completed"], 1)
            self.assertEqual(events[-1]["attempted_inference_seconds"], 2.5)
            self.assertEqual(events[-1]["phase"], "fallback")

    def test_windows_counts_low_quality_timestamped_srt_as_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "V1-0001_aaa11111111.wav"
            _write_wav(audio, 1)
            task = distributed.build_required_tasks(
                {"aaa11111111": [str(audio)]}, "moss.q4mix-v2"
            )[0]

            def fake_process(*_args, **_kwargs):
                _write_low_quality_srt(Path(task["srt_path"]))
                return {}

            config = {"paths": {"output_root": str(root)}}
            with mock.patch.object(distributed, "load_config", return_value=config), mock.patch.object(
                distributed, "setup_logger", return_value=mock.Mock()
            ), mock.patch.object(distributed, "_process_video_for_compare", side_effect=fake_process):
                result = distributed.run_windows_tasks(
                    [task],
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="moss.q4mix-v2",
                    num_workers=1,
                )

            self.assertEqual(result["completed"], 1)
            self.assertEqual(result["failed"], 0)
            self.assertEqual(result["evidence_task_ids"], [task["task_id"]])
            self.assertEqual(result["quality_passed"], 0)
            self.assertEqual(result["quality_failed"], 1)
            self.assertEqual(result["quality_failed_task_ids"], [task["task_id"]])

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
            self.assertEqual(events[1]["event"], "host_dispatch_started")
            self.assertEqual(events[1]["planned"], 1)
            self.assertEqual(events[2]["event"], "host_started")
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "complete")

    def test_offline_partition_helper_balances_using_only_explicit_share(self):
        tasks = [
            {"task_id": f"{index:016x}", "video_id": "aaa11111111", "order": index, "duration_seconds": duration}
            for index, duration in enumerate([300, 250, 180, 120, 60], 1)
        ]

        result = distributed.partition_tasks_by_duration(tasks, remote_share=0.33)

        windows = {item["task_id"] for item in result["windows"]}
        mac = {item["task_id"] for item in result["mac"]}
        self.assertFalse(windows & mac)
        self.assertEqual(windows | mac, {item["task_id"] for item in tasks})
        self.assertTrue(mac)
        self.assertTrue(windows)

    def test_adaptive_shared_batch_uses_current_host_rate_and_leaves_work_for_peer(self):
        tasks = [
            {"task_id": f"{index:016x}", "video_id": "aaa11111111", "order": index, "duration_seconds": 60}
            for index in range(1, 101)
        ]
        windows_pool = list(tasks)
        mac_pool = list(tasks)

        windows_batch = distributed._claim_shared_batch(
            windows_pool,
            10.0,
            other_host_active=True,
        )
        mac_batch = distributed._claim_shared_batch(
            mac_pool,
            5.0,
            other_host_active=True,
        )

        self.assertGreater(len(windows_batch), len(mac_batch))
        self.assertLess(len(windows_batch), len(tasks))
        self.assertLess(len(mac_batch), len(tasks))
        self.assertEqual(len(windows_batch), 20)
        self.assertEqual(len(mac_batch), 10)
        self.assertAlmostEqual(
            distributed._updated_throughput_rate(30.0, 120.0, 10.0),
            21.0,
        )

    def test_setup_only_batch_keeps_same_model_profile_until_live_inference_measurement(self):
        profiled_rate = 54.505

        rate, basis = distributed._host_rate_after_batch(
            profiled_rate,
            "same_model_same_host_profile",
            3203.133,
            199.7,
            0.0,
        )

        self.assertEqual(rate, profiled_rate)
        self.assertEqual(basis, "same_model_same_host_profile")

        rate, basis = distributed._host_rate_after_batch(
            rate,
            basis,
            1000.0,
            40.0,
            20.0,
        )
        self.assertAlmostEqual(
            rate,
            distributed._updated_throughput_rate(
                profiled_rate, 1000.0, 20.0,
                alpha=distributed.DYNAMIC_RATE_EWMA_ALPHA * 20.0 / distributed.DYNAMIC_BATCH_MIN_WORK_SECONDS,
            ),
        )
        self.assertEqual(basis, "attempted_inference_seconds")

        cold_rate, cold_basis = distributed._host_rate_after_batch(
            None,
            "cold_start_audio_budget",
            1000.0,
            100.0,
            0.0,
        )
        self.assertEqual(cold_rate, 10.0)
        self.assertEqual(cold_basis, "batch_wall_seconds")

        cold_rate, cold_basis = distributed._host_rate_after_batch(
            cold_rate,
            cold_basis,
            1000.0,
            100.0,
            20.0,
        )
        self.assertEqual(cold_rate, 50.0)
        self.assertEqual(cold_basis, "attempted_inference_seconds")

        retained_rate, retained_basis = distributed._host_rate_after_batch(
            cold_rate,
            cold_basis,
            200.0,
            20.0,
            0.0,
        )
        self.assertEqual(retained_rate, cold_rate)
        self.assertEqual(retained_basis, cold_basis)

    def test_short_inference_sample_does_not_inflate_scheduling_rate(self):
        rate, basis = distributed._host_rate_after_batch(
            5.5, "attempted_inference_seconds", 57.967, 5.453, 2.1292
        )
        self.assertEqual(basis, "attempted_inference_seconds")
        self.assertGreater(rate, 5.5)
        self.assertLess(rate, 6.0)

    def test_startup_batches_have_multiple_tasks_and_keep_longest_in_shared_pool(self):
        tasks = [
            {
                "task_id": f"{index:016x}",
                "video_id": "aaa11111111",
                "order": index,
                "duration_seconds": duration,
            }
            for index, duration in enumerate([90, 80, 70, 60, 50, 40, 30, 20], 1)
        ]

        initial, sources = distributed._take_initial_batches(tasks)

        self.assertEqual(len(initial["windows"]), 2)
        self.assertEqual(len(initial["mac"]), 1)
        self.assertEqual(sources["windows"], "cold_start_audio_budget")
        self.assertEqual(sources["mac"], "cold_start_audio_budget")
        self.assertEqual(max(task["duration_seconds"] for task in tasks), 90)
        self.assertEqual(len(tasks), 5)

    def test_same_model_rates_size_only_the_initial_batches(self):
        tasks = [
            {
                "task_id": f"{index:016x}",
                "video_id": "aaa11111111",
                "order": index,
                "duration_seconds": 10,
            }
            for index in range(1, 21)
        ]

        initial, sources = distributed._take_initial_batches(
            tasks,
            {"windows": 0.4, "mac": 0.1},
        )

        self.assertEqual(len(initial["windows"]), 5)
        self.assertEqual(len(initial["mac"]), 1)
        self.assertEqual(len(tasks), 14)
        self.assertEqual(sources["windows"], "same_model_same_host_profile")
        self.assertEqual(sources["mac"], "same_model_same_host_profile")

    def test_same_model_profile_rates_reject_mismatched_and_stale_entries(self):
        model = "whisper_transformers.ja_760m@rev|windows-cuda|mac-mps"
        now = time.time()
        payload = {
            "schema_version": 1,
            "models": {
                model: {
                    "windows": {
                        "model": model,
                        "audio_seconds_per_wall_second": 2.5,
                        "recorded_at": now,
                    },
                    "mac": {
                        "model": "different-model",
                        "audio_seconds_per_wall_second": 0.5,
                        "recorded_at": now,
                    },
                },
                "different-model": {
                    "windows": {
                        "model": "different-model",
                        "audio_seconds_per_wall_second": 99.0,
                        "recorded_at": now,
                    }
                },
            },
        }
        distributed.PROJECT_THROUGHPUT_PROFILE_PATH.write_text(
            json.dumps(payload), encoding="utf-8"
        )

        self.assertEqual(
            distributed._same_model_host_throughput_rates(model),
            {"windows": 2.5},
        )

        payload["models"][model]["windows"].update(
            {
                "metric_basis": "attempted_inference_seconds",
                "audio_seconds_per_inference_second": 4.0,
                "profiled_audio_seconds_per_second": 3.5,
            }
        )
        distributed.PROJECT_THROUGHPUT_PROFILE_PATH.write_text(
            json.dumps(payload), encoding="utf-8"
        )
        self.assertEqual(
            distributed._same_model_host_throughput_rates(model),
            {"windows": 3.5},
        )

        payload["models"][model]["mac"] = {
            "model": model,
            "audio_seconds_per_wall_second": 0.5,
            "recorded_at": now - distributed.DYNAMIC_THROUGHPUT_PROFILE_MAX_AGE_SECONDS - 1,
        }
        distributed.PROJECT_THROUGHPUT_PROFILE_PATH.write_text(
            json.dumps(payload), encoding="utf-8"
        )
        self.assertEqual(
            distributed._same_model_host_throughput_rates(model),
            {"windows": 3.5},
        )

    def test_batch_size_amortizes_measured_setup_but_keeps_rebalance_bound(self):
        self.assertEqual(distributed._dynamic_batch_work_budget_seconds(None), 120.0)
        self.assertEqual(distributed._dynamic_batch_work_budget_seconds(30.0), 120.0)
        self.assertEqual(distributed._dynamic_batch_work_budget_seconds(60.0), 240.0)
        self.assertEqual(distributed._dynamic_batch_work_budget_seconds(200.0), 100.0)
        self.assertEqual(distributed._dynamic_batch_work_budget_seconds(400.0), 60.0)

    def test_makespan_budget_subtracts_setup_and_matches_peer_finish(self):
        self.assertEqual(distributed._work_budget_until_peer_finishes(20.0, 90.0), 70.0)
        self.assertEqual(distributed._work_budget_until_peer_finishes(120.0, 30.0), 0.0)
        self.assertEqual(distributed._work_budget_until_peer_finishes(10.0, None), 110.0)

    def test_mac_prefetch_budget_includes_active_batch_before_peer_eta(self):
        # Timeline 44's final Mac claim had about 33 seconds in its current batch,
        # while Windows had about 40 seconds remaining. The next Mac task could
        # not fit in the roughly 7-second window after that active batch.
        self.assertEqual(
            distributed._prefetch_work_budget_seconds(8.875, 39.94, 33.4, 31.065),
            0.0,
        )
        self.assertIsNone(
            distributed._prefetch_work_budget_seconds(8.875, 39.94, 40.0, 31.065)
        )
        self.assertAlmostEqual(
            distributed._prefetch_work_budget_seconds(5.0, 90.0, 20.0, 60.0),
            60.0,
        )

    def test_balanced_share_accounts_for_host_speed_and_setup(self):
        own_audio = distributed._balanced_audio_share(
            400.0,
            3.0,
            1.0,
            host_setup_seconds=10.0,
            peer_setup_seconds=30.0,
        )
        self.assertAlmostEqual(own_audio, 315.0)
        self.assertAlmostEqual(10.0 + own_audio / 3.0, 30.0 + (400.0 - own_audio))

    def test_fast_host_can_claim_more_than_half_without_stealing_active_work(self):
        pool = [
            {"task_id": f"{index:016x}", "video_id": "aaa11111111", "duration_seconds": 10.0}
            for index in range(1, 11)
        ]
        batch = distributed._claim_shared_batch(
            pool,
            1.0,
            other_host_active=True,
            target_work_seconds=60.0,
        )
        self.assertEqual(len(batch), 6)
        self.assertEqual(len(pool), 4)

    def test_batch_claim_prefers_fitting_short_work_to_a_long_overshoot(self):
        pool = [
            {"task_id": "0000000000000001", "video_id": "aaa11111111", "duration_seconds": 100.0},
            {"task_id": "0000000000000002", "video_id": "aaa11111111", "duration_seconds": 20.0},
            {"task_id": "0000000000000003", "video_id": "aaa11111111", "duration_seconds": 20.0},
        ]
        batch = distributed._claim_shared_batch(
            pool,
            1.0,
            other_host_active=True,
            target_work_seconds=20.0,
        )
        self.assertEqual([task["duration_seconds"] for task in batch], [20.0])
        self.assertEqual(len(pool), 2)

    def test_idle_host_claims_shortest_unstarted_task_when_makespan_budget_is_zero(self):
        pool = [
            {"task_id": "0000000000000001", "video_id": "aaa11111111", "duration_seconds": 100.0},
            {"task_id": "0000000000000002", "video_id": "aaa11111111", "duration_seconds": 20.0},
            {"task_id": "0000000000000003", "video_id": "aaa11111111", "duration_seconds": 40.0},
        ]

        batch = distributed._claim_shared_batch(
            pool,
            1.0,
            other_host_active=True,
            target_work_seconds=0.0,
            allow_overshoot=True,
        )

        self.assertEqual([task["duration_seconds"] for task in batch], [20.0])
        self.assertEqual([task["duration_seconds"] for task in pool], [100.0, 40.0])

        prefetch_pool = list(pool)
        prefetch = distributed._claim_shared_batch(
            prefetch_pool,
            1.0,
            other_host_active=True,
            target_work_seconds=0.0,
            allow_overshoot=False,
        )
        self.assertEqual(prefetch, [])
        self.assertEqual(prefetch_pool, pool)

    def test_idle_slow_host_defers_indivisible_tail_for_faster_peer(self):
        decision = distributed._idle_host_peer_drain_decision(
            [
                {"task_id": "a", "duration_seconds": 219.267},
                {"task_id": "b", "duration_seconds": 220.633},
            ],
            5.7808,
            33.7929,
            0.583,
        )

        self.assertIsNotNone(decision)
        assert decision is not None
        self.assertAlmostEqual(decision["peer_queue_eta_seconds"], 13.61, places=1)
        self.assertGreater(decision["idle_host_shortest_eta_seconds"], 37.0)

    def test_idle_host_claims_when_peer_cannot_drain_queue_before_shortest_task(self):
        decision = distributed._idle_host_peer_drain_decision(
            [
                {"task_id": "a", "duration_seconds": 20.0},
                {"task_id": "b", "duration_seconds": 220.0},
            ],
            5.0,
            12.0,
            8.0,
        )

        self.assertIsNone(decision)

    def test_faster_ready_host_claims_entire_indivisible_timeline_tail(self):
        pool = [
            {"task_id": str(index), "duration_seconds": duration}
            for index, duration in enumerate([224.5, 231.8, 235.0, 243.001])
        ]
        budget = distributed._whole_queue_work_budget(pool, 47.7068, 6.2408, 1.057, 10.898)
        self.assertIsNotNone(budget)
        self.assertIsNone(distributed._whole_queue_work_budget(pool, 7.0, 6.2408, 1.057, 10.898))
        self.assertIsNone(distributed._whole_queue_work_budget(pool * 32, 47.7068, 6.2408, 1.057, 10.898))
        assert budget is not None
        claimed = distributed._claim_shared_batch(pool, 47.7068, other_host_active=True, target_work_seconds=budget)
        self.assertEqual(len(claimed), 4)
        self.assertEqual(pool, [])

    def test_dynamic_scheduler_has_no_cross_model_hardcoded_host_rates(self):
        self.assertEqual(distributed.DYNAMIC_BATCH_MIN_WALL_SECONDS, 120.0)
        self.assertEqual(distributed.DYNAMIC_BATCH_MAX_WALL_SECONDS, 300.0)
        self.assertEqual(distributed.DYNAMIC_BATCH_MIN_WORK_SECONDS, 60.0)
        self.assertEqual(distributed.DYNAMIC_BATCH_MAX_TASKS, 64)
        self.assertFalse(hasattr(distributed, "WINDOWS_AUDIO_PER_WALL_SECOND"))
        self.assertFalse(hasattr(distributed, "MAC_AUDIO_PER_WALL_SECOND"))
        self.assertFalse(hasattr(distributed, "WINDOWS_TARGET_FINISH_RATIO"))

    def test_host_progress_does_not_regress_on_stale_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 4):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))

            def complete_batch(tasks, **kwargs):
                callback = kwargs["progress_callback"]
                ids = [str(task["task_id"]) for task in tasks]
                callback(
                    {
                        "event": "task_started",
                        "host": "windows",
                        "task_id": ids[0],
                        "planned": len(tasks),
                        "completed": 0,
                        "failed": 0,
                    }
                )
                callback(
                    {
                        "event": "task_started",
                        "host": "windows",
                        "task_id": ids[1],
                        "planned": len(tasks),
                        "completed": 0,
                        "failed": 0,
                    }
                )
                callback(
                    {
                        "event": "task_finished",
                        "host": "windows",
                        "task_id": ids[0],
                        "planned": len(tasks),
                        "completed": 1,
                        "failed": 0,
                    }
                )
                callback(
                    {
                        "event": "heartbeat",
                        "host": "windows",
                        "planned": len(tasks),
                        "completed": 0,
                        "failed": 0,
                        "current_task_ids": [],
                    }
                )
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": ids,
                    "evidence_task_ids": ids,
                    "attempted_task_ids": ids,
                }

            with mock.patch.object(distributed, "run_windows_tasks", side_effect=complete_batch), mock.patch.object(
                distributed, "DYNAMIC_BATCH_MAX_TASKS", 3
            ):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="whisper_transformers.ja_760m",
                    windows_workers=1,
                    remote_mode="off",
                )

            events = [
                json.loads(line)
                for line in (work_root / "distributed_asr_events.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            completed_counts = [
                int(event["completed"])
                for event in events
                if event.get("host") == "windows"
                and event.get("batch") is not None
                and event.get("completed") is not None
            ]

            self.assertEqual(result["status"], "complete")
            self.assertGreaterEqual(len(completed_counts), 3, f"events={events!r}")
            self.assertEqual(completed_counts, sorted(completed_counts))
            heartbeat = next(event for event in events if event.get("event") == "heartbeat")
            started = [event for event in events if event.get("event") == "task_started"]
            self.assertEqual(heartbeat["current_task_ids"], [started[1]["task_id"]])
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["hosts"]["windows"]["completed"], 3)

    def test_throughput_history_is_ignored_when_it_belongs_to_another_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            distributed._record_host_throughput(root, "windows", 10, 100, model="faster_whisper.small")
            distributed._record_host_throughput(root, "mac", 20, 100, model="faster_whisper.small")
            self.assertIsNone(distributed._measured_remote_share(root, model="moss.q4mix-v2"))

            distributed._record_host_throughput(root, "windows", 10, 100, model="moss.q4mix-v2")
            distributed._record_host_throughput(root, "mac", 20, 100, model="moss.q4mix-v2")
            self.assertAlmostEqual(distributed._measured_remote_share(root, model="moss.q4mix-v2"), 1 / 3)

    def test_paired_throughput_profile_is_reused_across_fresh_work_roots(self):
        model = "cohere_asr.ja@rev|windows-cuda|mac-mps"
        with tempfile.TemporaryDirectory() as tmp:
            completed_run = Path(tmp) / "run-1"
            next_run = Path(tmp) / "run-2"
            completed_run.mkdir()
            next_run.mkdir()
            distributed._record_host_throughput(
                completed_run,
                "windows",
                204.953,
                33981.114,
                model=model,
            )
            distributed._record_host_throughput(
                completed_run,
                "mac",
                1558.188,
                15663.527,
                model=model,
            )

            share = distributed._measured_remote_share(next_run, model=model)

            self.assertIsNotNone(share)
            self.assertAlmostEqual(share, 0.0572, places=3)
            self.assertGreaterEqual(share, 0.05)
            profile = json.loads(distributed.PROJECT_THROUGHPUT_PROFILE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(profile["models"][model]["windows"]["run_id"], "run-1")
            self.assertEqual(profile["models"][model]["mac"]["run_id"], "run-1")

    def test_paired_throughput_profile_is_not_reused_for_another_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            completed_run = Path(tmp) / "run-1"
            next_run = Path(tmp) / "run-2"
            completed_run.mkdir()
            next_run.mkdir()
            for host, elapsed in (("windows", 10), ("mac", 20)):
                distributed._record_host_throughput(
                    completed_run,
                    host,
                    elapsed,
                    100,
                    model="cohere_asr.ja@rev|windows-cuda|mac-mps",
                )

            self.assertIsNone(
                distributed._measured_remote_share(next_run, model="whisper_ja_760m|windows-cuda|mac-mps")
            )

    def test_throughput_allows_attempted_audio_without_timestamped_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            distributed._record_host_throughput(
                root,
                "windows",
                10,
                100,
                model="moss.q4mix-v2",
                completed_duration_seconds=80,
            )
            distributed._record_host_throughput(
                root,
                "mac",
                20,
                100,
                model="moss.q4mix-v2",
                completed_duration_seconds=100,
            )

            metrics = json.loads((root / distributed.THROUGHPUT_METRICS_NAME).read_text(encoding="utf-8"))
            self.assertEqual(metrics["windows"]["metric_basis"], "batch_wall_seconds")
            self.assertEqual(metrics["windows"]["attempted_duration_seconds"], 100)
            self.assertEqual(metrics["windows"]["completed_duration_seconds"], 80)
            self.assertAlmostEqual(metrics["windows"]["audio_seconds_per_wall_second"], 10)
            self.assertAlmostEqual(metrics["windows"]["usable_audio_seconds_per_wall_second"], 8)

    def test_inference_profile_is_saved_and_setup_only_run_does_not_replace_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "run-inference"
            second = Path(tmp) / "run-setup-only"
            first.mkdir()
            second.mkdir()
            model = "whisper_transformers.ja_760m@rev|windows-cuda|mac-mps"

            distributed._record_host_throughput(
                first,
                "windows",
                20,
                100,
                model=model,
                attempted_inference_seconds=10,
                profiled_audio_seconds_per_second=8,
                setup_overhead_seconds=10,
            )
            distributed._record_host_throughput(
                second,
                "windows",
                40,
                100,
                model=model,
                setup_overhead_seconds=40,
            )

            profile = json.loads(
                distributed.PROJECT_THROUGHPUT_PROFILE_PATH.read_text(encoding="utf-8")
            )
            metric = profile["models"][model]["windows"]
            self.assertEqual(metric["run_id"], "run-inference")
            self.assertEqual(metric["metric_basis"], "attempted_inference_seconds")
            self.assertEqual(metric["audio_seconds_per_inference_second"], 10)
            self.assertEqual(metric["profiled_audio_seconds_per_second"], 8)
            self.assertEqual(
                distributed._same_model_host_throughput_rates(model)["windows"], 8
            )
            run_metrics = json.loads(
                (second / distributed.THROUGHPUT_METRICS_NAME).read_text(encoding="utf-8")
            )
            self.assertEqual(run_metrics["windows"]["metric_basis"], "batch_wall_seconds")

    def test_host_profile_remains_diagnostic_not_a_runtime_partition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = distributed._throughput_model_key("moss.q4mix-v2", "moss:q4mix-v2")
            distributed._record_host_throughput(root, "windows", 10, 100, model=profile)
            distributed._record_host_throughput(root, "mac", 20, 100, model=profile)

            self.assertNotEqual(profile, "moss.q4mix-v2")
            self.assertAlmostEqual(distributed._measured_remote_share(root, model=profile), 1 / 3)
            self.assertEqual(distributed.DYNAMIC_RATE_EWMA_ALPHA, 0.5)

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
            invocations = {"windows": 0, "mac": 0}

            def complete(host, tasks):
                invocations[host] += 1
                seen[host].update(task["task_id"] for task in tasks)
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                time.sleep(0.01)
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": [task["task_id"] for task in tasks],
                    "evidence_task_ids": [task["task_id"] for task in tasks],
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
                    remote_share=0.25,
                    progress_callback=progress_events.append,
                )

            self.assertFalse(seen["windows"] & seen["mac"])
            self.assertEqual(len(seen["windows"] | seen["mac"]), 4)
            self.assertGreaterEqual(invocations["windows"], 1)
            self.assertGreaterEqual(invocations["mac"], 1)
            allocation = next(event for event in progress_events if event.get("event") == "allocation")
            self.assertEqual(allocation["assignments"], {"windows": 2, "mac": 1})
            self.assertEqual(
                allocation["initial_batch_task_counts"],
                {"windows": 2, "mac": 1},
            )
            self.assertEqual(allocation["allocation_strategy"], "adaptive_makespan_shared_queue")
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertTrue(manifest["legacy_remote_share_ignored"])
            self.assertEqual(manifest["queue_remaining_count"], 0)
            self.assertEqual(result["hosts"]["windows"]["completed"], len(seen["windows"]))
            self.assertEqual(result["hosts"]["mac"]["completed"], len(seen["mac"]))
            self.assertTrue(result["remote_cleanup_verified"])
            for host in ("windows", "mac"):
                metrics = result["hosts"][host]
                self.assertTrue(metrics["dispatch_started_at_utc"])
                self.assertTrue(metrics["dispatch_finished_at_utc"])
                self.assertGreaterEqual(metrics["elapsed_seconds"], 0)
            host_metrics_path = work_root / distributed.THROUGHPUT_METRICS_NAME
            self.assertTrue(host_metrics_path.is_file(), json.dumps(result["hosts"], default=str))
            host_metrics = json.loads(host_metrics_path.read_text(encoding="utf-8"))
            self.assertTrue(set(host_metrics) <= {"windows", "mac"})
            self.assertTrue(host_metrics)
            self.assertTrue(
                all(value["audio_seconds_per_wall_second"] > 0 for value in host_metrics.values())
            )
            final_cleanup_events = [
                event for event in progress_events if event.get("event") == "final_cleanup_result"
            ]
            self.assertEqual(len(final_cleanup_events), 1)
            self.assertTrue(final_cleanup_events[0]["cleanup_verified"])

    def test_mac_prefetch_reserves_and_prepares_next_batch_during_current_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 31):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, 10)
                files.append(str(audio))

            prefetch_started = threading.Event()
            windows_started = threading.Event()
            mac_calls: list[dict[str, Any]] = []
            prefetch_budget_calls: list[tuple[Any, ...]] = []
            original_prefetch_budget = distributed._prefetch_work_budget_seconds

            def tracked_prefetch_budget(*args):
                prefetch_budget_calls.append(args)
                return original_prefetch_budget(*args)

            class FakeProcess:
                @staticmethod
                def poll():
                    return None

            class FakeSession:
                def __init__(self, *_args, **_kwargs):
                    self.process = None
                    self.remote_created = True
                    self.remote_root = "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-test"

                def stop(self):
                    self.process = None

            def fake_prefetch(tasks, **kwargs):
                prefetch_started.set()
                time.sleep(0.02)
                return {
                    "batch_number": kwargs["batch_number"],
                    "task_ids": [task["task_id"] for task in tasks],
                    "prefetch_seconds": 0.02,
                }

            def windows_run(tasks, **kwargs):
                progress_callback = kwargs.get("progress_callback")
                if progress_callback and tasks:
                    progress_callback(
                        {
                            "event": "task_started",
                            "task_id": tasks[0]["task_id"],
                            "source_name": tasks[0]["source_name"],
                        }
                    )
                windows_started.set()
                self.assertTrue(prefetch_started.wait(timeout=3))
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                ids = [task["task_id"] for task in tasks]
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": ids,
                    "evidence_task_ids": ids,
                    "attempted_task_ids": ids,
                }

            def mac_run(tasks, **kwargs):
                session = kwargs["session"]
                session.process = FakeProcess()
                mac_calls.append({"ids": [task["task_id"] for task in tasks], "prepared": kwargs.get("prepared_batch")})
                if kwargs.get("prepared_batch") is None:
                    self.assertTrue(windows_started.wait(timeout=3))
                    kwargs["progress_callback"](
                        {
                            "event": "task_started",
                            "task_id": tasks[0]["task_id"],
                            "source_name": tasks[0]["source_name"],
                        }
                    )
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                ids = [task["task_id"] for task in tasks]
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "imported_task_ids": ids,
                    "evidence_task_ids": ids,
                    "attempted_task_ids": ids,
                    "cleanup_verified": True,
                }

            with mock.patch.object(
                distributed,
                "_prefetch_work_budget_seconds",
                side_effect=tracked_prefetch_budget,
            ), mock.patch.object(
                distributed,
                "probe_remote_mac",
                return_value={"host": "mac", "available": True, "os": "Darwin", "arch": "arm64"},
            ), mock.patch.object(distributed, "_MacWhisperSession", FakeSession), mock.patch.object(
                distributed, "_prepare_remote_mac_whisper_batch", side_effect=fake_prefetch
            ), mock.patch.object(distributed, "_cleanup_remote_path", return_value=True), mock.patch.object(
                distributed,
                "_same_model_host_throughput_rates",
                return_value={"windows": 0.05, "mac": 0.1},
            ), mock.patch.object(
                distributed, "run_windows_tasks", side_effect=windows_run
            ), mock.patch.object(distributed, "run_remote_mac_tasks", side_effect=mac_run):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="whisper_transformers.ja_760m",
                    windows_workers=1,
                    remote_mode="required",
                    remote_host="mac",
                )

            self.assertTrue(prefetch_started.is_set())
            self.assertTrue(prefetch_budget_calls)
            self.assertGreaterEqual(len(mac_calls), 2)
            self.assertTrue(any(call["prepared"] is not None for call in mac_calls[1:]))
            self.assertEqual(result["resolved_count"], 30)

    def test_fast_host_claims_shared_work_while_peer_is_still_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 7):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))

            mac_waiting = threading.Event()
            windows_claimed_more = threading.Event()
            seen = {"windows": set(), "mac": set()}
            calls = {"windows": 0, "mac": 0}

            def windows_run(tasks, **kwargs):
                calls["windows"] += 1
                ids = {task["task_id"] for task in tasks}
                self.assertFalse(seen["windows"] & ids)
                self.assertFalse(seen["mac"] & ids)
                seen["windows"].update(ids)
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                if calls["windows"] > 1:
                    windows_claimed_more.set()
                time.sleep(0.02)
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": sorted(ids),
                    "evidence_task_ids": sorted(ids),
                    "attempted_task_ids": sorted(ids),
                }

            def mac_run(tasks, **kwargs):
                calls["mac"] += 1
                if calls["mac"] == 1:
                    mac_waiting.set()
                    self.assertTrue(windows_claimed_more.wait(timeout=2))
                ids = {task["task_id"] for task in tasks}
                self.assertFalse(seen["windows"] & ids)
                self.assertFalse(seen["mac"] & ids)
                seen["mac"].update(ids)
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "imported_task_ids": sorted(ids),
                    "evidence_task_ids": sorted(ids),
                    "attempted_task_ids": sorted(ids),
                    "cleanup_verified": True,
                }

            with mock.patch.object(
                distributed,
                "probe_remote_mac",
                return_value={"host": "mac", "available": True, "os": "Darwin", "arch": "arm64"},
            ), mock.patch.object(
                distributed, "run_windows_tasks", side_effect=windows_run
            ), mock.patch.object(
                distributed, "run_remote_mac_tasks", side_effect=mac_run
            ):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="whisper_transformers.ja_760m",
                    windows_workers=1,
                    remote_mode="auto",
                    remote_host="mac",
                )

            self.assertTrue(mac_waiting.is_set())
            self.assertGreater(calls["windows"], 1)
            self.assertEqual(seen["windows"] | seen["mac"], {
                task["task_id"] for task in distributed.build_required_tasks(
                    {"aaa11111111": files}, "whisper_transformers.ja_760m"
                )
            })
            self.assertFalse(seen["windows"] & seen["mac"])
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["allocation_strategy"], "adaptive_makespan_shared_queue")
            self.assertEqual(manifest["queue_remaining_count"], 0)
            self.assertEqual(
                len(manifest["assignments"]["windows"]) + len(manifest["assignments"]["mac"]),
                len(files),
            )

    def test_mac_recovers_after_preflight_failure_and_claims_only_shared_unstarted_work(self):
        self._assert_mac_releases_only_unstarted_work(fail_mid_batch=False)

    def test_mac_recovers_from_dns_loss_after_completing_a_batch(self):
        self._assert_mac_releases_only_unstarted_work(fail_mid_batch=True)

    def _assert_mac_releases_only_unstarted_work(self, *, fail_mid_batch):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 101):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))

            seen = {"windows": set(), "mac": set()}
            calls = {"windows": 0, "mac": 0, "probe": 0}
            seen_lock = threading.Lock()

            def probe(_host, _timeout):
                calls["probe"] += 1
                if not fail_mid_batch and calls["probe"] == 1:
                    return {"host": "mac", "available": False, "error": "temporary offline"}
                return {"host": "mac", "available": True, "os": "Darwin", "arch": "arm64"}

            def complete(host, tasks):
                ids = {str(task["task_id"]) for task in tasks}
                with seen_lock:
                    self.assertFalse(seen["windows"] & ids)
                    self.assertFalse(seen["mac"] & ids)
                    seen[host].update(ids)
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": sorted(ids),
                    "evidence_task_ids": sorted(ids),
                    "attempted_task_ids": sorted(ids),
                    "cleanup_verified": True,
                }

            def windows_run(tasks, **_kwargs):
                calls["windows"] += 1
                result = complete("windows", tasks)
                time.sleep(0.02)
                return result

            def mac_run(tasks, **_kwargs):
                calls["mac"] += 1
                if fail_mid_batch and calls["mac"] == 2:
                    raise distributed._MacInputDnsUnavailable("Mac batch DNS temporarily unavailable")
                return complete("mac", tasks)

            with mock.patch.object(distributed, "probe_remote_mac", side_effect=probe), mock.patch.object(
                distributed, "run_windows_tasks", side_effect=windows_run
            ), mock.patch.object(distributed, "run_remote_mac_tasks", side_effect=mac_run), mock.patch.object(
                distributed, "MAC_PREFLIGHT_RETRY_INTERVAL_SECONDS", 0.01
            ), mock.patch.object(distributed, "MAC_PREFLIGHT_RECOVERY_WINDOW_SECONDS", 0.5), mock.patch.object(
                distributed, "DYNAMIC_BATCH_MAX_TASKS", 1
            ):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="whisper_transformers.ja_760m",
                    windows_workers=1,
                    remote_mode="auto",
                    remote_host="mac",
                )

            required_ids = {
                str(task["task_id"])
                for task in distributed.build_required_tasks(
                    {"aaa11111111": files}, "whisper_transformers.ja_760m"
                )
            }
            self.assertEqual(result["status"], "complete")
            mac_result = result.get("hosts", {}).get("mac", {})
            mac_summary = {
                key: mac_result.get(key)
                for key in (
                    "planned",
                    "completed",
                    "failed",
                    "error",
                    "preflight_failures",
                    "preflight_requeued_task_ids",
                )
            }
            self.assertGreaterEqual(
                calls["probe"],
                2,
                f"calls={calls}; mac={mac_summary}; events={result.get('events_path')}",
            )
            self.assertGreater(calls["mac"], 0)
            self.assertEqual(seen["windows"] | seen["mac"], required_ids)
            self.assertFalse(seen["windows"] & seen["mac"])
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertTrue(manifest["remote_preflight_retries"][0]["available"])
            self.assertTrue(manifest["hosts"]["mac"]["preflight_failures"])
            events = [
                json.loads(line)
                for line in (work_root / "distributed_asr_events.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            self.assertTrue(any(event.get("event") == "host_pool_returned" for event in events))
            self.assertTrue(any(event.get("event") == "host_pool_recovered" for event in events))

    def test_auto_mode_windows_starts_while_mac_preflight_is_still_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 5):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))

            probe_started = threading.Event()
            windows_started = threading.Event()
            release_probe = threading.Event()
            result_box = {}
            error_box = {}

            def blocked_probe(host, _timeout):
                probe_started.set()
                if not release_probe.wait(timeout=3):
                    raise RuntimeError("test did not release Mac preflight")
                return {"host": host, "available": True, "os": "Darwin", "arch": "arm64"}

            def windows_run(tasks, **_kwargs):
                windows_started.set()
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                ids = [task["task_id"] for task in tasks]
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": ids,
                    "evidence_task_ids": ids,
                    "attempted_task_ids": ids,
                }

            def mac_run(tasks, **_kwargs):
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                ids = [task["task_id"] for task in tasks]
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "imported_task_ids": ids,
                    "evidence_task_ids": ids,
                    "attempted_task_ids": ids,
                    "cleanup_verified": True,
                }

            def run():
                try:
                    result_box["result"] = distributed.run_distributed_audio_asr(
                        {"aaa11111111": files},
                        work_root=work_root,
                        repo_root=root,
                        model_specs=[],
                        device="cuda",
                        config_path=None,
                        config_overrides=None,
                        primary_label="whisper_transformers.ja_760m",
                        windows_workers=1,
                        remote_mode="auto",
                        remote_host="mac",
                    )
                except Exception as exc:  # pragma: no cover - surfaced below
                    error_box["error"] = exc

            with mock.patch.object(distributed, "probe_remote_mac", side_effect=blocked_probe), mock.patch.object(
                distributed, "run_windows_tasks", side_effect=windows_run
            ), mock.patch.object(distributed, "run_remote_mac_tasks", side_effect=mac_run):
                runner = threading.Thread(target=run, daemon=True)
                runner.start()
                self.assertTrue(probe_started.wait(timeout=2))
                self.assertTrue(
                    windows_started.wait(timeout=2),
                    "Windows must start without waiting for automatic-mode Mac preflight",
                )
                release_probe.set()
                runner.join(timeout=3)

            self.assertFalse(runner.is_alive())
            self.assertNotIn("error", error_box)
            self.assertEqual(result_box["result"]["status"], "complete")

    def test_auto_mode_mac_preflight_failure_returns_unstarted_seed_without_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 5):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))

            windows_calls = []

            def windows_run(tasks, **kwargs):
                phase = str(kwargs.get("phase") or "primary")
                ids = [task["task_id"] for task in tasks]
                windows_calls.append((phase, ids))
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": ids,
                    "evidence_task_ids": ids,
                    "attempted_task_ids": ids,
                }

            with mock.patch.object(
                distributed,
                "probe_remote_mac",
                return_value={"host": "mac", "available": False, "error": "offline"},
            ), mock.patch.object(
                distributed,
                "run_windows_tasks",
                side_effect=windows_run,
            ), mock.patch.object(
                distributed,
                "run_remote_mac_tasks",
                side_effect=AssertionError("audio must not be uploaded after failed preflight"),
            ):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="whisper_transformers.ja_760m",
                    windows_workers=1,
                    remote_mode="auto",
                    remote_host="mac",
                )

            self.assertEqual(result["status"], "complete")
            self.assertTrue(result["remote_cleanup_verified"])
            self.assertTrue(any(phase == "primary" for phase, _ids in windows_calls))
            self.assertFalse(any(phase == "fallback" for phase, _ids in windows_calls))
            windows_ids = [task_id for _phase, ids in windows_calls for task_id in ids]
            self.assertEqual(len(windows_ids), len(set(windows_ids)))
            self.assertEqual(len(windows_ids), 4)
            manifest = json.loads((work_root / distributed.RUN_MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertFalse(manifest["remote_probe"]["available"])
            self.assertTrue(manifest["hosts"]["mac"]["preflight_failures"])
            events = [
                json.loads(line)
                for line in (work_root / "distributed_asr_events.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            self.assertTrue(any(event.get("event") == "host_pool_returned" for event in events))

    def test_missing_mac_result_is_assigned_to_windows_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 3):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))

            windows_calls = []

            def windows_run(tasks, **_kwargs):
                windows_calls.append([task["task_id"] for task in tasks])
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                ids = [task["task_id"] for task in tasks]
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": ids,
                    "evidence_task_ids": ids,
                    "failures": [],
                }

            def mac_run(tasks, **_kwargs):
                return {
                    "planned": len(tasks),
                    "completed": 0,
                    "failed": len(tasks),
                    "failures": [
                        {"task_id": task["task_id"], "error": "simulated missing transcript"}
                        for task in tasks
                    ],
                    "cleanup_verified": True,
                }

            with mock.patch.object(
                distributed,
                "probe_remote_mac",
                return_value={"host": "mac", "available": True, "os": "Darwin", "arch": "arm64"},
            ), mock.patch.object(
                distributed,
                "partition_tasks_by_duration",
                side_effect=lambda tasks, _share: {"windows": list(tasks[:1]), "mac": list(tasks[1:])},
            ), mock.patch.object(
                distributed,
                "run_windows_tasks",
                side_effect=windows_run,
            ), mock.patch.object(
                distributed,
                "run_remote_mac_tasks",
                side_effect=mac_run,
            ):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="whisper_transformers.ja_760m",
                    windows_workers=1,
                    remote_mode="required",
                    remote_host="mac",
                )

            self.assertEqual(len(windows_calls), 2)
            self.assertEqual(len(windows_calls[0]), 1)
            self.assertEqual(len(windows_calls[1]), 1)
            self.assertFalse(set(windows_calls[0]) & set(windows_calls[1]))
            self.assertEqual(len(set(windows_calls[0] + windows_calls[1])), 2)
            self.assertEqual(result["resolved_count"], 2)

    def test_windows_primary_failure_falls_back_while_mac_is_still_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "work"
            files = []
            for index in range(1, 3):
                audio = work_root / "video" / f"V1-{index:04d}_aaa11111111.wav"
                _write_wav(audio, index)
                files.append(str(audio))

            fallback_started = threading.Event()
            mac_finished = threading.Event()
            windows_calls = []

            class FakeProcess:
                @staticmethod
                def poll():
                    return None

            class FakeSession:
                def __init__(self, *_args, **_kwargs):
                    self.process = FakeProcess()
                    self.remote_created = True
                    self.remote_root = "/Users/be/codex-temp/song-serch-lyrics-tasks/song-asr-test"

                def stop(self):
                    self.process = None

            def windows_run(tasks, **kwargs):
                phase = kwargs.get("phase")
                task_ids = [str(task["task_id"]) for task in tasks]
                windows_calls.append((phase, task_ids))
                if phase == "primary":
                    return {
                        "planned": len(tasks),
                        "completed": 0,
                        "failed": len(tasks),
                        "completed_task_ids": [],
                        "evidence_task_ids": [],
                        "attempted_task_ids": task_ids,
                        "failures": [
                            {"task_id": task_id, "error": "simulated CUDA task failure"}
                            for task_id in task_ids
                        ],
                    }
                fallback_started.set()
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": task_ids,
                    "evidence_task_ids": task_ids,
                    "attempted_task_ids": task_ids,
                    "failures": [],
                }

            def mac_run(tasks, **kwargs):
                self.assertTrue(fallback_started.wait(timeout=3))
                for task in tasks:
                    _write_usable_srt(Path(task["srt_path"]))
                task_ids = [str(task["task_id"]) for task in tasks]
                mac_finished.set()
                return {
                    "planned": len(tasks),
                    "completed": len(tasks),
                    "failed": 0,
                    "completed_task_ids": task_ids,
                    "evidence_task_ids": task_ids,
                    "attempted_task_ids": task_ids,
                    "cleanup_verified": True,
                }

            with mock.patch.object(
                distributed,
                "probe_remote_mac",
                return_value={"host": "mac", "available": True, "os": "Darwin", "arch": "arm64"},
            ), mock.patch.object(
                distributed,
                "partition_tasks_by_duration",
                side_effect=lambda tasks, _share: {"windows": list(tasks[:1]), "mac": list(tasks[1:])},
            ), mock.patch.object(
                distributed,
                "_MacWhisperSession",
                FakeSession,
            ), mock.patch.object(
                distributed,
                "_cleanup_remote_path",
                return_value=True,
            ), mock.patch.object(
                distributed,
                "run_windows_tasks",
                side_effect=windows_run,
            ), mock.patch.object(
                distributed,
                "run_remote_mac_tasks",
                side_effect=mac_run,
            ):
                result = distributed.run_distributed_audio_asr(
                    {"aaa11111111": files},
                    work_root=work_root,
                    repo_root=root,
                    model_specs=[],
                    device="cuda",
                    config_path=None,
                    config_overrides=None,
                    primary_label="whisper_transformers.ja_760m",
                    windows_workers=1,
                    remote_mode="required",
                    remote_host="mac",
                )

            self.assertTrue(fallback_started.is_set())
            self.assertTrue(mac_finished.is_set())
            self.assertEqual([phase for phase, _ in windows_calls], ["primary", "fallback"])
            self.assertEqual(windows_calls[0][1], windows_calls[1][1])
            self.assertEqual(result["resolved_count"], 2)


if __name__ == "__main__":
    unittest.main()
