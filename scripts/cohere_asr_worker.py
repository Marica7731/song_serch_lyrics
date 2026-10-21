"""Pinned Cohere-ASR-JA worker for CUDA production and the Mac MPS lane."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import wave
from collections import deque
from pathlib import Path
from typing import Any, Callable


EVENT_PREFIX = "SONG_ASR_EVENT "
MODEL_REVISION = "8f1794e22b802731bdbf8ce53ff08f96a5af2bb4"
# Same-revision MPS baseline: 34.80 inference seconds for 1828.00 audio
# seconds across the earlier paired sample. Later tasks use this batch's
# successful first-attempt inference-time/audio ratio instead.
COHERE_ASR_JA_MPS_REFERENCE_RTF = 34.80 / 1828.00
ASR_SAMPLE_TIMEOUT_MULTIPLIER = 2.0
ASR_SAMPLE_TIMEOUT_FLOOR_SECONDS = 15.0
ASR_SAMPLE_RETRY_LIMIT = 1
ASR_WORKER_START_TIMEOUT_SECONDS = 120.0


def _load_runtime(model_dir: Path, processor_dir: Path, device: str):
    import numpy as np
    import soundfile as sf
    import torch
    from transformers import GenerationConfig
    from transformers.models.cohere_asr.configuration_cohere_asr import CohereAsrConfig
    from transformers.models.cohere_asr.modeling_cohere_asr import CohereAsrForConditionalGeneration
    from transformers.models.cohere_asr.processing_cohere_asr import CohereAsrProcessor

    CohereAsrForConditionalGeneration._keys_to_ignore_on_load_unexpected = set(
        CohereAsrForConditionalGeneration._keys_to_ignore_on_load_unexpected or []
    )
    if device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested but unavailable")
    if device == "mps" and not torch.backends.mps.is_available():
        raise RuntimeError("MPS requested but unavailable")
    if device not in {"cuda", "mps", "cpu"}:
        raise ValueError(f"Unsupported Cohere device: {device}")

    processor = CohereAsrProcessor.from_pretrained(str(processor_dir), local_files_only=True)
    config = CohereAsrConfig.from_pretrained(str(model_dir), local_files_only=True)
    load_started = time.perf_counter()
    load_kwargs: dict[str, Any] = {
        "config": config,
        "local_files_only": True,
    }
    if device == "cuda":
        load_kwargs["device_map"] = "auto"
    model = CohereAsrForConditionalGeneration.from_pretrained(str(model_dir), **load_kwargs)
    if device != "cuda":
        model.to(device)
    generation_config = GenerationConfig.from_pretrained(str(processor_dir), local_files_only=True)
    model.generation_config = generation_config
    model.config.decoder_start_token_id = generation_config.decoder_start_token_id
    model.eval()
    load_seconds = time.perf_counter() - load_started
    return model, processor, torch, np, sf, load_seconds


def _adaptive_timeout_budget(
    audio_seconds: float,
    history_audio_seconds: float,
    history_inference_seconds: float,
    history_samples: int,
) -> dict[str, Any]:
    if history_audio_seconds > 0:
        rtf = max(0.0, history_inference_seconds) / history_audio_seconds
        baseline_samples = max(1, int(history_samples))
        source = "same_run_successful_first_attempts"
    else:
        rtf = COHERE_ASR_JA_MPS_REFERENCE_RTF
        baseline_samples = 8
        source = "same_revision_mps_reference"
    expected_seconds = max(0.0, float(audio_seconds) * rtf)
    timeout_seconds = max(
        ASR_SAMPLE_TIMEOUT_FLOOR_SECONDS,
        expected_seconds * ASR_SAMPLE_TIMEOUT_MULTIPLIER,
    )
    return {
        "audio_seconds": round(float(audio_seconds), 3),
        "baseline_samples": baseline_samples,
        "rtf": round(rtf, 6),
        "expected_seconds": round(expected_seconds, 3),
        "timeout_seconds": round(timeout_seconds, 3),
        "timeout_multiplier": ASR_SAMPLE_TIMEOUT_MULTIPLIER,
        "retry_limit": ASR_SAMPLE_RETRY_LIMIT,
        "source": source,
    }


def _transcribe(
    runtime,
    audio_path: Path,
    language: str,
    *,
    max_time_seconds: float | None = None,
) -> dict[str, Any]:
    model, processor, torch, np, sf, _load_seconds = runtime
    if not audio_path.is_file():
        raise FileNotFoundError(f"Cohere ASR input file is missing: {audio_path}")
    audio, sample_rate = sf.read(str(audio_path), dtype="float32", always_2d=False)
    if getattr(audio, "ndim", 1) > 1:
        audio = np.mean(audio, axis=1)
    if sample_rate <= 0 or len(audio) == 0:
        raise ValueError(f"Cohere ASR input contains no samples: {audio_path}")
    requested_language = str(language or "ja").strip().lower()
    processor_language = "ja" if requested_language == "auto" else requested_language
    started = time.perf_counter()
    inputs = processor(audio=audio, sampling_rate=sample_rate, return_tensors="pt", language=processor_language)
    inputs = inputs.to(model.device, dtype=model.dtype)
    chunk_index = inputs.get("audio_chunk_index")
    generation_started = time.perf_counter()
    generation_budget = None
    if max_time_seconds is not None:
        generation_budget = max(0.0, float(max_time_seconds) - (generation_started - started))
    outputs = None
    if generation_budget is None or generation_budget > 0:
        generate_kwargs: dict[str, Any] = {"max_new_tokens": 512}
        if generation_budget is not None:
            generate_kwargs["max_time"] = generation_budget
        with torch.inference_mode():
            outputs = model.generate(**inputs, **generate_kwargs)
    if model.device.type == "cuda":
        torch.cuda.synchronize()
    elif model.device.type == "mps":
        torch.mps.synchronize()
    generation_seconds = time.perf_counter() - generation_started
    budget_exceeded = generation_budget is not None and (
        generation_budget <= 0 or generation_seconds >= generation_budget
    )
    if budget_exceeded:
        return {
            "text": "",
            "segments": [],
            "confidence": 0.0,
            "language": processor_language,
            "device": str(model.device),
            "engine": "cohere_asr",
            "model_size": "ja",
            "model_revision": MODEL_REVISION,
            "native_timestamps": False,
            "timestamp_method": "no_native_timestamps",
            "inference_seconds": round(time.perf_counter() - started, 4),
            "generation_seconds": round(generation_seconds, 4),
            "budget_exceeded": True,
        }
    decode_kwargs: dict[str, Any] = {"skip_special_tokens": True, "language": processor_language}
    if chunk_index is not None:
        decode_kwargs["audio_chunk_index"] = chunk_index
    decoded = processor.decode(outputs, **decode_kwargs)
    text = decoded[0] if isinstance(decoded, (list, tuple)) and decoded else str(decoded)
    return {
        "text": str(text).strip(),
        "segments": [],
        "confidence": 0.0,
        "language": processor_language,
        "device": str(model.device),
        "engine": "cohere_asr",
        "model_size": "ja",
        "model_revision": MODEL_REVISION,
        "native_timestamps": False,
        "timestamp_method": "no_native_timestamps",
        "inference_seconds": round(time.perf_counter() - started, 4),
        "generation_seconds": round(generation_seconds, 4),
        "budget_exceeded": False,
    }


class _SampleTimeout(TimeoutError):
    def __init__(self, message: str, elapsed_seconds: float):
        super().__init__(message)
        self.elapsed_seconds = max(0.0, float(elapsed_seconds))


class _MacAsrWorker:
    """Keep the model warm, but let the coordinator hard-stop a timed-out decode."""

    def __init__(self, model_dir: Path, processor_dir: Path, device: str):
        self.model_dir = model_dir
        self.processor_dir = processor_dir
        self.device = device
        self.process: subprocess.Popen[str] | None = None
        self.stdout_lines: queue.Queue[str | None] = queue.Queue()
        self.stderr_tail: deque[str] = deque(maxlen=30)
        self.request_id = 0
        self.total_load_seconds = 0.0
        self.fatal_error = ""

    @staticmethod
    def _pump_lines(stream, target: queue.Queue[str | None] | None) -> None:
        try:
            for line in iter(stream.readline, ""):
                if target is not None:
                    target.put(line.rstrip("\r\n"))
        finally:
            if target is not None:
                target.put(None)

    def start(self) -> float:
        if self.process is not None and self.process.poll() is None:
            return 0.0
        if self.fatal_error:
            raise RuntimeError(self.fatal_error)
        self.stdout_lines = queue.Queue()
        started = time.perf_counter()
        command = [
            sys.executable,
            "-u",
            str(Path(__file__).resolve()),
            "--server",
            "--model-dir",
            str(self.model_dir),
            "--processor-dir",
            str(self.processor_dir),
            "--device",
            self.device,
        ]
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception as exc:
            self.fatal_error = f"Could not start Mac Cohere ASR worker: {type(exc).__name__}: {exc}"
            raise RuntimeError(self.fatal_error) from exc
        assert self.process.stdout is not None and self.process.stderr is not None
        threading.Thread(
            target=self._pump_lines,
            args=(self.process.stdout, self.stdout_lines),
            daemon=True,
            name="cohere-mac-stdout",
        ).start()
        threading.Thread(
            target=self._pump_stderr,
            args=(self.process.stderr,),
            daemon=True,
            name="cohere-mac-stderr",
        ).start()
        try:
            ready_line = self.stdout_lines.get(timeout=ASR_WORKER_START_TIMEOUT_SECONDS)
            if ready_line is None:
                raise RuntimeError(self._exit_message("Mac Cohere ASR worker exited before READY"))
            ready = json.loads(ready_line)
            if not ready.get("ok") or ready.get("revision") != MODEL_REVISION:
                raise RuntimeError(f"Mac Cohere ASR worker readiness mismatch: {ready_line[:400]}")
            load_seconds = max(0.0, float(ready.get("load_seconds") or (time.perf_counter() - started)))
            self.total_load_seconds += load_seconds
            return load_seconds
        except queue.Empty as exc:
            self.stop()
            self.fatal_error = f"Mac Cohere ASR worker did not load within {ASR_WORKER_START_TIMEOUT_SECONDS:.0f}s"
            raise TimeoutError(self.fatal_error) from exc
        except Exception as exc:
            self.stop()
            self.fatal_error = f"Mac Cohere ASR worker startup failed: {type(exc).__name__}: {exc}"
            raise RuntimeError(self.fatal_error) from exc

    def _pump_stderr(self, stream) -> None:
        for line in iter(stream.readline, ""):
            self.stderr_tail.append(line.rstrip("\r\n"))

    def _exit_message(self, prefix: str) -> str:
        code = self.process.poll() if self.process is not None else None
        tail = " | ".join(list(self.stderr_tail)[-8:])
        return f"{prefix} (exit_code={code})" + (f"; stderr={tail}" if tail else "")

    def stop(self) -> None:
        process = self.process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        self.process = None

    def restart(self) -> float:
        self.stop()
        return self.start()

    def transcribe(self, audio_path: Path, language: str, timeout_seconds: float) -> dict[str, Any]:
        if self.fatal_error:
            raise RuntimeError(self.fatal_error)
        if self.process is None or self.process.poll() is not None:
            self.start()
        assert self.process is not None and self.process.stdin is not None
        self.request_id += 1
        request_id = self.request_id
        request = {
            "id": request_id,
            "audio_path": str(audio_path),
            "language": language,
            "max_time_seconds": timeout_seconds,
        }
        started = time.perf_counter()
        try:
            self.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
        except Exception as exc:
            self.stop()
            raise RuntimeError(f"Mac Cohere ASR request dispatch failed: {type(exc).__name__}: {exc}") from exc
        try:
            response_line = self.stdout_lines.get(timeout=max(0.1, timeout_seconds))
        except queue.Empty as exc:
            elapsed = time.perf_counter() - started
            self.stop()
            raise _SampleTimeout(
                f"Mac Cohere ASR request exceeded {timeout_seconds:.3f}s hard sample budget",
                elapsed,
            ) from exc
        elapsed = time.perf_counter() - started
        if response_line is None:
            message = self._exit_message("Mac Cohere ASR worker exited during inference")
            self.stop()
            raise RuntimeError(message)
        try:
            response = json.loads(response_line)
        except json.JSONDecodeError as exc:
            self.stop()
            raise RuntimeError(f"Invalid Mac Cohere ASR worker response: {response_line[:300]!r}") from exc
        if response.get("id") != request_id:
            self.stop()
            raise RuntimeError("Mac Cohere ASR worker response id did not match request")
        if not response.get("ok"):
            raise RuntimeError(str(response.get("error") or "Mac Cohere ASR inference failed"))
        result = dict(response.get("result") or {})
        if result.get("budget_exceeded"):
            raise _SampleTimeout(
                f"Mac Cohere ASR exceeded its {timeout_seconds:.3f}s generation budget",
                float(result.get("inference_seconds") or elapsed),
            )
        result["request_wall_seconds"] = round(elapsed, 4)
        return result


def _transcribe_with_adaptive_budget(
    worker: _MacAsrWorker,
    audio_path: Path,
    language: str,
    budget: dict[str, Any],
    *,
    on_timeout: Callable[[int, float, bool, float], None] | None = None,
) -> tuple[dict[str, Any] | None, int, float, str | None, list[dict[str, Any]]]:
    timeout_seconds = float(budget["timeout_seconds"])
    attempted_seconds = 0.0
    retry_count = 0
    attempts: list[dict[str, Any]] = []
    for attempt in range(ASR_SAMPLE_RETRY_LIMIT + 1):
        started = time.perf_counter()
        try:
            result = worker.transcribe(audio_path, language, timeout_seconds)
        except _SampleTimeout as exc:
            elapsed = exc.elapsed_seconds or (time.perf_counter() - started)
            attempted_seconds += elapsed
            will_retry = attempt < ASR_SAMPLE_RETRY_LIMIT
            attempts.append(
                {
                    "attempt": attempt + 1,
                    "status": "timeout",
                    "elapsed_seconds": round(elapsed, 4),
                    "retry_scheduled": will_retry,
                }
            )
            print(
                f"COHERE_ADAPTIVE_TIMEOUT model=cohere_asr:ja revision={MODEL_REVISION} "
                f"device=mps source={audio_path.name} attempt={attempt + 1} "
                f"elapsed_seconds={elapsed:.3f} expected_seconds={float(budget['expected_seconds']):.3f} "
                f"timeout_seconds={timeout_seconds:.3f} retry={int(will_retry)}",
                file=sys.stderr,
                flush=True,
            )
            if on_timeout is not None:
                on_timeout(attempt + 1, elapsed, will_retry, attempted_seconds)
            if not will_retry:
                message = (
                    "Cohere MPS exceeded its per-sample 2x adaptive budget twice; "
                    f"audio_seconds={float(budget['audio_seconds']):.3f} "
                    f"expected_seconds={float(budget['expected_seconds']):.3f} "
                    f"timeout_seconds={timeout_seconds:.3f}"
                )
                return None, retry_count, attempted_seconds, message, attempts
            try:
                worker.restart()
            except Exception as restart_exc:
                attempts[-1]["restart_error"] = f"{type(restart_exc).__name__}: {restart_exc}"
                return None, retry_count, attempted_seconds, (
                    f"{exc}; worker restart failed: {type(restart_exc).__name__}: {restart_exc}"
                ), attempts
            retry_count += 1
            continue
        except Exception as exc:
            elapsed = time.perf_counter() - started
            attempted_seconds += elapsed
            attempts.append(
                {
                    "attempt": attempt + 1,
                    "status": "failed",
                    "elapsed_seconds": round(elapsed, 4),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            return None, retry_count, attempted_seconds, f"{type(exc).__name__}: {exc}", attempts
        elapsed = float(result.get("inference_seconds") or result.get("request_wall_seconds") or 0.0)
        attempted_seconds += elapsed
        attempts.append(
            {
                "attempt": attempt + 1,
                "status": "complete",
                "inference_seconds": round(float(result.get("inference_seconds") or elapsed), 4),
                "request_wall_seconds": round(float(result.get("request_wall_seconds") or elapsed), 4),
            }
        )
        result["adaptive_timeout"] = {**budget, "retry_count": retry_count}
        result["attempted_inference_seconds"] = round(attempted_seconds, 4)
        result["attempts"] = attempts
        return result, retry_count, attempted_seconds, None, attempts
    return None, retry_count, attempted_seconds, "Cohere MPS exhausted its bounded retry loop", attempts


def _server(args: argparse.Namespace) -> int:
    runtime = _load_runtime(Path(args.model_dir), Path(args.processor_dir), args.device)
    print(
        json.dumps(
            {
                "event": "READY",
                "ok": True,
                "revision": MODEL_REVISION,
                "device": str(runtime[0].device),
                "load_seconds": round(runtime[-1], 3),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        request: dict[str, Any] = {}
        try:
            request = json.loads(line)
            result = _transcribe(
                runtime,
                Path(str(request["audio_path"])),
                str(request.get("language") or "ja"),
                max_time_seconds=(
                    float(request["max_time_seconds"])
                    if request.get("max_time_seconds") is not None
                    else None
                ),
            )
            response = {"id": request.get("id"), "ok": True, "result": result}
        except Exception as exc:  # Each response is a bounded task failure, not a worker crash.
            response = {
                "id": request.get("id"),
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc()[-1600:],
            }
        print(json.dumps(response, ensure_ascii=False), flush=True)
    return 0


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _duration_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as source:
        return source.getnframes() / max(1.0, float(source.getframerate()))


def _format_srt_time(seconds: float) -> str:
    total_ms = max(1, int(round(float(seconds) * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _write_clip_wide_srt(path: Path, text: str, duration: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"1\n00:00:00,000 --> {_format_srt_time(duration)}\n{text.strip()}\n",
        encoding="utf-8",
    )


def _emit(
    event: str,
    *,
    job_id: str,
    planned: int,
    completed: int,
    failed: int,
    task_id: str = "",
    source_name: str = "",
    success: bool | None = None,
    retry_count: int | None = None,
    retry_count_total: int | None = None,
    attempted_inference_seconds: float | None = None,
    audio_seconds: float | None = None,
    expected_seconds: float | None = None,
    timeout_seconds: float | None = None,
    baseline_samples: int | None = None,
    rtf: float | None = None,
    attempt: int | None = None,
    retry: bool | None = None,
) -> None:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "job_id": job_id,
        "event": event,
        "host": "mac",
        "phase": "asr",
        "planned": planned,
        "completed": completed,
        "failed_attempts": failed,
        "task_id": task_id,
        "source_name": Path(source_name).name if source_name else "",
        "current_task_ids": [task_id] if event in {"task_started", "sample_budget", "sample_timeout"} and task_id else [],
    }
    if success is not None:
        payload["success"] = success
    optional_values = {
        "retry_count": retry_count,
        "retry_count_total": retry_count_total,
        "attempted_inference_seconds": attempted_inference_seconds,
        "audio_seconds": audio_seconds,
        "expected_seconds": expected_seconds,
        "timeout_seconds": timeout_seconds,
        "baseline_samples": baseline_samples,
        "rtf": rtf,
        "attempt": attempt,
        "retry": retry,
    }
    payload.update({key: value for key, value in optional_values.items() if value is not None})
    print(EVENT_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":")), file=sys.stderr, flush=True)


def _remote_bundle(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    output_dir = Path(args.output_dir)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = list(manifest.get("items") or [])
    job_id = str(manifest.get("job_id") or "")
    output_dir.mkdir(parents=True, exist_ok=True)
    completed = 0
    failed = 0
    retry_count_total = 0
    attempted_inference_seconds = 0.0
    history_audio_seconds = 0.0
    history_inference_seconds = 0.0
    history_samples = 0
    results: list[dict[str, Any]] = []
    worker = _MacAsrWorker(Path(args.model_dir), Path(args.processor_dir), args.device)
    startup_error = ""
    initial_worker_load_seconds = 0.0
    try:
        initial_worker_load_seconds = worker.start()
    except Exception as exc:
        startup_error = f"{type(exc).__name__}: {exc}"
    _emit(
        "worker_started",
        job_id=job_id,
        planned=len(items),
        completed=0,
        failed=0,
        attempted_inference_seconds=0.0,
        retry_count_total=0,
    )
    for item in items:
        task_id = str(item["task_id"])
        source_name = str(item.get("source_name") or item.get("input") or task_id)
        audio_path = (manifest_path.parent / str(item["input"])).resolve()
        result_row: dict[str, Any] = {
            "task_id": task_id,
            "source_name": source_name,
            "status": "failed",
            "model": "cohere_asr:ja",
            "revision": MODEL_REVISION,
            "native_timestamps": False,
            "timestamp_method": "single_clip_wide_cue_no_native_lyric_boundaries",
        }
        duration = 0.0
        budget: dict[str, Any] | None = None
        retry_count = 0
        attempted_seconds = 0.0
        attempts: list[dict[str, Any]] = []
        reload_seconds_before = worker.total_load_seconds
        _emit(
            "task_started",
            job_id=job_id,
            planned=len(items),
            completed=completed,
            failed=failed,
            task_id=task_id,
            source_name=source_name,
        )
        try:
            if startup_error:
                raise RuntimeError(f"Mac Cohere ASR worker unavailable: {startup_error}")
            duration = _duration_seconds(audio_path)
            budget = _adaptive_timeout_budget(
                duration,
                history_audio_seconds,
                history_inference_seconds,
                history_samples,
            )
            _emit(
                "sample_budget",
                job_id=job_id,
                planned=len(items),
                completed=completed,
                failed=failed,
                task_id=task_id,
                source_name=source_name,
                retry_count_total=retry_count_total,
                attempted_inference_seconds=attempted_inference_seconds,
                audio_seconds=duration,
                expected_seconds=float(budget["expected_seconds"]),
                timeout_seconds=float(budget["timeout_seconds"]),
                baseline_samples=int(budget["baseline_samples"]),
                rtf=float(budget["rtf"]),
            )

            def log_sample_timeout(attempt: int, elapsed: float, retry: bool, sample_attempted: float) -> None:
                _emit(
                    "sample_timeout",
                    job_id=job_id,
                    planned=len(items),
                    completed=completed,
                    failed=failed,
                    task_id=task_id,
                    source_name=source_name,
                    retry_count_total=retry_count_total,
                    attempted_inference_seconds=round(attempted_inference_seconds + sample_attempted, 4),
                    audio_seconds=duration,
                    expected_seconds=float(budget["expected_seconds"]),
                    timeout_seconds=float(budget["timeout_seconds"]),
                    baseline_samples=int(budget["baseline_samples"]),
                    rtf=float(budget["rtf"]),
                    attempt=attempt,
                    retry=retry,
                )

            inference, retry_count, attempted_seconds, timeout_error, attempts = _transcribe_with_adaptive_budget(
                worker,
                audio_path,
                str(manifest.get("language") or "ja"),
                budget,
                on_timeout=log_sample_timeout,
            )
            retry_count_total += retry_count
            attempted_inference_seconds += attempted_seconds
            result_row.update(
                {
                    "audio_seconds": round(duration, 3),
                    "adaptive_timeout": {**budget, "retry_count": retry_count},
                    "attempts": attempts,
                    "retry_count": retry_count,
                    "attempted_inference_seconds": round(attempted_seconds, 4),
                    "worker_reload_seconds": round(worker.total_load_seconds - reload_seconds_before, 3),
                }
            )
            if timeout_error:
                raise RuntimeError(timeout_error)
            if inference is None:
                raise RuntimeError("Cohere-ASR-JA returned no result after bounded timeout handling")
            text = str(inference.get("text") or "").strip()
            if not text:
                raise RuntimeError("Cohere-ASR-JA returned empty text")
            srt_path = output_dir / "srt" / f"{task_id}.srt"
            prompt_path = output_dir / "prompts" / f"{task_id}.txt"
            _write_clip_wide_srt(srt_path, text, duration)
            prompt_path.parent.mkdir(parents=True, exist_ok=True)
            prompt_path.write_text(
                f"文件: {source_name}\n转写质量提示:\n- Cohere-ASR-JA 逐曲转写；模型不输出原生歌词时间戳。\n\n转写文本:\n[cohere_asr.ja] {text}\n",
                encoding="utf-8",
            )
            result_row.update(
                {
                    "status": "complete",
                    "text": text,
                    "srt": str(srt_path.relative_to(output_dir)),
                    "prompt": str(prompt_path.relative_to(output_dir)),
                    "srt_bytes": srt_path.stat().st_size,
                    "srt_sha256": _sha256(srt_path),
                    "audio_seconds": round(duration, 3),
                    "inference_seconds": inference["inference_seconds"],
                    "attempted_inference_seconds": round(attempted_seconds, 4),
                    "adaptive_timeout": inference.get("adaptive_timeout", budget),
                    "retry_count": retry_count,
                    "attempts": attempts,
                    "worker_reload_seconds": round(worker.total_load_seconds - reload_seconds_before, 3),
                    "device": inference["device"],
                }
            )
            completed += 1
            # Keep the estimate grounded in un-retried samples. A timed-out first
            # attempt followed by a successful retry is useful evidence for the
            # stability report, but must not make future deadlines more lenient.
            if retry_count == 0:
                history_audio_seconds += duration
                history_inference_seconds += float(inference.get("inference_seconds") or 0.0)
                history_samples += 1
        except Exception as exc:  # One input failure does not discard other completed rows.
            result_row["error"] = f"{type(exc).__name__}: {exc}"
            failed += 1
        results.append(result_row)
        _emit(
            "task_finished",
            job_id=job_id,
            planned=len(items),
            completed=completed,
            failed=failed,
            task_id=task_id,
            source_name=source_name,
            success=result_row["status"] == "complete",
            retry_count=retry_count,
            retry_count_total=retry_count_total,
            attempted_inference_seconds=round(attempted_inference_seconds, 4),
            audio_seconds=duration if duration > 0 else None,
            expected_seconds=float(budget["expected_seconds"]) if budget else None,
            timeout_seconds=float(budget["timeout_seconds"]) if budget else None,
        )
        (output_dir / "result.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "model": "cohere_asr:ja",
                    "revision": MODEL_REVISION,
                    "retry_count_total": retry_count_total,
                    "attempted_inference_seconds": round(attempted_inference_seconds, 4),
                    "initial_worker_load_seconds": round(initial_worker_load_seconds, 3),
                    "successful_baseline_samples": history_samples,
                    "successful_transcripts": completed,
                    "successful_baseline_audio_seconds": round(history_audio_seconds, 3),
                    "successful_baseline_inference_seconds": round(history_inference_seconds, 4),
                    "items": results,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    worker.stop()
    return 0 if failed == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", action="store_true")
    parser.add_argument("--manifest")
    parser.add_argument("--output-dir")
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--processor-dir", required=True)
    parser.add_argument("--device", choices=("cuda", "mps", "cpu"), required=True)
    args = parser.parse_args()
    if args.server:
        return _server(args)
    if not args.manifest or not args.output_dir:
        parser.error("--manifest and --output-dir are required outside --server mode")
    return _remote_bundle(args)


if __name__ == "__main__":
    raise SystemExit(main())
