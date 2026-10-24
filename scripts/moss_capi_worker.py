"""Cross-platform MOSS Q4Mix-v2 C API worker for WSL and Apple Silicon."""
from __future__ import annotations

import argparse
import ctypes
import json
import multiprocessing
import os
import sys
import time
import wave
from pathlib import Path
from typing import Any

from moss_capi_common import adaptive_timeout_budget, parse_moss_transcript, sha256_file, write_srt, write_transcript_diagnostic

EVENT_PREFIX = "SONG_ASR_EVENT "
ENGINE_REVISION = "5ad56ad2ea562c064c4b70e22b7c5ee3d3efb47e"
MODEL_SHA256 = "e78bb1427fb78367e4d8c465724b61131f8c53099f0e21afb54b172a11778eb2"


def _device_name() -> str:
    if sys.platform == "darwin":
        return "metal"
    return "wsl2-cuda" if os.environ.get("MTD_DEVICE", "").lower() == "cuda" else "wsl2-cpu"


def _emit_event(event: str, **payload: Any) -> None:
    print(EVENT_PREFIX + json.dumps({"event": event, **payload}, ensure_ascii=False), file=sys.stderr, flush=True)


def _load_context(library_path: Path, model_path: Path, threads: int, kv_evict_seconds: int):
    variable = "DYLD_LIBRARY_PATH" if sys.platform == "darwin" else "LD_LIBRARY_PATH"
    old = os.environ.get(variable, "")
    os.environ[variable] = str(library_path.parent) + (os.pathsep + old if old else "")
    os.environ["MT_KV_F16"] = "1"
    os.environ["MT_KV_EVICT_S"] = str(kv_evict_seconds)
    os.environ["MTD_THREADS"] = str(threads)
    os.environ["OMP_NUM_THREADS"] = str(threads)
    library = ctypes.CDLL(str(library_path.resolve()))
    library.moss_transcribe_capi_abi_version.restype = ctypes.c_int
    library.moss_transcribe_capi_load.argtypes = [ctypes.c_char_p]
    library.moss_transcribe_capi_load.restype = ctypes.c_void_p
    library.moss_transcribe_capi_free.argtypes = [ctypes.c_void_p]
    library.moss_transcribe_capi_free.restype = None
    library.moss_transcribe_capi_transcribe_path.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    library.moss_transcribe_capi_transcribe_path.restype = ctypes.c_void_p
    library.moss_transcribe_capi_free_string.argtypes = [ctypes.c_void_p]
    library.moss_transcribe_capi_free_string.restype = None
    library.moss_transcribe_capi_last_error.argtypes = [ctypes.c_void_p]
    library.moss_transcribe_capi_last_error.restype = ctypes.c_char_p
    if library.moss_transcribe_capi_abi_version() != 1:
        raise RuntimeError("unexpected MOSS C API ABI version")
    started = time.perf_counter()
    context = library.moss_transcribe_capi_load(os.fsencode(model_path.resolve()))
    load_seconds = time.perf_counter() - started
    if not context:
        raise RuntimeError("MOSS C API failed to load the configured model")
    return library, context, load_seconds


def _audio_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as audio:
        return audio.getnframes() / float(audio.getframerate())


def _transcribe(library, context, audio_path: Path, language: str, max_new_tokens: int = 0) -> dict[str, Any]:
    started = time.perf_counter()
    output_ptr = library.moss_transcribe_capi_transcribe_path(
        context,
        os.fsencode(audio_path.resolve()),
        int(max_new_tokens),
    )
    elapsed = time.perf_counter() - started
    if not output_ptr:
        error = library.moss_transcribe_capi_last_error(context)
        message = error.decode("utf-8", errors="replace") if error else "unknown C API error"
        raise RuntimeError(message)
    try:
        transcript = ctypes.string_at(output_ptr).decode("utf-8", errors="replace")
    finally:
        library.moss_transcribe_capi_free_string(output_ptr)
    segments = parse_moss_transcript(transcript)
    speech_segments = [
        segment
        for segment in segments
        if segment.get("kind") not in {"acoustic_event", "empty_transcription"}
    ]
    return {
        "text": "".join(segment["text"] for segment in speech_segments).strip(),
        "transcript_markers": transcript,
        "segments": segments,
        "language": language,
        "max_new_tokens": int(max_new_tokens),
        "inference_seconds": round(elapsed, 4),
    }


