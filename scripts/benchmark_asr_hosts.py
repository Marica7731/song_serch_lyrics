"""Benchmark one sequential ASR worker on Windows, Mac, and WDC.

Remote hosts use a single SSH session whose trap removes the task directory,
runtime, model, caches, inputs, outputs, and empty task root on every exit path.
Only anonymized WAV copies leave Windows.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.transcribe.distributed import _safe_extract_tar, _ssh_base  # noqa: E402
from scripts.materialize_edl_audio_slices import _send_to_recycle_bin  # noqa: E402


@dataclass(frozen=True)
class RemoteHost:
    label: str
    ssh_host: str
    backend: str
    model: str
    package: str
    task_root: str
    cpu_threads: int = 1


REMOTE_HOSTS = (
    RemoteHost(
        label="mac",
        ssh_host="daily-song-list-mac",
        backend="mlx_whisper",
        model="mlx-community/whisper-small-mlx",
        package="mlx-whisper==0.4.3",
        task_root="/Users/be/codex-temp/song-serch-lyrics-benchmarks",
    ),
    RemoteHost(
        label="wdc",
        ssh_host="vps-wdc",
        backend="faster_whisper",
        model="small",
        package="faster-whisper==1.2.1",
        task_root="/tmp/song-serch-lyrics-benchmarks",
        cpu_threads=4,
    ),
)


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as source:
        rate = source.getframerate()
        if source.getnchannels() != 1 or source.getsampwidth() != 2 or rate != 16_000:
            raise ValueError(f"benchmark requires 16 kHz mono PCM16 WAV: {path}")
        return source.getnframes() / rate if rate else 0.0


def inventory_wavs(root: Path) -> list[tuple[Path, float]]:
    values: list[tuple[Path, float]] = []
    for path in root.rglob("*.wav"):
        if path.is_file():
            values.append((path.resolve(), wav_duration(path)))
    if len(values) < 3:
        raise ValueError(f"need at least three WAV files under {root}, found {len(values)}")
    return sorted(values, key=lambda item: (item[1], str(item[0])))


def select_quantile_samples(
    inventory: list[tuple[Path, float]],
    quantiles: tuple[float, ...] = (0.25, 0.5, 0.75),
) -> list[tuple[Path, float]]:
    selected: list[tuple[Path, float]] = []
    used: set[Path] = set()
    for quantile in quantiles:
        target = round((len(inventory) - 1) * quantile)
        candidates = sorted(
            range(len(inventory)),
            key=lambda index: (abs(index - target), index),
        )
        for index in candidates:
            item = inventory[index]
            if item[0] not in used:
                selected.append(item)
                used.add(item[0])
                break
    return selected


def _manifest(samples: list[Path], host: RemoteHost) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "backend": host.backend,
        "model": host.model,
        "language": "auto",
        "cpu_threads": host.cpu_threads,
        "items": [
            {"name": path.name, "input": f"audio/{path.name}"}
            for path in samples
        ],
    }


def _remote_paths(host: RemoteHost, job_id: str) -> tuple[str, str]:
    if not job_id.isalnum() or len(job_id) != 16:
        raise ValueError("invalid benchmark job id")
    expected_root = {
        "mac": "/Users/be/codex-temp/song-serch-lyrics-benchmarks",
        "wdc": "/tmp/song-serch-lyrics-benchmarks",
    }[host.label]
    if host.task_root.rstrip("/") != expected_root:
        raise ValueError(f"unsafe benchmark root for {host.label}: {host.task_root}")
    task_root = expected_root
    task_dir = f"{task_root}/asr-benchmark-{job_id}"
    return task_root, task_dir


def _remote_command(host: RemoteHost, job_id: str) -> str:
    task_root, task_dir = _remote_paths(host, job_id)
    package = shlex.quote(host.package)
    return (
        "set -eu; "
        f"root={shlex.quote(task_root)}; task={shlex.quote(task_dir)}; "
        "cleanup(){ rm -rf -- \"$task\"; rmdir \"$root\" 2>/dev/null || true; }; "
        "trap cleanup EXIT HUP INT TERM; "
        "mkdir -p \"$task\"; cd \"$task\"; cat > input.tar; tar -xf input.tar; "
        "mkdir -p output home hf cache tmp pycache pip-cache mlx-cache torch-cache; "
        "export HOME=\"$task/home\" HF_HOME=\"$task/hf\" "
        "HUGGINGFACE_HUB_CACHE=\"$task/hf/hub\" TRANSFORMERS_CACHE=\"$task/hf/transformers\" "
        "XDG_CACHE_HOME=\"$task/cache\" PIP_CACHE_DIR=\"$task/pip-cache\" "
        "PYTHONPYCACHEPREFIX=\"$task/pycache\" TMPDIR=\"$task/tmp\" "
        "MLX_METAL_CACHE_DIR=\"$task/mlx-cache\" TORCH_HOME=\"$task/torch-cache\" "
        "PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1; "
        "set +e; "
        "(python3 -m venv \"$task/venv\" && "
        "\"$task/venv/bin/python\" -m pip install --no-cache-dir --disable-pip-version-check "
        f"--no-input {package} && "
        "\"$task/venv/bin/python\" worker.py --manifest manifest.json "
        "--output output/result.json) >output/run.stdout.log 2>output/run.stderr.log; "
        "code=$?; set -e; tar -cf - output; exit $code"
    )


def _cleanup_remote(host: RemoteHost, job_id: str) -> bool:
    task_root, task_dir = _remote_paths(host, job_id)
    command = (
        f"rm -rf -- {shlex.quote(task_dir)}; "
        f"rmdir {shlex.quote(task_root)} 2>/dev/null || true; "
        f"test ! -e {shlex.quote(task_dir)}; test ! -e {shlex.quote(task_root)}"
    )
    completed = subprocess.run(
        [*_ssh_base(host.ssh_host, 8), command],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )
    return completed.returncode == 0


def run_remote(
    host: RemoteHost,
    samples: list[Path],
    worker: Path,
    staging: Path,
    job_id: str,
) -> dict[str, Any]:
    host_stage = staging / host.label
    host_stage.mkdir(parents=True, exist_ok=True)
    manifest = _manifest(samples, host)
    manifest_path = host_stage / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    input_tar = host_stage / "input.tar"
    with tarfile.open(input_tar, "w") as archive:
        archive.add(manifest_path, arcname="manifest.json")
        archive.add(worker, arcname="worker.py")
        for sample in samples:
            archive.add(sample, arcname=f"audio/{sample.name}", recursive=False)
    result_tar = host_stage / "result.tar"
    started = time.monotonic()
    completed: subprocess.CompletedProcess | None = None
    cleanup_verified = False
    try:
        with input_tar.open("rb") as source, result_tar.open("wb") as destination:
            completed = subprocess.run(
                [*_ssh_base(host.ssh_host, 8), _remote_command(host, job_id)],
                stdin=source,
                stdout=destination,
                stderr=subprocess.PIPE,
                timeout=3600,
                check=False,
            )
    finally:
        cleanup_verified = _cleanup_remote(host, job_id)
    end_to_end = time.monotonic() - started
    extracted = host_stage / "returned"
    if result_tar.is_file() and result_tar.stat().st_size > 0:
        _safe_extract_tar(result_tar, extracted)
    result_path = extracted / "output" / "result.json"
    stderr_tail = (
        completed.stderr.decode("utf-8", errors="replace").strip()[-1500:]
        if completed is not None
        else ""
    )
    if completed is None or completed.returncode != 0 or not result_path.is_file():
        log_path = extracted / "output" / "run.stderr.log"
        log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:] if log_path.is_file() else ""
        raise RuntimeError(
            f"{host.label} benchmark failed: return_code="
            f"{completed.returncode if completed is not None else -1} "
            f"cleanup_verified={cleanup_verified} ssh={stderr_tail} worker={log_tail}"
        )
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result.update(
        {
            "host": host.label,
            "end_to_end_seconds": round(end_to_end, 3),
            "cleanup_verified": cleanup_verified,
            "return_code": completed.returncode,
            "runtime_retention": "zero_remote_residue",
        }
    )
    if not cleanup_verified:
        raise RuntimeError(f"{host.label} benchmark completed but remote cleanup was not verified")
    return result


def run_windows(samples: list[Path], model_root: Path) -> dict[str, Any]:
    started = time.monotonic()
    imported_at = time.monotonic()
    from faster_whisper import WhisperModel

    import_seconds = time.monotonic() - imported_at
    model_started = time.monotonic()
    model = WhisperModel(
        "small",
        device="cuda",
        compute_type="float16",
        download_root=str(model_root),
        num_workers=1,
    )
    model_load_seconds = time.monotonic() - model_started
    items: list[dict[str, Any]] = []
    for path in samples:
        item_started = time.monotonic()
        segments, info = model.transcribe(
            str(path),
            language=None,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        text = " ".join(segment.text.strip() for segment in segments if segment.text.strip())
        items.append(
            {
                "name": path.name,
                "audio_seconds": round(wav_duration(path), 3),
                "elapsed_seconds": round(time.monotonic() - item_started, 3),
                "text_characters": len(text),
                "language": str(getattr(info, "language", "auto")),
            }
        )
    return {
        "host": "windows",
        "backend": "faster_whisper",
        "model": "small",
        "device": "cuda",
        "compute_type": "float16",
        "import_seconds": round(import_seconds, 3),
        "model_load_seconds": round(model_load_seconds, 3),
        "worker_seconds": round(time.monotonic() - started, 3),
        "end_to_end_seconds": round(time.monotonic() - started, 3),
        "cleanup_verified": True,
        "return_code": 0,
        "runtime_retention": "windows_persistent_model_allowed",
        "items": items,
    }


def summarize_host(result: dict[str, Any]) -> dict[str, Any]:
    items = list(result.get("items") or [])
    audio_seconds = sum(float(item["audio_seconds"]) for item in items)
    item_seconds = sum(float(item["elapsed_seconds"]) for item in items)
    steady_items = items[1:] if len(items) > 1 else items
    steady_audio = sum(float(item["audio_seconds"]) for item in steady_items)
    steady_seconds = sum(float(item["elapsed_seconds"]) for item in steady_items)
    steady_rate = steady_audio / steady_seconds if steady_seconds > 0 else 0.0
    end_to_end = float(result["end_to_end_seconds"])
    effective_rate = audio_seconds / end_to_end if end_to_end > 0 else 0.0
    estimated_startup = max(0.0, end_to_end - (audio_seconds / steady_rate if steady_rate > 0 else 0.0))
    return {
        "audio_seconds": round(audio_seconds, 3),
        "item_seconds": round(item_seconds, 3),
        "end_to_end_seconds": round(end_to_end, 3),
        "steady_audio_per_wall_second": round(steady_rate, 4),
        "effective_audio_per_wall_second": round(effective_rate, 4),
        "estimated_fixed_startup_seconds": round(estimated_startup, 3),
        "cleanup_verified": bool(result.get("cleanup_verified")),
    }


def allocate_by_predicted_finish(
    durations: list[float],
    summaries: dict[str, dict[str, Any]],
    hosts: tuple[str, ...],
) -> dict[str, Any]:
    assignments: dict[str, list[float]] = {host: [] for host in hosts}
    for duration in sorted(durations, reverse=True):
        def predicted(host: str) -> float:
            summary = summaries[host]
            rate = float(summary["steady_audio_per_wall_second"])
            startup = float(summary["estimated_fixed_startup_seconds"])
            assigned = sum(assignments[host])
            return startup + (assigned + duration) / rate

        target = min(hosts, key=lambda host: (predicted(host), host))
        assignments[target].append(duration)
    rows: dict[str, Any] = {}
    for host in hosts:
        seconds = sum(assignments[host])
        summary = summaries[host]
        finish = (
            float(summary["estimated_fixed_startup_seconds"])
            + seconds / float(summary["steady_audio_per_wall_second"])
            if assignments[host]
            else 0.0
        )
        rows[host] = {
            "tasks": len(assignments[host]),
            "audio_seconds": round(seconds, 3),
            "audio_hours": round(seconds / 3600.0, 3),
            "predicted_finish_seconds": round(finish, 3),
        }
    return {
        "hosts": list(hosts),
        "assignments": rows,
        "predicted_makespan_seconds": round(max(row["predicted_finish_seconds"] for row in rows.values()), 3),
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# ASR 单 worker 三机基准",
        "",
        f"- 时间：{report['created_at']}",
        f"- 样本：现有 {report['population']['count']} 个 WAV 的 25%/50%/75% 时长分位，共 {report['sample_audio_seconds']:.1f} 秒",
        "- 口径：每台机器同时 1 个 ASR worker；设备内部可正常使用 GPU/Metal/CPU 核心。Mac/WDC 每批冷启动且远端零残留。",
        "",
        "| 主机 | 后端 | 样本墙钟秒 | 稳态倍率（音频秒/墙钟秒） | 含冷启动有效倍率 | 估算固定启动秒 | 清理 |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for host in ("windows", "mac", "wdc"):
        raw = report["hosts"][host]
        summary = report["summaries"][host]
        lines.append(
            f"| {host} | {raw['backend']} / {raw['model']} | {summary['end_to_end_seconds']:.1f} | "
            f"{summary['steady_audio_per_wall_second']:.3f}x | "
            f"{summary['effective_audio_per_wall_second']:.3f}x | "
            f"{summary['estimated_fixed_startup_seconds']:.1f} | "
            f"{'OK' if summary['cleanup_verified'] else 'FAIL'} |"
        )
    lines.extend(["", "## 当前 309 WAV 的单 worker 分配", ""])
    for scenario in report["allocation_scenarios"]:
        lines.append(
            f"### {' + '.join(scenario['hosts'])}：预计 {scenario['predicted_makespan_seconds'] / 60:.1f} 分钟"
        )
        lines.append("")
        for host, row in scenario["assignments"].items():
            lines.append(
                f"- {host}: {row['tasks']} 段，{row['audio_hours']:.3f} 小时音频，预计 {row['predicted_finish_seconds'] / 60:.1f} 分钟"
            )
        lines.append("")
    lines.extend(
        [
            "## 约束",
            "",
            "- 分配按音频时长，不按歌曲条数硬切；使用最长任务优先并最小化预测完成时间。",
            "- 远端固定启动成本来自单次 venv、包和模型下载；因为要求零残留，每批都会重新发生。",
            "- 该结果只适用于本次硬件、网络、small 模型和现有切片分布；变更模型或并发后必须重测。",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wav-root", type=Path, required=True)
    parser.add_argument("--model-root", type=Path, default=Path("D:/music_id_models"))
    parser.add_argument("--work-root", type=Path, default=Path("E:/clip/_asr_work"))
    parser.add_argument("--output-json", type=Path, required=True)
    parser.add_argument("--output-md", type=Path, required=True)
    args = parser.parse_args()

    inventory = inventory_wavs(args.wav_root.resolve())
    selected = select_quantile_samples(inventory)
    job_id = secrets.token_hex(8)
    staging = args.work_root.resolve() / f"_asr_benchmark_{job_id}"
    sample_root = staging / "samples"
    sample_root.mkdir(parents=True, exist_ok=False)
    samples: list[Path] = []
    for index, (source, _duration) in enumerate(selected, 1):
        target = sample_root / f"sample_{index:02d}.wav"
        shutil.copy2(source, target)
        samples.append(target)
    print(
        "BENCHMARK_SAMPLES "
        + " ".join(f"{path.name}={wav_duration(path):.1f}s" for path in samples),
        flush=True,
    )
    worker = Path(__file__).resolve().with_name("remote_asr_benchmark_worker.py")
    started = time.monotonic()
    results: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {
                executor.submit(run_windows, samples, args.model_root.resolve()): "windows",
            }
            for host in REMOTE_HOSTS:
                futures[executor.submit(run_remote, host, samples, worker, staging, job_id)] = host.label
            for future in as_completed(futures):
                label = futures[future]
                try:
                    results[label] = future.result()
                    print(
                        f"BENCHMARK_HOST_OK host={label} "
                        f"seconds={results[label]['end_to_end_seconds']}",
                        flush=True,
                    )
                except Exception as exc:  # noqa: BLE001 - preserve other host measurements.
                    errors[label] = f"{type(exc).__name__}: {exc}"
                    print(f"BENCHMARK_HOST_FAILED host={label} error={errors[label]}", flush=True)
        if errors:
            raise RuntimeError(json.dumps(errors, ensure_ascii=False))
        summaries = {host: summarize_host(result) for host, result in results.items()}
        durations = [duration for _path, duration in inventory]
        scenarios = [
            allocate_by_predicted_finish(durations, summaries, ("windows",)),
            allocate_by_predicted_finish(durations, summaries, ("windows", "mac")),
            allocate_by_predicted_finish(durations, summaries, ("windows", "mac", "wdc")),
        ]
        report = {
            "schema_version": 1,
            "created_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "method": "one sequential ASR worker per host; device libraries may use normal hardware cores",
            "population": {
                "count": len(inventory),
                "audio_seconds": round(sum(duration for _path, duration in inventory), 3),
            },
            "samples": [
                {"name": path.name, "audio_seconds": round(wav_duration(path), 3)}
                for path in samples
            ],
            "sample_audio_seconds": round(sum(wav_duration(path) for path in samples), 3),
            "wall_seconds": round(time.monotonic() - started, 3),
            "hosts": results,
            "summaries": summaries,
            "allocation_scenarios": scenarios,
            "remote_zero_residue_verified": all(
                bool(results[label].get("cleanup_verified")) for label in ("mac", "wdc")
            ),
        }
    finally:
        if staging.exists():
            _send_to_recycle_bin(staging)
    report["windows_staging_recycled"] = not staging.exists()
    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_md.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    args.output_md.write_text(render_markdown(report), encoding="utf-8", newline="\n")
    print(
        f"ASR_HOST_BENCHMARK_OK seconds={report['wall_seconds']} "
        f"remote_zero_residue={report['remote_zero_residue_verified']} "
        f"json={args.output_json.resolve()} md={args.output_md.resolve()}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
