from __future__ import annotations

import atexit
from functools import lru_cache
import json
import os
import re
import subprocess
import threading
import wave
import queue
import time
from pathlib import Path
from typing import Any

from scripts.moss_capi_common import adaptive_timeout_budget, write_transcript_diagnostic


def _collect_segments(model, segment_wav: str, language: str) -> dict:
    run_language = None if str(language).lower() == "auto" else language
    segments, info = model.transcribe(segment_wav, language=run_language, vad_filter=False)
    collected: list[dict[str, Any]] = []
    texts = []
    probs = []
    for seg in segments:
        texts.append(seg.text.strip())
        seg_prob = 1.0 - float(getattr(seg, "avg_logprob", -1.0) / -5.0)
        probs.append(max(0.0, min(1.0, seg_prob)))
        collected.append(
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": seg.text.strip(),
                "confidence": round(probs[-1], 4),
            }
        )
    confidence = round(sum(probs) / len(probs), 4) if probs else 0.0
    return {
        "text": " ".join(part for part in texts if part).strip(),
        "confidence": confidence,
        "segments": collected,
        "language": getattr(info, "language", language),
    }


@lru_cache(maxsize=8)
def _load_faster_whisper_model(
    model_size: str,
    run_device: str,
    compute_type: str,
    model_root: str | None,
    num_workers: int = 1,
):
    from faster_whisper import WhisperModel

    return WhisperModel(
        model_size,
        device=run_device,
        compute_type=compute_type,
        download_root=model_root,
        num_workers=max(1, int(num_workers)),
    )


def _windows_path_to_wsl(path: str | Path) -> str:
    value = str(Path(path).resolve())
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", value)
    if match is None:
        raise RuntimeError(f"MOSS WSL runtime requires a local drive path: {value}")
    tail = match.group(2).replace("\\", "/")
    return f"/mnt/{match.group(1).lower()}/{tail}"