def _batch_server(library_path: str, model_path: str, threads: int, kv_evict_seconds: int, connection) -> None:
    """Persistent child so the batch parent can kill a single timed-out decode."""
    library = None
    context = None
    try:
        library, context, load_seconds = _load_context(
            Path(library_path), Path(model_path), threads, kv_evict_seconds
        )
        connection.send({"ready": True, "load_seconds": load_seconds})
        while True:
            request = connection.recv()
            if request is None:
                break
            try:
                started = time.perf_counter()
                result = _transcribe(
                    library,
                    context,
                    Path(request["input"]),
                    str(request.get("language") or "ja"),
                    int(request.get("max_new_tokens") or 0),
                )
                result["inference_seconds"] = round(time.perf_counter() - started, 4)
                connection.send({"ok": True, "result": result})
            except Exception as exc:  # noqa: BLE001 - report a failed item without losing the resident model.
                connection.send({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    except EOFError:
        pass
    except BaseException as exc:  # noqa: BLE001 - return startup errors to the supervisor.
        try:
            connection.send({"ready": False, "error": f"{type(exc).__name__}: {exc}"})
        except Exception:
            pass
    finally:
        if library is not None and context:
            library.moss_transcribe_capi_free(context)
        connection.close()


def _start_batch_server(library_path: Path, model_path: Path, threads: int, kv_evict_seconds: int):
    context = multiprocessing.get_context("spawn")
    parent_connection, child_connection = context.Pipe(duplex=True)
    process = context.Process(
        target=_batch_server,
        args=(str(library_path), str(model_path), threads, kv_evict_seconds, child_connection),
        daemon=True,
    )
    process.start()
    child_connection.close()
    if not parent_connection.poll(300):
        process.terminate()
        process.join(timeout=5)
        parent_connection.close()
        raise TimeoutError("MOSS C API child did not load its model within 300 seconds")
    ready = parent_connection.recv()
    if not ready.get("ready"):
        process.join(timeout=2)
        parent_connection.close()
        raise RuntimeError(str(ready.get("error") or "MOSS C API child failed to load"))
    return process, parent_connection, float(ready.get("load_seconds") or 0.0)


def _stop_batch_server(process, connection, *, graceful: bool = True) -> None:
    try:
        if graceful and process.is_alive():
            connection.send(None)
            process.join(timeout=5)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        if process.is_alive() and hasattr(process, "kill"):
            process.kill()
            process.join(timeout=5)
    except (BrokenPipeError, EOFError, OSError):
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
    finally:
        connection.close()


def _single(args: argparse.Namespace) -> int:
    model_path = Path(args.model)
    model_hash = sha256_file(model_path)
    if model_hash != MODEL_SHA256:
        raise RuntimeError(f"unexpected MOSS model SHA256: {model_hash}")
    library, context, load_seconds = _load_context(Path(args.library), model_path, args.threads, args.kv_evict_seconds)
    audio_path = Path(args.input)
    try:
        result = _transcribe(library, context, audio_path, args.language)
    finally:
        library.moss_transcribe_capi_free(context)
    result.update({"engine": "moss_capi", "model": "moss:q4mix-v2", "model_file": Path(args.model).name, "engine_revision": ENGINE_REVISION, "model_load_seconds": round(load_seconds, 4), "audio_seconds": round(_audio_seconds(audio_path), 4), "device": _device_name()})
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def _serve(args: argparse.Namespace) -> int:
    model_path = Path(args.model)
    model_hash = sha256_file(model_path)
    if model_hash != MODEL_SHA256:
        raise RuntimeError(f"unexpected MOSS model SHA256: {model_hash}")
    library, context, load_seconds = _load_context(Path(args.library), model_path, args.threads, args.kv_evict_seconds)
    print(json.dumps({"ready": True, "model_sha256": model_hash, "model_load_seconds": round(load_seconds, 4), "device": _device_name()}, ensure_ascii=False), flush=True)
    try:
        for line in sys.stdin:
            request: dict[str, Any] = {}
            try:
                request = json.loads(line)
                audio_path = Path(str(request["input"]))
                language = str(request.get("language") or "ja")
                result = _transcribe(
                    library,
                    context,
                    audio_path,
                    language,
                    int(request.get("max_new_tokens") or 0),
                )
                result.update({
                    "engine": "moss_capi",
                    "model": "moss:q4mix-v2",
                    "model_file": model_path.name,
                    "engine_revision": ENGINE_REVISION,
                    "model_load_seconds": round(load_seconds, 4),
                    "audio_seconds": round(_audio_seconds(audio_path), 4),
                    "device": _device_name(),
                })
                print(json.dumps({"id": request.get("id"), "ok": True, "result": result}, ensure_ascii=False), flush=True)
            except Exception as exc:  # noqa: BLE001 - return one task failure without losing the loaded context.
                print(json.dumps({"id": request.get("id"), "ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), flush=True)
    finally:
        library.moss_transcribe_capi_free(context)
    return 0


def _write_prompt(path: Path, source_name: str, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"文件: {source_name}\n转写质量提示:\n- MOSS Q4Mix v2 原生时间戳；回传后仍执行统一质量门禁。\n\n转写文本:\n[moss.q4mix-v2] {text}\n", encoding="utf-8")


def _batch(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest).resolve()
    output_dir = Path(args.output_dir).resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    runtime = manifest.get("runtime") or {}
    library_path = Path(runtime.get("library") or args.library)
    model_path = Path(runtime.get("model") or args.model)
    if not library_path.is_file() or not model_path.is_file():
        raise FileNotFoundError("configured remote MOSS library or model is missing")
    model_hash = sha256_file(model_path)
    if model_hash != MODEL_SHA256:
        raise RuntimeError(f"unexpected MOSS model SHA256: {model_hash}")
    items = list(manifest.get("items") or [])
    job_id = str(manifest.get("job_id") or "")
    results: list[dict[str, Any]] = []
    _emit_event("worker_started", job_id=job_id, host="mac", planned=len(items), completed=0, failed_attempts=0, phase="model_load")
    server_process = None
    server_connection = None
    load_seconds_total = 0.0
    cold_start_timeout = max(1.0, float(manifest.get("adaptive_timeout_cold_start_seconds") or 300.0))
    history = [
        {
            "audio_seconds": float(row.get("audio_seconds") or 0.0),
            "inference_seconds": float(row.get("inference_seconds") or 0.0),
        }
        for row in (manifest.get("adaptive_timeout_history") or [])
        if float(row.get("audio_seconds") or 0.0) > 0
        and float(row.get("inference_seconds") or 0.0) > 0
    ]
    completed = 0
    failed = 0
    started = time.monotonic()

    def ensure_server() -> None:
        nonlocal server_process, server_connection, load_seconds_total
        if server_process is not None and server_process.is_alive() and server_connection is not None:
            return
        server_process, server_connection, model_load = _start_batch_server(
            library_path, model_path, args.threads, args.kv_evict_seconds
        )
        load_seconds_total += model_load
        _emit_event(
            "model_ready",
            job_id=job_id,
            host="mac",
            planned=len(items),
            completed=completed,
            failed_attempts=failed,
            phase="model_load",
            model_load_seconds=round(model_load, 4),
            model_load_seconds_total=round(load_seconds_total, 4),
        )

    try:
        for item in items:
            task_id = str(item["task_id"])
            audio_path = (manifest_path.parent / str(item["input"])).resolve()
            source_name = str(item.get("source_name") or audio_path.name)
            row: dict[str, Any] = {"task_id": task_id, "source_name": source_name, "status": "failed", "model": "moss:q4mix-v2"}
            audio_seconds = _audio_seconds(audio_path)
            budget = adaptive_timeout_budget(
                audio_seconds,
                history,
                cold_start_timeout_seconds=cold_start_timeout,
            )
            transcription: dict[str, Any] | None = None
            timeout_retry_count = 0
            attempt_rows: list[dict[str, Any]] = []
            _emit_event("task_started", job_id=job_id, host="mac", planned=len(items), completed=completed, failed_attempts=failed, phase="asr", task_id=task_id, source_name=Path(source_name).name, current_task_ids=[task_id], elapsed_seconds=time.monotonic() - started, adaptive_timeout=budget, retry_limit=1)

            for attempt_number in (1, 2):
                attempt_started = None
                try:
                    ensure_server()
                    assert server_connection is not None
                    attempt_started = time.perf_counter()
                    server_connection.send(
                        {"input": str(audio_path), "language": str(manifest.get("language") or "ja")}
                    )
                    if not server_connection.poll(float(budget["timeout_seconds"])):
                        raise TimeoutError("adaptive per-sample ASR deadline exceeded")
                    response = server_connection.recv()
                    attempt_elapsed = time.perf_counter() - attempt_started
                    if not response.get("ok"):
                        raise RuntimeError(str(response.get("error") or "MOSS C API inference failed"))
                    transcription = dict(response["result"])
                    inference_seconds = float(transcription.get("inference_seconds") or attempt_elapsed)
                    attempt_rows.append(
                        {
                            "attempt": attempt_number,
                            "status": "complete",
                            "inference_seconds": round(inference_seconds, 4),
                        }
                    )
                    if attempt_number == 1:
                        history.append(
                            {"audio_seconds": audio_seconds, "inference_seconds": inference_seconds}
                        )
                    break
                except TimeoutError as exc:
                    attempt_elapsed = time.perf_counter() - attempt_started if attempt_started is not None else 0.0
                    attempt_rows.append(
                        {
                            "attempt": attempt_number,
                            "status": "timeout",
                            "elapsed_seconds": round(attempt_elapsed, 4),
                        }
                    )
                    if server_process is not None and server_connection is not None:
                        _stop_batch_server(server_process, server_connection, graceful=False)
                    server_process = None
                    server_connection = None
                    _emit_event(
                        "task_timeout",
                        job_id=job_id,
                        host="mac",
                        planned=len(items),
                        completed=completed,
                        failed_attempts=failed,
                        phase="asr",
                        task_id=task_id,
                        source_name=Path(source_name).name,
                        attempt=attempt_number,
                        retry=attempt_number == 1,
                        baseline_samples=int(budget["baseline_samples"]),
                        expected_seconds=round(float(budget["expected_seconds"]), 3),
                        timeout_seconds=round(float(budget["timeout_seconds"]), 3),
                        elapsed_seconds=round(attempt_elapsed, 3),
                    )
                    if attempt_number == 1:
                        timeout_retry_count = 1
                        continue
                    row["error"] = (
                        f"TimeoutError: adaptive per-sample timeout after one retry; "
                        f"budget={float(budget['timeout_seconds']):.3f}s"
                    )
                    break
                except Exception as exc:  # noqa: BLE001 - preserve a single-item error and continue the batch.
                    attempt_elapsed = time.perf_counter() - attempt_started if attempt_started is not None else 0.0
                    attempt_rows.append(
                        {"attempt": attempt_number, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
                    )
                    row["error"] = f"{type(exc).__name__}: {exc}"
                    break

            row["adaptive_timeout"] = {
                **budget,
                "multiplier": 2.0,
                "retry_count": timeout_retry_count,
                "attempts": attempt_rows,
            }
            if transcription is not None:
                try:
                    inference_seconds = float(transcription.get("inference_seconds") or 0.0)
                    srt_path = output_dir / "srt" / f"{task_id}.srt"
                    prompt_path = output_dir / "prompts" / f"{task_id}.txt"
                    write_srt(srt_path, transcription["segments"])
                    _write_prompt(prompt_path, source_name, transcription["text"])
                    row.update({"status": "complete", "language": str(manifest.get("language") or "ja"), "audio_seconds": audio_seconds, "transcript": transcription["text"], "segments": transcription["segments"], "inference_seconds": inference_seconds, "srt": str(srt_path.relative_to(output_dir)), "prompt": str(prompt_path.relative_to(output_dir)), "srt_bytes": srt_path.stat().st_size, "srt_sha256": sha256_file(srt_path)})
                    completed += 1
                except Exception as exc:  # noqa: BLE001 - keep each slice independently resumable.
                    row["error"] = f"{type(exc).__name__}: {exc}"
                    diagnostic = write_transcript_diagnostic(
                        output_dir,
                        task_id,
                        source_name=source_name,
                        model="moss:q4mix-v2",
                        attempts=[transcription],
                        error=row["error"],
                    )
                    row.update(diagnostic)
                    failed += 1
            else:
                diagnostic = write_transcript_diagnostic(
                    output_dir,
                    task_id,
                    source_name=source_name,
                    model="moss:q4mix-v2",
                    attempts=[],
                    error=str(row.get("error") or "no transcript returned"),
                )
                row.update(diagnostic)
                row.setdefault("error", "ASR did not return a transcript")
                failed += 1
            results.append(row)
            result_json = {"schema_version": 1, "engine": "moss_capi", "engine_revision": ENGINE_REVISION, "model": "moss:q4mix-v2", "model_file": model_path.name, "model_sha256": model_hash, "model_load_seconds": round(load_seconds_total, 4), "device_backend": "Metal", "adaptive_timeout": {"multiplier": 2.0, "minimum_history": 1, "cold_start_timeout_seconds": cold_start_timeout}, "items": results}
            (output_dir / "result.json").write_text(json.dumps(result_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            _emit_event("task_finished", job_id=job_id, host="mac", planned=len(items), completed=completed, failed_attempts=failed, phase="asr", task_id=task_id, source_name=Path(source_name).name, current_task_ids=[], elapsed_seconds=time.monotonic() - started, success=row["status"] == "complete")
    finally:
        if server_process is not None and server_connection is not None:
            _stop_batch_server(server_process, server_connection)
    _emit_event("worker_finished", job_id=job_id, host="mac", planned=len(items), completed=completed, failed_attempts=failed, phase="complete", elapsed_seconds=time.monotonic() - started)
    sys.stderr.flush()
    # Avoid a known ggml-metal static destructor assertion after successful inference.
    os._exit(0 if completed == len(items) else 2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--library", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--input")
    parser.add_argument("--manifest")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--output-dir")
    parser.add_argument("--language", default="ja")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--kv-evict-seconds", type=int, default=45)
    args = parser.parse_args()
    if args.serve:
        return _serve(args)
    if args.input:
        return _single(args)
    if args.manifest and args.output_dir:
        return _batch(args)
    parser.error("provide --input or both --manifest and --output-dir")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
