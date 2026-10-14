"""Re-transcribe terminal low-quality slices with a stronger model.

This is an optional quality-improvement lane. The timeline workflow launches it
in the background so a slow CPU pass cannot delay the complete V3 prompt or GPT
handoff. The task receipt makes completed items resumable without repeating
their transcription attempts.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gc
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_config, override_config
from app.lyrics.asr_runner import _load_faster_whisper_model
from app.transcribe.multi_model import (
    _is_resume_srt_usable,
    _low_quality_transcription_reason,
    _transcribe_with_spec,
    parse_model_specs,
    write_srt,
)


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _write_state(path: Path | None, state: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _transcribe_task(task: dict, spec: dict, config: dict, device: str, workers: int) -> dict:
    started_at = _stamp()
    started = time.monotonic()
    try:
        transcription = _transcribe_with_spec(
            task["file_path"],
            spec,
            config,
            device,
            inference_workers=workers,
        )
        reason = _low_quality_transcription_reason(transcription)
        return {
            "transcription": transcription,
            "reason": reason,
            "started_at": started_at,
            "finished_at": _stamp(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    except Exception as exc:  # noqa: BLE001 - preserve existing evidence per slice.
        return {
            "transcription": None,
            "reason": f"exception: {type(exc).__name__}: {exc}",
            "started_at": started_at,
            "finished_at": _stamp(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }


def _release_cuda_resources(device: str = "cuda") -> None:
    """Release only the runtime this pass actually initialized."""
    if device.casefold().startswith("cuda"):
        try:
            import torch  # noqa: PLC0415

            if torch.cuda.is_available():
                torch.cuda.synchronize()
                torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001 - cleanup must not hide per-slice results.
            pass
    try:
        gc.collect()
    except Exception:  # noqa: BLE001 - cleanup must not hide per-slice results.
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-root", required=True, type=Path)
    parser.add_argument("--config", default=None)
    parser.add_argument("--model", default="faster_whisper:large-v3")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--language", default="ja", help="强制语言（默认 ja：auto 会让 whisper 误判语言产生幻觉，如高棉语/印尼语崩坏）")
    parser.add_argument("--limit", type=int, default=0, help="只补前 N 个（调试用）")
    parser.add_argument("--workers", type=int, default=2, help="并行识别数（限制为 1–4，默认 2）")
    parser.add_argument("--state-file", type=Path, default=None, help="可恢复的补录状态回执路径")
    args = parser.parse_args(argv)

    work_root = args.work_root.resolve()
    manifest_path = work_root / "distributed_asr_run.json"
    if not manifest_path.is_file():
        print(f"找不到运行清单: {manifest_path}", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    weak_ids = {str(value) for value in (manifest.get("low_quality_evidence_task_ids") or [])}
    required = manifest.get("required_tasks") or []
    tasks = [task for task in required if str(task.get("task_id") or "") in weak_ids]
    if args.limit:
        tasks = tasks[: args.limit]
    if not tasks:
        print("没有需要升级的弱证据切片")
        return 0

    spec = parse_model_specs(args.model)[0]
    config = override_config(load_config(args.config), {"asr": {"language": args.language}})
    worker_count = min(4, max(1, int(args.workers)))
    state_path = args.state_file.resolve() if args.state_file else None
    state: dict = {}
    if state_path is not None and state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            state = {}
    task_results = dict(state.get("task_results") or {})
    pending_tasks = [task for task in tasks if str(task["task_id"]) not in task_results]
    state.update(
        {
            "schema": "weak-evidence-upgrade/v1",
            "status": "running",
            "updated_at": _stamp(),
            "started_at": state.get("started_at") or _stamp(),
            "work_root": str(work_root),
            "model": args.model,
            "device": args.device,
            "language": args.language,
            "worker_count": worker_count,
            "expected_task_count": len(tasks),
            "task_results": task_results,
        }
    )
    _write_state(state_path, state)

    # Load one shared model with CTranslate2 inter-threads enabled. This gets
    # bounded parallel inference without loading a separate large-v3 model per
    # process on Windows.
    if pending_tasks and spec["engine"] == "faster_whisper":
        run_device = "cpu" if args.device == "cpu" else "cuda"
        compute_type = "int8" if run_device == "cpu" else "float16"
        model_root = config.get("paths", {}).get("model_root")
        try:
            _load_faster_whisper_model(
                spec["model_size"], run_device, compute_type, model_root, worker_count
            )
        except Exception as exc:  # noqa: BLE001 - keep weak evidence and diagnose setup failure.
            state.update(status="failed", error=f"model setup: {type(exc).__name__}: {exc}", updated_at=_stamp())
            _write_state(state_path, state)
            print(state["error"], file=sys.stderr, flush=True)
            return 2

    index_by_id = {str(task["task_id"]): index for index, task in enumerate(tasks, 1)}
    for task in pending_tasks:
        if _is_resume_srt_usable(Path(task["srt_path"])):
            task_results[str(task["task_id"])] = {
                "task_id": str(task["task_id"]),
                "source_name": task["source_name"],
                "status": "already_usable",
                "reason": "",
                "elapsed_seconds": 0.0,
                "finished_at": _stamp(),
            }
    pending_tasks = [task for task in pending_tasks if str(task["task_id"]) not in task_results]
    state.update(task_results=task_results, processed_task_count=len(task_results), updated_at=_stamp())
    _write_state(state_path, state)

    invocation_started = time.monotonic()
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(_transcribe_task, task, spec, config, args.device, worker_count): task
            for task in pending_tasks
        }
        for future in as_completed(futures):
            task = futures[future]
            result = future.result()
            transcription = result["transcription"]
            reason = str(result["reason"] or "")
            if not reason and transcription is not None:
                write_srt(task["srt_path"], transcription.get("segments") or [])
                status = "replaced"
            else:
                status = "still_low_quality" if not reason.startswith("exception:") else "failed"
            task_id = str(task["task_id"])
            task_results[task_id] = {
                "task_id": task_id,
                "source_name": task["source_name"],
                "status": status,
                "reason": reason,
                "started_at": result["started_at"],
                "finished_at": result["finished_at"],
                "elapsed_seconds": result["elapsed_seconds"],
            }
            state.update(
                task_results=task_results,
                processed_task_count=len(task_results),
                updated_at=_stamp(),
            )
            _write_state(state_path, state)
            print(
                f"[{index_by_id[task_id]}/{len(tasks)}] start={result['started_at']} "
                f"end={result['finished_at']} elapsed={result['elapsed_seconds']}s "
                f"{task['source_name']} {status}: {reason or '通过质量检查并替换 SRT'}",
                flush=True,
            )

    elapsed = round(time.monotonic() - invocation_started, 1)
    replaced_count = sum(1 for result in task_results.values() if result.get("status") == "replaced")
    still_low_count = sum(1 for result in task_results.values() if result.get("status") == "still_low_quality")
    failed_count = sum(1 for result in task_results.values() if result.get("status") == "failed")
    state.update(
        status="completed",
        updated_at=_stamp(),
        finished_at=_stamp(),
        elapsed_seconds=elapsed,
        processed_task_count=len(task_results),
        replacement_count=replaced_count,
        still_low_quality_count=still_low_count,
        failed_count=failed_count,
    )
    _write_state(state_path, state)
    print(
        f"=== 补录完成：替换 {replaced_count}/{len(tasks)}，仍低质量 {still_low_count}，"
        f"异常 {failed_count}，用时 {elapsed}s，并发={worker_count} ===",
        flush=True,
    )
    _release_cuda_resources(args.device)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