class _MossWslServer:
    """Keep one WSL model context alive for this Python process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._stdout_lines: queue.Queue[str | None] = queue.Queue()
        self._stderr_tail: list[str] = []
        self._stderr_lock = threading.Lock()
        self._stderr_finished = threading.Event()
        self._backend_event = threading.Event()
        self._selected_backend: str | None = None
        self._worker_path: str | None = None
        self._model_path: str | None = None
        self._library_path: str | None = None
        self._model_root: str | None = None
        self._adaptive_samples: list[dict[str, float]] = []
        # Requests share one CUDA model context. Serialize the whole budget / infer /
        # record transaction so concurrent callers never calculate from stale history.
        self._adaptive_sample_lock = threading.Lock()

    def adaptive_timeout(
        self,
        audio_seconds: float,
        *,
        multiplier: float = 2.0,
        cold_start_timeout_seconds: float = 300.0,
    ) -> dict[str, float | int | str]:
        with self._lock:
            return adaptive_timeout_budget(
                audio_seconds,
                list(self._adaptive_samples),
                multiplier=multiplier,
                cold_start_timeout_seconds=cold_start_timeout_seconds,
            )

    def record_completed_sample(self, audio_seconds: float, inference_seconds: float) -> None:
        if audio_seconds <= 0 or inference_seconds <= 0:
            return
        with self._lock:
            self._adaptive_samples.append(
                {"audio_seconds": float(audio_seconds), "inference_seconds": float(inference_seconds)}
            )

    def _stop(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def reset_after_failure(self) -> None:
        """Restart the native worker before retrying a failed CUDA inference."""
        with self._lock:
            self._stop()

    def _stderr_diagnostic_tail(self, max_chars: int = 10000) -> str:
        with self._stderr_lock:
            lines = list(self._stderr_tail[-120:])
        return "\n".join(lines)[-max_chars:]

    def _read_stdout(self, process: subprocess.Popen, target_queue: queue.Queue[str | None]) -> None:
        assert process.stdout is not None
        for line in process.stdout:
            target_queue.put(line)
        target_queue.put(None)

    def _read_stderr(
        self,
        process: subprocess.Popen,
        target_tail: list[str],
        finished_event: threading.Event,
    ) -> None:
        assert process.stderr is not None
        try:
            for line in process.stderr:
                with self._stderr_lock:
                    target_tail.append(line.rstrip())
                    del target_tail[:-120]
                    if "backend:" in line.casefold():
                        self._selected_backend = line.rstrip()
                        self._backend_event.set()
        finally:
            finished_event.set()

    def _next_json(self, timeout: float) -> dict:
        try:
            line = self._stdout_lines.get(timeout=timeout)
        except queue.Empty as exc:
            self._stop()
            raise TimeoutError(f"MOSS WSL worker produced no response within {timeout:.0f}s") from exc
        if line is None:
            process = self._process
            if process is not None and process.poll() is None:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._stop()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            code = process.poll() if process is not None else None
            if self._process is process:
                self._process = None
            self._stderr_finished.wait(timeout=1)
            with self._stderr_lock:
                detail = "\n".join(self._stderr_tail[-120:])
            raise RuntimeError(f"MOSS WSL worker exited unexpectedly ({code}): {detail[-10000:]}")
        try:
            return json.loads(line)
        except json.JSONDecodeError as exc:
            self._stop()
            raise RuntimeError(f"MOSS WSL worker emitted invalid JSON: {line[:300]!r}") from exc

    def _start(self, model_path: Path, library_path: Path, worker_path: Path) -> None:
        self._stop()
        stdout_lines: queue.Queue[str | None] = queue.Queue()
        stderr_tail: list[str] = []
        self._stdout_lines = stdout_lines
        self._stderr_tail = stderr_tail
        self._stderr_finished = threading.Event()
        self._backend_event.clear()
        self._selected_backend = None
        self._model_path = str(model_path.resolve())
        self._library_path = str(library_path.resolve())
        self._worker_path = str(worker_path.resolve())
        command = [
            "wsl.exe", "--exec", "env",
            f"LD_LIBRARY_PATH={_windows_path_to_wsl(library_path.parent)}:/usr/lib/wsl/lib",
            "MTD_DEVICE=cuda", "MT_KV_F16=1", "MT_KV_EVICT_S=45", "MTD_THREADS=8", "OMP_NUM_THREADS=8",
            "python3", "-u", _windows_path_to_wsl(worker_path),
            "--library", _windows_path_to_wsl(library_path),
            "--model", _windows_path_to_wsl(model_path),
            "--serve",
        ]
        environment = dict(os.environ)
        environment.setdefault("WSL_UTF8", "1")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=environment,
            creationflags=creationflags,
        )
        threading.Thread(target=self._read_stdout, args=(self._process, stdout_lines), daemon=True).start()
        threading.Thread(
            target=self._read_stderr,
            args=(self._process, stderr_tail, self._stderr_finished),
            daemon=True,
        ).start()
        ready = self._next_json(timeout=300)
        if (
            not ready.get("ready")
            or ready.get("model_sha256") != "e78bb1427fb78367e4d8c465724b61131f8c53099f0e21afb54b172a11778eb2"
            or ready.get("device") != "wsl2-cuda"
        ):
            self._stop()
            raise RuntimeError("MOSS WSL worker did not verify the expected Q4Mix v2 model")
        if not self._backend_event.wait(timeout=10):
            self._stop()
            raise RuntimeError("MOSS WSL CUDA backend did not report its selected device")
        with self._stderr_lock:
            backend_line = self._selected_backend or ""
        if "backend: cuda0" not in backend_line.casefold():
            self._stop()
            raise RuntimeError(f"MOSS WSL expected CUDA0 but selected another backend: {backend_line[-300:]}")

    def request(
        self,
        audio_path: Path,
        language: str,
        *,
        model_path: Path,
        library_path: Path,
        worker_path: Path,
        timeout: float,
        max_new_tokens: int = 0,
    ) -> dict:
        with self._lock:
            identity = (str(model_path.resolve()), str(library_path.resolve()), str(worker_path.resolve()))
            current = (self._model_path, self._library_path, self._worker_path)
            if self._process is None or self._process.poll() is not None or current != identity:
                self._start(model_path, library_path, worker_path)
            process = self._process
            if process is None or process.stdin is None:
                raise RuntimeError("MOSS WSL worker failed to start")
            request_id = f"{os.getpid()}-{threading.get_ident()}-{threading.get_native_id()}"
            request_started = time.monotonic()
            process.stdin.write(
                json.dumps(
                    {
                        "id": request_id,
                        "input": _windows_path_to_wsl(audio_path),
                        "language": language,
                        "max_new_tokens": int(max_new_tokens),
                    }
                )
                + "\n"
            )
            process.stdin.flush()
            result = self._next_json(timeout=timeout)
            if result.get("id") != request_id:
                self._stop()
                raise RuntimeError("MOSS WSL worker response id did not match request")
            if not result.get("ok"):
                error = str(result.get("error") or "MOSS WSL transcription failed")
                stderr_tail = self._stderr_diagnostic_tail()
                if stderr_tail:
                    error = f"{error}\nMOSS WSL worker stderr tail:\n{stderr_tail}"
                raise RuntimeError(error)
            completed = result["result"]
            completed["_request_inference_seconds"] = round(time.monotonic() - request_started, 4)
            return completed


_MOSS_WSL_SERVER = _MossWslServer()
atexit.register(_MOSS_WSL_SERVER._stop)


COHERE_ASR_JA_REVISION = "8f1794e22b802731bdbf8ce53ff08f96a5af2bb4"
COHERE_ASR_JA_CUDA_REFERENCE_RTF = 56.3173051 / 6400.0165625


def _default_cohere_asr_paths() -> tuple[Path, Path, Path]:
    repo_root = Path(__file__).resolve().parents[2]
    bench_root = repo_root.parent / "asr_candidate_bench"
    return (
        bench_root / "cohere_venv" / "Scripts" / "python.exe",
        bench_root
        / "hf_home"
        / "hub"
        / "models--efwkjn--cohere-asr-ja"
        / "snapshots"
        / COHERE_ASR_JA_REVISION,
        bench_root / "models" / "cohere_transcribe_03_2026_modelscope",
    )


class _CohereAsrServer:
    """Keep the pinned Cohere model loaded in its Transformers 5 runtime."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._responses: queue.Queue[str | None] | None = None
        self._runtime_key: tuple[str, str, str, str] | None = None
        self._request_id = 0
        self._successful_audio_seconds = 0.0
        self._successful_inference_seconds = 0.0

    def _stop_locked(self) -> None:
        process = self._process
        self._process = None
        self._responses = None
        self._runtime_key = None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def _start_locked(
        self,
        runtime_python: Path,
        model_path: Path,
        processor_path: Path,
        device: str,
    ) -> None:
        runtime_key = (
            str(runtime_python.resolve()),
            str(model_path.resolve()),
            str(processor_path.resolve()),
            device,
        )
        if self._process is not None and self._runtime_key == runtime_key:
            if self._process.poll() is None:
                return
            self._stop_locked()
        else:
            self._stop_locked()

        worker_path = Path(__file__).resolve().parents[2] / "scripts" / "cohere_asr_worker.py"
        for required in (runtime_python, model_path / "config.json", processor_path / "processor_config.json", worker_path):
            if not required.is_file():
                raise FileNotFoundError(f"Cohere ASR runtime file is missing: {required}")
        command = [
            str(runtime_python),
            "-u",
            str(worker_path),
            "--server",
            "--model-dir",
            str(model_path),
            "--processor-dir",
            str(processor_path),
            "--device",
            device,
        ]
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        responses: queue.Queue[str | None] = queue.Queue()

        def read_stdout() -> None:
            assert process.stdout is not None
            try:
                for line in process.stdout:
                    responses.put(line)
            finally:
                responses.put(None)

        threading.Thread(target=read_stdout, name="cohere-asr-stdout", daemon=True).start()
        self._process = process
        self._responses = responses
        self._runtime_key = runtime_key
        try:
            line = responses.get(timeout=45.0)
        except queue.Empty as exc:
            self._stop_locked()
            raise TimeoutError("Cohere ASR model did not finish loading within 45 seconds") from exc
        if line is None:
            exit_code = process.poll()
            self._stop_locked()
            raise RuntimeError(f"Cohere ASR worker exited during model load (exit_code={exit_code})")
        try:
            ready = json.loads(line)
        except json.JSONDecodeError as exc:
            self._stop_locked()
            raise RuntimeError(f"Invalid Cohere ASR startup response: {line[:300]!r}") from exc
        if ready.get("event") != "READY" or not ready.get("ok"):
            message = str(ready.get("error") or ready)
            self._stop_locked()
            raise RuntimeError(f"Cohere ASR worker failed to load: {message}")
        print(
            f"ASR_MODEL_READY model=cohere_asr:ja revision={COHERE_ASR_JA_REVISION} "
            f"device={ready.get('device')} load_seconds={float(ready.get('load_seconds') or 0):.3f}",
            flush=True,
        )

    def _read_response_locked(self, timeout_seconds: float) -> dict[str, Any]:
        if self._responses is None or self._process is None:
            raise RuntimeError("Cohere ASR worker is not running")
        try:
            line = self._responses.get(timeout=timeout_seconds)
        except queue.Empty as exc:
            raise TimeoutError(f"Cohere ASR request exceeded {timeout_seconds:.3f} seconds") from exc
        if line is None:
            exit_code = self._process.poll()
            raise RuntimeError(f"Cohere ASR worker exited unexpectedly (exit_code={exit_code})")
        try:
            return json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid Cohere ASR worker response: {line[:300]!r}") from exc

    @staticmethod
    def _wav_duration_seconds(audio_path: Path) -> float:
        try:
            with wave.open(str(audio_path), "rb") as audio:
                return audio.getnframes() / max(1.0, float(audio.getframerate()))
        except (OSError, wave.Error):
            return 180.0

    def transcribe(
        self,
        audio_path: Path,
        *,
        language: str,
        runtime_python: Path,
        model_path: Path,
        processor_path: Path,
        device: str,
    ) -> dict[str, Any]:
        audio_seconds = self._wav_duration_seconds(audio_path)
        with self._lock:
            if self._successful_audio_seconds > 0:
                rtf = self._successful_inference_seconds / self._successful_audio_seconds
                baseline_samples = 1
            else:
                rtf = COHERE_ASR_JA_CUDA_REFERENCE_RTF
                baseline_samples = 31
            expected_seconds = max(0.0, audio_seconds * rtf)
            timeout_seconds = max(15.0, expected_seconds * 2.0)
            print(
                f"ASR_ADAPTIVE_BUDGET model=cohere_asr:ja revision={COHERE_ASR_JA_REVISION} device={device} source={audio_path.name} "
                f"audio_seconds={audio_seconds:.3f} baseline_samples={baseline_samples} "
                f"rtf={rtf:.6f} expected_seconds={expected_seconds:.3f} "
                f"timeout_seconds={timeout_seconds:.3f} retry_limit=1",
                flush=True,
            )
            last_timeout: TimeoutError | None = None
            for attempt in range(2):
                self._start_locked(runtime_python, model_path, processor_path, device)
                self._request_id += 1
                request_id = self._request_id
                request = {
                    "id": request_id,
                    "audio_path": str(audio_path.resolve()),
                    "language": language,
                }
                assert self._process is not None and self._process.stdin is not None
                self._process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
                self._process.stdin.flush()
                started = time.monotonic()
                try:
                    response = self._read_response_locked(timeout_seconds)
                except TimeoutError as exc:
                    last_timeout = exc
                    elapsed = time.monotonic() - started
                    self._stop_locked()
                    will_retry = attempt == 0
                    print(
                        f"ASR_ADAPTIVE_TIMEOUT model=cohere_asr:ja revision={COHERE_ASR_JA_REVISION} device={device} source={audio_path.name} "
                        f"attempt={attempt + 1} elapsed_seconds={elapsed:.3f} "
                        f"expected_seconds={expected_seconds:.3f} timeout_seconds={timeout_seconds:.3f} "
                        f"retry={int(will_retry)}",
                        flush=True,
                    )
                    if will_retry:
                        continue
                    raise TimeoutError(
                        f"Cohere ASR exceeded its per-sample 2x adaptive budget twice; "
                        f"audio_seconds={audio_seconds:.3f} expected_seconds={expected_seconds:.3f} "
                        f"timeout_seconds={timeout_seconds:.3f}"
                    ) from exc
                if response.get("id") != request_id:
                    self._stop_locked()
                    raise RuntimeError("Cohere ASR worker returned a response for a different request")
                if not response.get("ok"):
                    raise RuntimeError(str(response.get("error") or "Cohere ASR inference failed"))
                result = dict(response.get("result") or {})
                inference_seconds = float(result.get("inference_seconds") or 0.0)
                # Timed-out samples completed only after a retry are stability
                # evidence, not clean throughput baselines for later budgets.
                if attempt == 0:
                    self._successful_audio_seconds += audio_seconds
                    self._successful_inference_seconds += inference_seconds
                result["adaptive_timeout"] = {
                    "audio_seconds": round(audio_seconds, 3),
                    "expected_seconds": round(expected_seconds, 3),
                    "timeout_seconds": round(timeout_seconds, 3),
                    "retry_count": attempt,
                    "baseline_samples": baseline_samples,
                    "rtf": round(rtf, 6),
                }
                print(
                    f"ASR_ADAPTIVE_RESULT model=cohere_asr:ja revision={COHERE_ASR_JA_REVISION} device={device} source={audio_path.name} "
                    f"status=transcript inference_seconds={inference_seconds:.3f} retry_count={attempt}",
                    flush=True,
                )
                return result
            raise last_timeout or TimeoutError("Cohere ASR ended without an inference result")

    def close(self) -> None:
        with self._lock:
            self._stop_locked()


