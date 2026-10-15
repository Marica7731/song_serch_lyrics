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
from pathlib import Path
from typing import Any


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
        self._backend_event = threading.Event()
        self._selected_backend: str | None = None
        self._worker_path: str | None = None
        self._model_path: str | None = None
        self._library_path: str | None = None
        self._model_root: str | None = None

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

    def _read_stdout(self, process: subprocess.Popen, target_queue: queue.Queue[str | None]) -> None:
        assert process.stdout is not None
        for line in process.stdout:
            target_queue.put(line)
        target_queue.put(None)

    def _read_stderr(self, process: subprocess.Popen, target_tail: list[str]) -> None:
        assert process.stderr is not None
        for line in process.stderr:
            with self._stderr_lock:
                target_tail.append(line.rstrip())
                del target_tail[:-40]
                if "backend:" in line.casefold():
                    self._selected_backend = line.rstrip()
                    self._backend_event.set()

    def _next_json(self, timeout: float) -> dict:
        try:
            line = self._stdout_lines.get(timeout=timeout)
        except queue.Empty as exc:
            self._stop()
            raise TimeoutError(f"MOSS WSL worker produced no response within {timeout:.0f}s") from exc
        if line is None:
            process = self._process
            code = process.poll() if process is not None else None
            self._stop()
            with self._stderr_lock:
                detail = "\n".join(self._stderr_tail[-12:])
            raise RuntimeError(f"MOSS WSL worker exited unexpectedly ({code}): {detail[-1200:]}")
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
        threading.Thread(target=self._read_stderr, args=(self._process, stderr_tail), daemon=True).start()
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
            process.stdin.write(json.dumps({"id": request_id, "input": _windows_path_to_wsl(audio_path), "language": language}) + "\n")
            process.stdin.flush()
            result = self._next_json(timeout=timeout)
            if result.get("id") != request_id:
                self._stop()
                raise RuntimeError("MOSS WSL worker response id did not match request")
            if not result.get("ok"):
                raise RuntimeError(str(result.get("error") or "MOSS WSL transcription failed"))
            return result["result"]


_MOSS_WSL_SERVER = _MossWslServer()
atexit.register(_MOSS_WSL_SERVER._stop)


def _transcribe_moss_wsl(
    segment_wav: str,
    model_size: str,
    language: str,
    model_root: str | None,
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
    timeout = max(300, int(audio_seconds * 2.5) + 180)
    result = _MOSS_WSL_SERVER.request(
        audio_path,
        language,
        model_path=model_path,
        library_path=library_path,
        worker_path=worker_path,
        timeout=timeout,
    )
    if not result.get("text") or not result.get("segments"):
        if str(language).strip().lower() != "auto":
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
                timeout=timeout,
            )
        if not result.get("text") or not result.get("segments"):
            raise RuntimeError(
                "MOSS returned no timestamped transcription segments after one language=auto review"
            )
        result["language_review"] = "auto_after_empty_output"
    result.update({"engine": "moss", "model_size": model_size, "device": "wsl2-cuda"})
    return result


def transcribe_ja(
    segment_wav: str,
    engine: str = "faster_whisper",
    model_size: str = "medium",
    language: str = "ja",
    device: str = "auto",
    model_root: str | None = None,
    num_workers: int = 1,
) -> dict:
    if engine == "moss":
        return _transcribe_moss_wsl(segment_wav, model_size, language, model_root)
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
