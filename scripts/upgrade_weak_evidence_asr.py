"""Re-transcribe terminal low-quality slices with a stronger model.

The full-folder flow retries low-quality transcriptions with a bounded
``openai_whisper:small`` fallback; slices that still fail are kept as weak
evidence.  This script re-runs exactly those slices with a stronger model
(default ``faster_whisper:large-v3``) and, when the result passes the same
quality gate, atomically replaces the primary SRT so downstream prompts pick
up the improved transcript.

Usage:
    python scripts\\upgrade_weak_evidence_asr.py --work-root E:\\clip\\_asr_work\\a
    python scripts\\upgrade_weak_evidence_asr.py --work-root ... --model faster_whisper:large-v3 --device cuda
"""

from __future__ import annotations

import argparse
import gc
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_config, override_config
from app.transcribe.multi_model import (
    _is_resume_srt_usable,
    _low_quality_transcription_reason,
    _transcribe_with_spec,
    parse_model_specs,
    write_srt,
)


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
    args = parser.parse_args(argv)

    work_root = args.work_root.resolve()
    manifest_path = work_root / "distributed_asr_run.json"
    if not manifest_path.is_file():
        print(f"找不到运行清单: {manifest_path}", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    weak_ids = set(manifest.get("low_quality_evidence_task_ids") or [])
    required = manifest.get("required_tasks") or []
    tasks = [task for task in required if task["task_id"] in weak_ids]
    if not tasks:
        print("没有需要升级的弱证据切片")
        return 0
    if args.limit:
        tasks = tasks[: args.limit]
    spec = parse_model_specs(args.model)[0]
    config = load_config(args.config)
    config = override_config(config, {"asr": {"language": args.language}})

    replaced: list[str] = []
    failed: list[tuple[str, str]] = []
    started_at = time.monotonic()
    for index, task in enumerate(tasks, 1):
        if _is_resume_srt_usable(Path(task["srt_path"])):
            # 上一轮升级已救回（SRT 已通过质量门），无需重复转写。
            print(
                f"[{index}/{len(tasks)}] {task['source_name']} 已可用，跳过",
                flush=True,
            )
            continue
        print(
            f"[{index}/{len(tasks)}] {task['source_name']} 用 {args.model} 补转录…",
            flush=True,
        )
        try:
            transcription = _transcribe_with_spec(
                task["file_path"],
                spec,
                config,
                args.device,
            )
        except Exception as exc:  # noqa: BLE001 - per-slice failure is retained.
            failed.append((task["source_name"], f"exception: {type(exc).__name__}: {exc}"))
            continue
        reason = _low_quality_transcription_reason(transcription)
        if reason:
            failed.append((task["source_name"], f"仍低质量: {reason}"))
            print(f"  仍低质量（{reason}），保留原弱证据", flush=True)
            continue
        write_srt(task["srt_path"], transcription.get("segments") or [])
        replaced.append(task["source_name"])
        print(f"  替换成功：{task['srt_path']}", flush=True)

    elapsed = round(time.monotonic() - started_at, 1)
    print(f"=== 升级结果：替换 {len(replaced)}/{len(tasks)}，用时 {elapsed}s ===")
    for name, why in failed:
        print(f"  仍失败 {name}: {why}")
    _release_cuda_resources(args.device)
    print(f"补转录运行时资源已清理：device={args.device}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