_COHERE_ASR_SERVER = _CohereAsrServer()
atexit.register(_COHERE_ASR_SERVER.close)


WHISPER_JA_760M_REVISION = "00daeaf3b79a85c5c52474147cc80b4370deae7f"
WHISPER_JA_760M_CUDA_REFERENCE_RTF = 108.509 / 4069.15
WHISPER_JA_760M_CUDA_TIMEOUT_FACTOR = 4.5


def _whisper_ja_760m_cuda_timeout_budget(
    audio_seconds: float,
    measured_rtf: float | None = None,
) -> dict[str, float]:
    """Build a conservative CUDA deadline without changing retry behavior.

    A single unusually fast clip must not shrink the deadline below the
    calibrated host rate. The headroom absorbs per-clip variation and GPU
    contention with Resolve rendering; it is a task deadline, not a delay
    before retrying.
    """
    rtf = max(
        WHISPER_JA_760M_CUDA_REFERENCE_RTF,
        float(measured_rtf or 0.0),
    )
    expected_seconds = max(0.0, float(audio_seconds)) * rtf
    timeout_seconds = max(15.0, expected_seconds * WHISPER_JA_760M_CUDA_TIMEOUT_FACTOR)
    return {
        "rtf": rtf,
        "expected_seconds": expected_seconds,
        "timeout_seconds": timeout_seconds,
    }


