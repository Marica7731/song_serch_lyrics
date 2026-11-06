"""Pinned Transformers worker for Whisper-JA 760M on CUDA and Apple MPS.

The worker has a newline-delimited JSON server mode for Windows CUDA and a
batch mode for the distributed Mac MPS lane. Both modes load the same local,
revision-pinned Hugging Face snapshot and use 30-second timestamped chunks.
"""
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
from pathlib import Path
from typing import Any


MODEL_REVISION = "00daeaf3b79a85c5c52474147cc80b4370deae7f"
MODEL_REPO = "efwkjn/whisper-ja-760M"
WINDOW_SECONDS = 30
WINDOWS_REFERENCE_RTF = 108.509 / 4069.15


def _exception_traceback(exc: BaseException, *, limit: int = 20) -> str:
    """Return bounded worker-side diagnostics, preferring a traceback received remotely."""
    remote_traceback = str(getattr(exc, "remote_traceback", "") or "").strip()
    if remote_traceback:
        return remote_traceback[-16_000:]
    return "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__, limit=limit)
    )[-16_000:]
# Same pinned model on Mac MPS under active Resolve rendering (Timeline 37/38,
# 2026-10-18): successful inference 969.888 s / successful audio 4094.949 s.
# Failed timeout attempts are excluded. The old 0.0534 RTF came from an unrelated
# earlier run and cut the first deadline to about 26 s for a 250 s song.
MAC_REFERENCE_RTF = 0.23684984
EVENT_PREFIX = "SONG_ASR_EVENT "


def _load_runtime(model_dir: Path, device: str):
    import numpy as np
    import soundfile as sf
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor, GenerationConfig

    if not (model_dir / "model.safetensors").is_file():
        raise FileNotFoundError(f"Pinned Whisper-JA 760M weights are missing: {model_dir}")
    if device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA was required for Whisper-JA 760M, but torch.cuda.is_available() is false")
    if device == "mps" and not torch.backends.mps.is_available():
        raise RuntimeError("MPS was required for Whisper-JA 760M, but torch.backends.mps.is_available() is false")
    processor = AutoProcessor.from_pretrained(str(model_dir), trust_remote_code=True, local_files_only=True)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        str(model_dir),
        trust_remote_code=True,
        torch_dtype=torch.float16,
        low_cpu_mem_usage=True,
        local_files_only=True,
    )
    model.generation_config = GenerationConfig.from_pretrained(str(model_dir), local_files_only=True)
    model.to(device)
    model.eval()
    if device == "cuda":
        torch.cuda.synchronize()
    elif device == "mps":
        torch.mps.synchronize()
    return model, processor, torch, np, sf