def _default_whisper_ja_760m_paths() -> tuple[Path, Path]:
    repo_root = Path(__file__).resolve().parents[2]
    bench_root = repo_root.parent / "asr_candidate_bench"
    return (
        bench_root / "venv" / "Scripts" / "python.exe",
        bench_root
        / "hf_home"
        / "hub"
        / "models--efwkjn--whisper-ja-760M"
        / "snapshots"
        / WHISPER_JA_760M_REVISION,
    )


class _WhisperJa760mServer:
    """Keep the pinned Transformers Whisper-JA model loaded for the CUDA lane."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._responses: queue.Queue[str | None] | None = None
        self._runtime_key: tuple[str, str, str] | None = None
        self._request_id = 0
        self._successful_audio_seconds = 0.0
        self._successful_inference_seconds = 0.0

    def _stop_locked(self) -> None:
        process, self._process = self._process, None
        self._responses = None
        self._runtime_key = None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def _start_locked(
        self, runtime_python: Path, model_path: Path, device: str
    ) -> dict[str, float | None]:
        runtime_key = (str(runtime_python.resolve()), str(model_path.resolve()), device)
        if self._process is not None and self._runtime_key == runtime_key:
            if self._process.poll() is None:
                return {"model_load_seconds": 0.0, "startup_seconds": 0.0}
            self._stop_locked()
        else:
            self._stop_locked()

        worker_path = Path(__file__).resolve().parents[2] / "scripts" / "whisper_ja_760m_worker.py"
        for required in (runtime_python, model_path / "config.json", model_path / "model.safetensors", worker_path):
            if not required.is_file():
                raise FileNotFoundError(f"Whisper-JA 760M runtime file is missing: {required}")
        env = os.environ.copy()
        env.update(
            {
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "PYTHONNOUSERSITE": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                "PYTHONUNBUFFERED": "1",
            }
        )
        startup_started = time.monotonic()
        process = subprocess.Popen(
            [
                str(runtime_python),
                "-u",
                str(worker_path),
                "--server",
                "--model-dir",
                str(model_path),
                "--device",
                device,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        responses: queue.Queue[str | None] = queue.Queue()

        def read_stdout() -> None:
            assert process.stdout is not None
            try:
                for line in process.stdout:
                    responses.put(line)
            finally:
                responses.put(None)

        threading.Thread(target=read_stdout, name="whisper-ja-760m-stdout", daemon=True).start()
        self._process = process
        self._responses = responses
        self._runtime_key = runtime_key
        try:
            line = responses.get(timeout=60.0)
        except queue.Empty as exc:
            self._stop_locked()
            raise TimeoutError("Whisper-JA 760M model did not load within 60 seconds") from exc
        if line is None:
            exit_code = process.poll()
            self._stop_locked()
            raise RuntimeError(f"Whisper-JA 760M worker exited during model load (exit_code={exit_code})")
        try:
            ready = json.loads(line)
        except json.JSONDecodeError as exc:
            self._stop_locked()
            raise RuntimeError(f"Invalid Whisper-JA 760M startup response: {line[:300]!r}") from exc
        if ready.get("event") != "READY" or not ready.get("ok"):
            message = str(ready.get("error") or ready)
            self._stop_locked()
            raise RuntimeError(f"Whisper-JA 760M worker failed to load: {message}")
        if str(ready.get("revision") or "") != WHISPER_JA_760M_REVISION:
            self._stop_locked()
            raise RuntimeError("Whisper-JA 760M worker loaded an unexpected model revision")
        load_seconds = ready.get("load_seconds")
        load_detail = f"model_load_seconds={float(load_seconds):.3f}" if load_seconds is not None else "model_load_seconds=unknown"
        startup_seconds = time.monotonic() - startup_started
        print(
            f"ASR_MODEL_READY model=whisper_transformers:ja_760m revision={WHISPER_JA_760M_REVISION} "
            f"device={ready.get('device')} {load_detail} startup_seconds={startup_seconds:.3f}",
            flush=True,
        )
        try:
            measured_model_load = float(load_seconds) if load_seconds is not None else None
        except (TypeError, ValueError):
            measured_model_load = None
        return {
            "model_load_seconds": measured_model_load,
            "startup_seconds": startup_seconds,
        }

    def _read_response_locked(self, timeout_seconds: float) -> dict[str, Any]:
        if self._responses is None or self._process is None:
            raise RuntimeError("Whisper-JA 760M worker is not running")
        try:
            line = self._responses.get(timeout=timeout_seconds)
        except queue.Empty as exc:
            raise TimeoutError(f"Whisper-JA 760M request exceeded {timeout_seconds:.3f} seconds") from exc
        if line is None:
            exit_code = self._process.poll()
            raise RuntimeError(f"Whisper-JA 760M worker exited unexpectedly (exit_code={exit_code})")
        try:
            return json.loads(line)
        except json.JSONDecodeError as exc:
            context_start = max(0, exc.pos - 80)
            context_end = min(len(line), exc.pos + 80)
            raise RuntimeError(
                "Invalid Whisper-JA 760M worker response "
                f"(reason={exc.msg!r}, position={exc.pos}, line_length={len(line)}, "
                f"char_code=U+{ord(line[exc.pos]):04X}, "
                f"context={ascii(line[context_start:context_end])})"
            ) from exc

    @staticmethod
    def _wav_duration_seconds(audio_path: Path) -> float:
        try:
            with wave.open(str(audio_path), "rb") as audio:
                return audio.getnframes() / max(1.0, float(audio.getframerate()))
        except (OSError, wave.Error):
            return 180.0

    def transcribe(
        self,
        audio_path: Path,
        *,
        language: str,
        runtime_python: Path,
        model_path: Path,
        device: str,
    ) -> dict[str, Any]:
        audio_seconds = self._wav_duration_seconds(audio_path)
        with self._lock:
            if self._successful_audio_seconds > 0:
                measured_rtf = self._successful_inference_seconds / self._successful_audio_seconds
                baseline_samples = 1
            else:
                measured_rtf = None
                baseline_samples = 31
            budget = _whisper_ja_760m_cuda_timeout_budget(audio_seconds, measured_rtf)
            rtf = budget["rtf"]
            expected_seconds = budget["expected_seconds"]
            timeout_seconds = budget["timeout_seconds"]
            print(
                f"ASR_ADAPTIVE_BUDGET model=whisper_transformers:ja_760m revision={WHISPER_JA_760M_REVISION} "
                f"device={device} source={audio_path.name} audio_seconds={audio_seconds:.3f} "
                f"baseline_samples={baseline_samples} rtf={rtf:.6f} expected_seconds={expected_seconds:.3f} "
                f"timeout_seconds={timeout_seconds:.3f} timeout_factor={WHISPER_JA_760M_CUDA_TIMEOUT_FACTOR:.1f} retry_limit=1",
                flush=True,
            )
            startup_timings = {"model_load_seconds": 0.0, "startup_seconds": 0.0}

            def add_startup_timing(timing: dict[str, float | None]) -> None:
                load_value = timing.get("model_load_seconds")
                if load_value is not None:
                    previous_load = startup_timings["model_load_seconds"]
                    startup_timings["model_load_seconds"] = float(previous_load or 0.0) + float(load_value)
                startup_timings["startup_seconds"] = float(startup_timings["startup_seconds"] or 0.0) + float(
                    timing.get("startup_seconds") or 0.0
                )

            add_startup_timing(self._start_locked(runtime_python, model_path, device))
            for attempt in range(2):
                if attempt:
                    add_startup_timing(self._start_locked(runtime_python, model_path, device))
                self._request_id += 1
                request_id = self._request_id
                assert self._process is not None and self._process.stdin is not None
                self._process.stdin.write(
                    json.dumps(
                        {"id": request_id, "audio_path": str(audio_path.resolve()), "language": language},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                self._process.stdin.flush()
                started = time.monotonic()
                try:
                    response = self._read_response_locked(timeout_seconds)
                except TimeoutError as exc:
                    elapsed = time.monotonic() - started
                    self._stop_locked()
                    will_retry = attempt == 0
                    print(
                        f"ASR_ADAPTIVE_TIMEOUT model=whisper_transformers:ja_760m revision={WHISPER_JA_760M_REVISION} "
                        f"device={device} source={audio_path.name} attempt={attempt + 1} "
                        f"elapsed_seconds={elapsed:.3f} timeout_seconds={timeout_seconds:.3f} retry={int(will_retry)}",
                        flush=True,
                    )
                    if will_retry:
                        continue
                    raise TimeoutError(
                        f"Whisper-JA 760M exceeded its per-sample 3x conservative budget twice; "
                        f"audio_seconds={audio_seconds:.3f} expected_seconds={expected_seconds:.3f} "
                        f"timeout_seconds={timeout_seconds:.3f}"
                    ) from exc
                if response.get("id") != request_id:
                    worker_pid = self._process.pid if self._process else None
                    self._stop_locked()
                    raise RuntimeError(
                        "Whisper-JA 760M worker returned a response for a different request "
                        f"(expected_id={request_id!r}, received_id={response.get('id')!r}, "
                        f"worker_pid={worker_pid!r})"
                    )
                if not response.get("ok"):
                    raise RuntimeError(str(response.get("error") or "Whisper-JA 760M inference failed"))
                result = dict(response.get("result") or {})
                if str(result.get("revision") or "") != WHISPER_JA_760M_REVISION:
                    self._stop_locked()
                    raise RuntimeError("Whisper-JA 760M result revision does not match the selected weights")
                inference_seconds = float(result.get("inference_seconds") or 0.0)
                if attempt == 0 and inference_seconds > 0:
                    self._successful_audio_seconds += audio_seconds
                    self._successful_inference_seconds += inference_seconds
                result["adaptive_timeout"] = {
                    "audio_seconds": round(audio_seconds, 3),
                    "expected_seconds": round(expected_seconds, 3),
                    "timeout_seconds": round(timeout_seconds, 3),
                    "retry_count": attempt,
                    "baseline_samples": baseline_samples,
                    "rtf": round(rtf, 6),
                }
                result["attempted_inference_seconds"] = round(inference_seconds, 4)
                result["model_load_seconds"] = (
                    round(float(startup_timings["model_load_seconds"]), 4)
                    if startup_timings["model_load_seconds"] is not None
                    else None
                )
                result["startup_seconds"] = round(float(startup_timings["startup_seconds"] or 0.0), 4)
                print(
                    f"ASR_ADAPTIVE_RESULT model=whisper_transformers:ja_760m revision={WHISPER_JA_760M_REVISION} "
                    f"device={device} source={audio_path.name} inference_seconds={inference_seconds:.3f} retry_count={attempt}",
                    flush=True,
                )
                return result
            raise RuntimeError("Whisper-JA 760M retry loop ended without a result")

    def close(self) -> None:
        with self._lock:
            self._stop_locked()


_WHISPER_JA_760M_SERVER = _WhisperJa760mServer()
atexit.register(_WHISPER_JA_760M_SERVER.close)


MOSS_TRANSCRIPTION_RETRY_LIMIT = 1
MOSS_TRANSCRIPTION_RETRY_DELAY_SECONDS = 2.0
MOSS_TIMEOUT_RETRY_LIMIT = 2
MOSS_CUDA_OOM_RETRY_LIMIT = 2
MOSS_CUDA_OOM_MIN_MAX_NEW_TOKENS = 4096


def _transcribe_moss_wsl_unlocked(
    segment_wav: str,
    model_size: str,
    language: str,
    model_root: str | None,
    max_new_tokens: int = 0,
    timeout_multiplier: float = 2.0,
) -> dict:
    if os.name != "nt":
        raise RuntimeError("The MOSS local runtime is configured for Windows through WSL2; Mac runs use the distributed Metal worker.")
    model_files = {"q4mix-v2": "moss-transcribe-base-q4mix-v2.gguf"}
    if model_size not in model_files:
        raise ValueError(f"Unsupported MOSS model: {model_size}")
    root = Path(model_root or r"D:\music_id_models").resolve()
    model_path = root / model_files[model_size]
    repo_root = Path(__file__).resolve().parents[2]
    library_path = repo_root / ".runtime" / "moss" / "wsl-cuda" / "lib" / "libmoss_td.so"
    worker_path = repo_root / "scripts" / "moss_capi_worker.py"
    for required in (model_path, library_path, worker_path, Path(segment_wav)):
        if not required.is_file():
            raise FileNotFoundError(f"MOSS runtime file is missing: {required}")
    audio_path = Path(segment_wav).resolve()
    try:
        with wave.open(str(segment_wav), "rb") as audio:
            audio_seconds = audio.getnframes() / max(1.0, float(audio.getframerate()))
    except (OSError, wave.Error):
        audio_seconds = 180.0
    budget = _MOSS_WSL_SERVER.adaptive_timeout(audio_seconds, multiplier=timeout_multiplier)
    timeout = float(budget["timeout_seconds"])
    print(
        f"ASR_ADAPTIVE_BUDGET model=moss:q4mix-v2 device=wsl2-cuda source={audio_path.name} "
        f"audio_seconds={audio_seconds:.3f} baseline_samples={budget['baseline_samples']} "
        f"rtf={float(budget['rtf']):.6f} expected_seconds={float(budget['expected_seconds']):.3f} "
        f"timeout_seconds={timeout:.3f} timeout_retry_limit={MOSS_TIMEOUT_RETRY_LIMIT} "
        f"runtime_retry_limit={MOSS_TRANSCRIPTION_RETRY_LIMIT} "
        f"cuda_oom_retry_limit={MOSS_CUDA_OOM_RETRY_LIMIT} "
        f"cuda_oom_min_max_new_tokens={MOSS_CUDA_OOM_MIN_MAX_NEW_TOKENS}",
        flush=True,
    )
    timeout_retry_count = 0
    runtime_retry_count = 0
    completed_inference_seconds = 0.0
    timed_out_seconds = 0.0
    result: dict[str, Any] | None = None
    diagnostic_attempts: list[dict[str, Any]] = []
    active_max_new_tokens = int(max_new_tokens)
    active_timeout = timeout
    attempt_number = 0
    generic_runtime_retry_count = 0
    cuda_oom_retry_count = 0
    while True:
        attempt_number += 1
        attempt_elapsed = 0.0
        attempt_started = time.monotonic()
        remaining = active_timeout
        try:
            result = _MOSS_WSL_SERVER.request(
                audio_path,
                language,
                model_path=model_path,
                library_path=library_path,
                worker_path=worker_path,
                timeout=remaining,
                max_new_tokens=active_max_new_tokens,
            )
            request_elapsed = float(result.pop("_request_inference_seconds", 0.0))
            attempt_elapsed += request_elapsed
            remaining = timeout - attempt_elapsed
            diagnostic_attempts = [{"language": language, **result}]
            segments = result.get("segments")
            if (
                isinstance(segments, list)
                and segments
                and not result.get("text")
                and all(isinstance(segment, dict) and segment.get("kind") == "acoustic_event" for segment in segments)
            ):
                result["acoustic_event_only"] = True
                result["acoustic_event_marker_count"] = len(segments)
                result["segments"] = []
                print(
                    f"ASR_ACOUSTIC_EVENTS_ONLY source={audio_path.name} "
                    f"markers={result['acoustic_event_marker_count']} language={language}",
                    flush=True,
                )
            elif (
                isinstance(segments, list)
                and segments
                and not result.get("text")
                and any(isinstance(segment, dict) and segment.get("kind") == "empty_transcription" for segment in segments)
                and all(
                    isinstance(segment, dict)
                    and segment.get("kind") in {"acoustic_event", "empty_transcription"}
                    for segment in segments
                )
            ):
                result["empty_transcription_only"] = True
                result["empty_transcription_marker_count"] = sum(
                    1 for segment in segments if segment.get("kind") == "empty_transcription"
                )
                result["segments"] = []
                print(
                    f"ASR_EMPTY_TRANSCRIPTION_MARKERS_ONLY source={audio_path.name} "
                    f"markers={result['empty_transcription_marker_count']} language={language}",
                    flush=True,
                )
            elif (not result.get("text") or not result.get("segments")) and str(language).strip().lower() != "auto":
                if remaining <= 0:
                    raise TimeoutError(f"MOSS adaptive sample budget exhausted after {attempt_elapsed:.1f}s")
                print(
                    f"ASR_LANGUAGE_AUTO_REVIEW source={audio_path.name} reason=no_timestamped_segments",
                    flush=True,
                )
                result = _MOSS_WSL_SERVER.request(
                    audio_path,
                    "auto",
                    model_path=model_path,
                    library_path=library_path,
                    worker_path=worker_path,
                    timeout=remaining,
                    max_new_tokens=active_max_new_tokens,
                )
                attempt_elapsed += float(result.pop("_request_inference_seconds", 0.0))
                diagnostic_attempts.append({"language": "auto", **result})
            completed_inference_seconds = attempt_elapsed
            break
        except TimeoutError as exc:
            attempt_elapsed = max(attempt_elapsed, time.monotonic() - attempt_started)
            timed_out_seconds += attempt_elapsed
            will_retry = timeout_retry_count < MOSS_TIMEOUT_RETRY_LIMIT
            retry_timeout = active_timeout * 2 if will_retry else active_timeout
            print(
                f"ASR_ADAPTIVE_TIMEOUT model=moss:q4mix-v2 device=wsl2-cuda source={audio_path.name} "
                f"attempt={attempt_number} elapsed_seconds={attempt_elapsed:.3f} "
                f"expected_seconds={budget['expected_seconds']:.3f} timeout_seconds={active_timeout:.3f} "
                f"retry={int(will_retry)} retry_timeout_seconds={retry_timeout:.3f} reason={type(exc).__name__}",
                flush=True,
            )
            _MOSS_WSL_SERVER.reset_after_failure()
            if will_retry:
                timeout_retry_count += 1
                active_timeout = retry_timeout
                time.sleep(MOSS_TRANSCRIPTION_RETRY_DELAY_SECONDS * timeout_retry_count)
                continue
            print(
                f"ASR_ADAPTIVE_RESULT model=moss:q4mix-v2 device=wsl2-cuda source={audio_path.name} "
                f"status=terminal_timeout retry_count={timeout_retry_count + runtime_retry_count} "
                f"attempted_seconds={timed_out_seconds:.3f} baseline_samples={budget['baseline_samples']}",
                flush=True,
            )
            raise TimeoutError(
                f"MOSS sample exceeded adaptive timeout; attempts={attempt_number} audio_seconds={audio_seconds:.3f} "
                f"last_timeout_seconds={active_timeout:.3f} base_timeout_seconds={timeout:.3f} "
                f"attempted_seconds={timed_out_seconds:.3f} "
                f"baseline_samples={budget['baseline_samples']}"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - native CUDA failures can be transient.
            attempt_elapsed = max(attempt_elapsed, time.monotonic() - attempt_started)
            detail = " ".join(str(exc).split())
            if len(detail) > 10000:
                detail = f"{detail[:200]} ... {detail[-9700:]}"
            is_cuda_oom = "out of memory" in str(exc).casefold() and any(
                marker in str(exc).casefold() for marker in ("cuda", "ggml", "cublas")
            )
            retry_max_new_tokens = active_max_new_tokens
            if is_cuda_oom:
                retry_max_new_tokens = max(
                    MOSS_CUDA_OOM_MIN_MAX_NEW_TOKENS,
                    active_max_new_tokens // 2,
                )
                will_retry = (
                    cuda_oom_retry_count < MOSS_CUDA_OOM_RETRY_LIMIT
                    and active_max_new_tokens > MOSS_CUDA_OOM_MIN_MAX_NEW_TOKENS
                    and retry_max_new_tokens < active_max_new_tokens
                )
            else:
                will_retry = generic_runtime_retry_count < MOSS_TRANSCRIPTION_RETRY_LIMIT
            print(
                f"ASR_ADAPTIVE_RETRY model=moss:q4mix-v2 device=wsl2-cuda source={audio_path.name} "
                f"attempt={attempt_number} elapsed_seconds={attempt_elapsed:.3f} "
                f"retry={int(will_retry)} reason={'CUDAOutOfMemory' if is_cuda_oom else type(exc).__name__} "
                f"retry_max_new_tokens={retry_max_new_tokens} error={detail}",
                flush=True,
            )
            _MOSS_WSL_SERVER.reset_after_failure()
            if will_retry:
                runtime_retry_count += 1
                if is_cuda_oom:
                    cuda_oom_retry_count += 1
                    active_max_new_tokens = retry_max_new_tokens
                else:
                    generic_runtime_retry_count += 1
                time.sleep(MOSS_TRANSCRIPTION_RETRY_DELAY_SECONDS * runtime_retry_count)
                continue
            print(
                f"ASR_ADAPTIVE_RESULT model=moss:q4mix-v2 device=wsl2-cuda source={audio_path.name} "
                f"status=terminal_error retry_count={timeout_retry_count + runtime_retry_count} "
                f"cuda_oom_retry_count={cuda_oom_retry_count} max_new_tokens={active_max_new_tokens}",
                flush=True,
            )
            raise RuntimeError(
                f"MOSS inference failed after {attempt_number} attempts: {type(exc).__name__}: {exc}"
            ) from exc
    if result is None:
        raise RuntimeError("MOSS adaptive-timeout loop ended without a result")
    result["max_new_tokens"] = active_max_new_tokens
    if timeout_retry_count == 0:
        _MOSS_WSL_SERVER.record_completed_sample(audio_seconds, completed_inference_seconds)
    result["inference_seconds"] = round(completed_inference_seconds, 4)
    result["adaptive_timeout"] = {
        **budget,
        "timeout_retry_count": timeout_retry_count,
        "effective_timeout_seconds": active_timeout,
        "runtime_retry_count": runtime_retry_count,
        "cuda_oom_retry_count": cuda_oom_retry_count,
        "effective_max_new_tokens": active_max_new_tokens,
        "inference_seconds": round(completed_inference_seconds, 4),
    }
    print(
        f"ASR_ADAPTIVE_RESULT model=moss:q4mix-v2 device=wsl2-cuda source={audio_path.name} "
        f"status={'acoustic_event_only' if result.get('acoustic_event_only') else 'empty_transcription_only' if result.get('empty_transcription_only') else 'timestamped_transcript' if result.get('text') and result.get('segments') else 'no_timestamped_transcript'} "
        f"inference_seconds={completed_inference_seconds:.3f} retry_count={timeout_retry_count + runtime_retry_count} "
        f"max_new_tokens={active_max_new_tokens}",
        flush=True,
    )
    if not result.get("text") or not result.get("segments"):
        if result.get("acoustic_event_only") or result.get("empty_transcription_only"):
            diagnostic_error = (
                "MOSS returned only speakerless acoustic-event annotations"
                if result.get("acoustic_event_only")
                else "MOSS returned speaker timestamps without transcription text"
            )
            diagnostic = write_transcript_diagnostic(
                audio_path.parent,
                audio_path.stem,
                source_name=audio_path.name,
                model="moss:q4mix-v2",
                attempts=diagnostic_attempts,
                error=diagnostic_error,
            )
            result["diagnostic_path"] = str(audio_path.parent / diagnostic["diagnostic_path"])
            result["diagnostic_sha256"] = diagnostic["diagnostic_sha256"]
            result.update({"engine": "moss", "model_size": model_size, "device": "wsl2-cuda"})
            return result
        error_message = "MOSS returned no timestamped transcription segments after one language=auto review"
        diagnostic = write_transcript_diagnostic(
            audio_path.parent,
            audio_path.stem,
            source_name=audio_path.name,
            model="moss:q4mix-v2",
            attempts=diagnostic_attempts,
            error=error_message,
            )
        raise RuntimeError(
            f"{error_message}; raw_output_present={str(diagnostic['raw_output_present']).lower()} "
            f"raw_output_characters={diagnostic['raw_output_characters']} "
            f"parsed_segments={diagnostic['parsed_segment_count']} "
            f"diagnostic={audio_path.parent / diagnostic['diagnostic_path']}"
        )
    if len(diagnostic_attempts) > 1:
        result["language_review"] = "auto_after_empty_output"
    result.update({"engine": "moss", "model_size": model_size, "device": "wsl2-cuda"})
    return result


def _transcribe_moss_wsl(
    segment_wav: str,
    model_size: str,
    language: str,
    model_root: str | None,
    max_new_tokens: int = 0,
    timeout_multiplier: float = 2.0,
) -> dict:
    # The shared WSL model accepts only one request at a time. Keep adaptive budget
    # selection and history update inside the same serialized sample transaction.
    with _MOSS_WSL_SERVER._adaptive_sample_lock:
        return _transcribe_moss_wsl_unlocked(
            segment_wav,
            model_size,
            language,
            model_root,
            max_new_tokens=max_new_tokens,
            timeout_multiplier=timeout_multiplier,
        )


def transcribe_ja(
    segment_wav: str,
    engine: str = "faster_whisper",
    model_size: str = "medium",
    language: str = "ja",
    device: str = "auto",
    model_root: str | None = None,
    num_workers: int = 1,
    cohere_runtime_python: str | None = None,
    cohere_model_path: str | None = None,
    cohere_processor_path: str | None = None,
    whisper_runtime_python: str | None = None,
    whisper_model_path: str | None = None,
    max_new_tokens: int = 0,
    timeout_multiplier: float = 2.0,
) -> dict:
    if engine == "whisper_transformers":
        if model_size not in {"ja_760m", "760m", WHISPER_JA_760M_REVISION}:
            raise ValueError(f"Unsupported Whisper-JA 760M model selector: {model_size}")
        default_python, default_model = _default_whisper_ja_760m_paths()
        runtime_python = Path(
            whisper_runtime_python
            or os.environ.get("SONG_ASR_WHISPER_JA_760M_PYTHON")
            or default_python
        )
        model_path = Path(
            whisper_model_path
            or os.environ.get("SONG_ASR_WHISPER_JA_760M_MODEL")
            or default_model
        )
        run_device = "cuda" if device == "auto" else device
        if run_device not in {"cuda", "cpu"}:
            raise ValueError(f"Unsupported Windows Whisper-JA 760M device: {run_device}")
        result = _WHISPER_JA_760M_SERVER.transcribe(
            Path(segment_wav),
            language=language,
            runtime_python=runtime_python,
            model_path=model_path,
            device=run_device,
        )
        result["engine"] = "whisper_transformers"
        result["model_size"] = "ja_760m"
        return result
    if engine == "cohere_asr":
        if os.name != "nt":
            raise RuntimeError("Cohere-ASR-JA local inference is configured for Windows CUDA; Mac uses the distributed MPS worker.")
        if model_size not in {"ja", COHERE_ASR_JA_REVISION}:
            raise ValueError(f"Unsupported Cohere-ASR-JA model selector: {model_size}")
        default_python, default_model, default_processor = _default_cohere_asr_paths()
        runtime_python = Path(
            cohere_runtime_python
            or os.environ.get("SONG_ASR_COHERE_PYTHON")
            or default_python
        )
        model_path = Path(
            cohere_model_path
            or os.environ.get("SONG_ASR_COHERE_MODEL")
            or default_model
        )
        processor_path = Path(
            cohere_processor_path
            or os.environ.get("SONG_ASR_COHERE_PROCESSOR")
            or default_processor
        )
        run_device = "cuda" if device == "auto" else device
        return _COHERE_ASR_SERVER.transcribe(
            Path(segment_wav),
            language=language,
            runtime_python=runtime_python,
            model_path=model_path,
            processor_path=processor_path,
            device=run_device,
        )
    if engine == "moss":
        return _transcribe_moss_wsl(
            segment_wav,
            model_size,
            language,
            model_root,
            max_new_tokens=max_new_tokens,
            timeout_multiplier=timeout_multiplier,
        )
    if engine != "faster_whisper":
        raise ValueError(f"Unsupported ASR engine: {engine}")
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError("faster-whisper is not installed") from exc

    if device == "cpu":
        device_candidates = [("cpu", "int8")]
    elif device == "cuda":
        device_candidates = [("cuda", "float16"), ("cpu", "int8")]
    else:
        device_candidates = [("cuda", "float16"), ("cpu", "int8")]
    errors = []
    for run_device, compute_type in device_candidates:
        try:
            model = _load_faster_whisper_model(
                model_size,
                run_device,
                compute_type,
                model_root,
                max(1, int(num_workers)),
            )
            result = _collect_segments(model, segment_wav, language)
            result["device"] = run_device
            return result
        except Exception as exc:
            errors.append(f"{run_device}/{compute_type}: {exc}")
            continue
    raise RuntimeError("ASR failed on all backends: " + " | ".join(errors))