def _transcribe(runtime, audio_path: Path, language: str) -> dict[str, Any]:
    model, processor, torch, np, sf = runtime
    if not audio_path.is_file():
        raise FileNotFoundError(f"Whisper-JA input is missing: {audio_path}")
    audio, sample_rate = sf.read(str(audio_path), dtype="float32", always_2d=False)
    if getattr(audio, "ndim", 1) > 1:
        audio = np.mean(audio, axis=1)
    if sample_rate != 16_000 or len(audio) == 0:
        raise ValueError(f"Expected non-empty 16 kHz audio, got rate={sample_rate}, samples={len(audio)}")
    duration = len(audio) / sample_rate
    timestamp_capable = getattr(model.generation_config, "no_timestamps_token_id", None) is not None
    if not timestamp_capable:
        raise RuntimeError("Pinned Whisper-JA 760M revision has no timestamp token configuration")
    started = time.perf_counter()
    texts: list[str] = []
    segments: list[dict[str, Any]] = []
    chunk_samples = sample_rate * WINDOW_SECONDS
    for start in range(0, len(audio), chunk_samples):
        chunk = audio[start : start + chunk_samples]
        features = processor(chunk, sampling_rate=sample_rate, return_tensors="pt")
        input_features = features.input_features.to(device=model.device, dtype=model.dtype)
        with torch.inference_mode():
            generated = model.generate(
                input_features,
                language="japanese" if language in {"ja", "auto", "japanese"} else language,
                task="transcribe",
                num_beams=1,
                return_timestamps=True,
            )
        if model.device.type == "cuda":
            torch.cuda.synchronize()
        elif model.device.type == "mps":
            torch.mps.synchronize()
        decoded = processor.tokenizer.decode(
            generated[0], skip_special_tokens=True, output_offsets=True, time_precision=0.02
        )
        texts.append(str(decoded.get("text") or ""))
        offset = start / sample_rate
        for row in decoded.get("offsets") or []:
            stamp = row.get("timestamp")
            if not isinstance(stamp, (list, tuple)) or len(stamp) != 2:
                continue
            begin = None if stamp[0] is None else round(min(duration, max(0.0, float(stamp[0]) + offset)), 3)
            end = None if stamp[1] is None else round(min(duration, max(0.0, float(stamp[1]) + offset)), 3)
            text = str(row.get("text") or "").strip()
            if begin is None or end is None or end <= begin or not text:
                continue
            segments.append({"start": begin, "end": end, "text": text})
    inference_seconds = time.perf_counter() - started
    text = "".join(texts).strip()
    if not text:
        raise RuntimeError("Whisper-JA 760M produced no transcript text")
    if model.device.type == "cuda":
        device_name = f"cuda:{torch.cuda.current_device()}"
    else:
        device_name = str(model.device)
    return {
        "text": text,
        "segments": segments,
        "language": "Japanese",
        "device": device_name,
        "model": MODEL_REPO,
        "revision": MODEL_REVISION,
        "native_timestamps": bool(segments),
        "timestamp_method": "Whisper timestamp tokens (20 ms units)",
        "audio_seconds": round(duration, 3),
        "inference_seconds": round(inference_seconds, 4),
    }


def _server(model_dir: Path, device: str) -> int:
    load_started = time.perf_counter()
    try:
        runtime = _load_runtime(model_dir, device)
        load_seconds = time.perf_counter() - load_started
        print(json.dumps({"event": "READY", "ok": True, "revision": MODEL_REVISION, "device": str(runtime[0].device), "load_seconds": round(load_seconds, 4)}, ensure_ascii=True, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"event": "READY", "ok": False, "error": f"{type(exc).__name__}: {exc}", "traceback": _exception_traceback(exc)}, ensure_ascii=True, separators=(",", ":")), flush=True)
        return 2
    for line in sys.stdin:
        request: dict[str, Any] = {}
        request_id: Any = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("Whisper-JA request must be a JSON object")
            request_id = request.get("id")
            result = _transcribe(runtime, Path(str(request["audio_path"])), str(request.get("language") or "ja"))
            print(json.dumps({"id": request_id, "ok": True, "result": result}, ensure_ascii=True, separators=(",", ":")), flush=True)
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"id": request_id, "ok": False, "error": f"{type(exc).__name__}: {exc}", "traceback": _exception_traceback(exc)}, ensure_ascii=True, separators=(",", ":")), flush=True)
    return 0


def _duration_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as audio:
        return audio.getnframes() / max(1.0, float(audio.getframerate()))


def _format_srt_time(seconds: float) -> str:
    milliseconds = max(0, int(round(seconds * 1000)))
    hours, rest = divmod(milliseconds, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _write_srt(path: Path, segments: list[dict[str, Any]], text: str, duration: float) -> str:
    if segments:
        rows: list[str] = []
        for index, segment in enumerate(segments, 1):
            rows.extend([str(index), f"{_format_srt_time(float(segment['start']))} --> {_format_srt_time(float(segment['end']))}", str(segment["text"]), ""])
        method = "Whisper timestamp tokens (20 ms units)"
    else:
        rows = ["1", f"{_format_srt_time(0.0)} --> {_format_srt_time(duration)}", text, ""]
        method = "clip-wide fallback; model returned text without segment timestamps"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(rows).rstrip() + "\n", encoding="utf-8")
    return method


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _BatchServer:
    def __init__(self, model_dir: Path, device: str):
        self.model_dir = model_dir
        self.device = device
        self.process: subprocess.Popen[str] | None = None
        self.responses: queue.Queue[str | None] = queue.Queue()
        self.stderr_tail: list[str] = []
        self.request_id = 0
        self.total_load_seconds = 0.0

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def start(self) -> float:
        if self.process is not None and self.process.poll() is None:
            return 0.0
        self.responses = queue.Queue()
        start = time.perf_counter()
        self.process = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()), "--server", "--model-dir", str(self.model_dir), "--device", self.device],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            env={
                **os.environ,
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "PYTHONNOUSERSITE": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                "PYTHONUNBUFFERED": "1",
            },
        )
        def pump(stream, target):
            for line in iter(stream.readline, ""):
                target.put(line.rstrip("\r\n"))
            target.put(None)
        threading.Thread(target=pump, args=(self.process.stdout, self.responses), daemon=True).start()
        stderr_queue: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=pump, args=(self.process.stderr, stderr_queue), daemon=True).start()
        def retain_stderr():
            for row in iter(stderr_queue.get, None):
                self.stderr_tail.append(row)
                del self.stderr_tail[:-20]
        threading.Thread(target=retain_stderr, daemon=True).start()
        try:
            line = self.responses.get(timeout=60.0)
        except queue.Empty as exc:
            self.stop()
            raise TimeoutError("Whisper-JA 760M worker did not load within 60 seconds") from exc
        if line is None:
            self.stop()
            raise RuntimeError("Whisper-JA 760M worker exited before READY")
        ready = json.loads(line)
        if not ready.get("ok") or ready.get("event") != "READY":
            self.stop()
            error = RuntimeError(f"Whisper-JA 760M worker failed to load: {ready.get('error') or ready}")
            error.remote_traceback = str(ready.get("traceback") or "")
            raise error
        elapsed = time.perf_counter() - start
        self.total_load_seconds += elapsed
        return elapsed

    def transcribe(self, audio_path: Path, language: str, timeout_seconds: float) -> dict[str, Any]:
        self.start()
        self.request_id += 1
        request_id = self.request_id
        assert self.process is not None and self.process.stdin is not None
        self.process.stdin.write(json.dumps({"id": request_id, "audio_path": str(audio_path), "language": language}, ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        try:
            line = self.responses.get(timeout=timeout_seconds)
        except queue.Empty as exc:
            self.stop()
            raise TimeoutError(f"Whisper-JA 760M request exceeded {timeout_seconds:.3f} seconds") from exc
        if line is None:
            self.stop()
            raise RuntimeError("Whisper-JA 760M worker exited during inference")
        response = json.loads(line)
        if response.get("id") != request_id:
            self.stop()
            raise RuntimeError("Whisper-JA 760M worker response ID mismatch")
        if not response.get("ok"):
            error = RuntimeError(str(response.get("error") or "Whisper-JA 760M inference failed"))
            error.remote_traceback = str(response.get("traceback") or "")
            raise error
        return response["result"]


def _emit(event: str, **fields: Any) -> None:
    print(EVENT_PREFIX + json.dumps({"event": event, **fields}, ensure_ascii=False, separators=(",", ":")), file=sys.stderr, flush=True)


def _batch(
    manifest_path: Path,
    output_dir: Path,
    model_dir: Path,
    device: str,
    *,
    server: _BatchServer | None = None,
    history: dict[str, float] | None = None,
    initial_load_seconds: float = 0.0,
) -> int:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = list(manifest.get("items") or [])
    output_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    history_audio = float((history or {}).get("audio_seconds") or 0.0)
    history_inference = float((history or {}).get("inference_seconds") or 0.0)
    retry_total = 0
    attempted_total = 0.0
    completed = int((history or {}).get("completed") or 0)
    owns_server = server is None
    if server is None:
        server = _BatchServer(model_dir, device)
    for item_index, item in enumerate(items):
        task_id = str(item["task_id"])
        source_name = str(item.get("source_name") or item.get("input") or task_id)
        audio_path = (manifest_path.parent / str(item["input"])).resolve()
        duration = _duration_seconds(audio_path)
        rtf = history_inference / history_audio if history_audio > 0 else (MAC_REFERENCE_RTF if device == "mps" else WINDOWS_REFERENCE_RTF)
        expected = duration * rtf
        budget = {"audio_seconds": round(duration, 3), "baseline_samples": completed, "rtf": rtf, "expected_seconds": expected, "timeout_seconds": max(15.0, expected * 2.0)}
        attempt_timeout_seconds = float(budget["timeout_seconds"])
        attempts: list[dict[str, Any]] = []
        result: dict[str, Any] | None = None
        error = ""
        retry_count = 0
        _emit("task_started", task_id=task_id, source_name=source_name, planned=len(items), completed=completed)
        for attempt in range(2):
            attempt_started = time.perf_counter()
            try:
                load_seconds = server.start()
                if item_index == 0 and attempt == 0:
                    load_seconds += max(0.0, float(initial_load_seconds))
                result = server.transcribe(audio_path, str(manifest.get("language") or "ja"), attempt_timeout_seconds)
                attempted = float(result.get("inference_seconds") or (time.perf_counter() - attempt_started))
                attempted_total += attempted
                attempts.append({"attempt": attempt + 1, "status": "complete", "inference_seconds": attempted, "timeout_seconds": attempt_timeout_seconds, "worker_load_seconds": load_seconds})
                error = ""
                break
            except TimeoutError as exc:
                attempted = time.perf_counter() - attempt_started
                attempted_total += attempted
                retry_count += 1
                attempts.append({"attempt": attempt + 1, "status": "timeout", "elapsed_seconds": round(attempted, 3), "timeout_seconds": attempt_timeout_seconds, "error": str(exc)})
                error = str(exc)
                server.stop()
                if attempt == 0:
                    # Give one retry a larger, still bounded deadline. The prior implementation
                    # reused the same budget twice, so a cold-start underestimate guaranteed
                    # the second attempt would time out at the same point.
                    attempt_timeout_seconds = max(float(budget["timeout_seconds"]) * 2.0, attempted * 2.0)
                    budget["retry_timeout_seconds"] = round(attempt_timeout_seconds, 3)
                    _emit("task_retry", task_id=task_id, source_name=source_name, reason="adaptive_timeout", attempt=2, timeout_seconds=round(attempt_timeout_seconds, 3))
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
                attempts.append(
                    {
                        "attempt": attempt + 1,
                        "status": "failed",
                        "error": error,
                        "traceback": _exception_traceback(exc),
                    }
                )
                server.stop()
                break
        retry_total += retry_count
        row: dict[str, Any] = {"task_id": task_id, "source_name": source_name, "model": "transformers_whisper:ja_760m", "revision": MODEL_REVISION, "status": "failed", "audio_seconds": round(duration, 3), "adaptive_timeout": {**budget, "retry_count": retry_count}, "retry_count": retry_count, "attempts": attempts}
        if result is not None:
            text = str(result.get("text") or "").strip()
            segments = list(result.get("segments") or [])
            srt_path = output_dir / "srt" / f"{task_id}.srt"
            prompt_path = output_dir / "prompts" / f"{task_id}.txt"
            timestamp_method = _write_srt(srt_path, segments, text, duration)
            prompt_path.parent.mkdir(parents=True, exist_ok=True)
            prompt_path.write_text(f"文件: {source_name}\n转写质量提示:\n- Whisper-JA 760M 固定修订；CUDA/MPS Transformers 推理。\n\n转写文本:\n[whisper_transformers.ja_760m] {text}\n", encoding="utf-8")
            row.update({"status": "complete", "text": text, "srt": str(srt_path.relative_to(output_dir)), "prompt": str(prompt_path.relative_to(output_dir)), "srt_bytes": srt_path.stat().st_size, "srt_sha256": _sha256(srt_path), "inference_seconds": result.get("inference_seconds"), "attempted_inference_seconds": round(sum(float(a.get("inference_seconds") or a.get("elapsed_seconds") or 0) for a in attempts), 4), "device": result.get("device"), "native_timestamps": bool(segments), "timestamp_method": timestamp_method})
            # A successful retry is still a valid throughput observation. Failed-attempt
            # wall time is excluded; only the successful inference result trains the baseline.
            history_audio += duration
            history_inference += float(result.get("inference_seconds") or 0.0)
            completed += 1
        else:
            row["error"] = error or "Whisper-JA 760M did not return a transcript after one timeout retry"
            row["attempted_inference_seconds"] = round(sum(float(a.get("elapsed_seconds") or a.get("inference_seconds") or 0) for a in attempts), 4)
        results.append(row)
        _emit("task_finished", task_id=task_id, source_name=source_name, planned=len(items), completed=completed, status=row["status"], retry_count=retry_count)
    if owns_server:
        server.stop()
    if history is not None:
        history.update(
            {
                "audio_seconds": history_audio,
                "inference_seconds": history_inference,
                "completed": float(completed),
            }
        )
    payload = {"schema_version": 1, "model": MODEL_REPO, "revision": MODEL_REVISION, "device": device, "retry_count_total": retry_total, "attempted_inference_seconds": round(attempted_total, 4), "items": results}
    (output_dir / "result.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if all(row.get("status") == "complete" for row in results) else 1


def _session_server(model_dir: Path, device: str) -> int:
    """Keep one model worker alive while the coordinator submits successive batches."""
    server = _BatchServer(model_dir, device)
    history: dict[str, float] = {"audio_seconds": 0.0, "inference_seconds": 0.0, "completed": 0.0}
    try:
        load_seconds = server.start()
        print(
            json.dumps(
                {"event": "READY", "ok": True, "revision": MODEL_REVISION, "device": device, "load_seconds": round(load_seconds, 4)},
                ensure_ascii=True,
                separators=(",", ":"),
            ),
            flush=True,
        )
        pending_load_seconds = load_seconds
        for line in sys.stdin:
            request_id: Any = None
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("Whisper-JA session request must be a JSON object")
                request_id = request.get("id")
                if request.get("command") == "shutdown":
                    break
                manifest_path = Path(str(request["manifest_path"]))
                output_dir = Path(str(request["output_dir"]))
                return_code = _batch(
                    manifest_path,
                    output_dir,
                    model_dir,
                    device,
                    server=server,
                    history=history,
                    initial_load_seconds=pending_load_seconds,
                )
                pending_load_seconds = 0.0
                payload = json.loads((output_dir / "result.json").read_text(encoding="utf-8"))
                print(
                    json.dumps(
                        {"id": request_id, "ok": True, "return_code": return_code, "payload": payload},
                        ensure_ascii=True,
                        separators=(",", ":"),
                    ),
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001 - keep the session alive for later batches.
                print(
                    json.dumps(
                        {
                            "id": request_id,
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                            "traceback": _exception_traceback(exc),
                        },
                        ensure_ascii=True,
                        separators=(",", ":"),
                    ),
                    flush=True,
                )
    finally:
        server.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", action="store_true")
    parser.add_argument("--session-server", action="store_true")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--device", choices=["cuda", "mps", "cpu"], required=True)
    args = parser.parse_args()
    if args.session_server:
        return _session_server(args.model_dir, args.device)
    if args.server:
        return _server(args.model_dir, args.device)
    if args.manifest is None or args.output_dir is None:
        parser.error("--manifest and --output-dir are required outside --server mode")
    return _batch(args.manifest, args.output_dir, args.model_dir, args.device)


if __name__ == "__main__":
    raise SystemExit(main())
