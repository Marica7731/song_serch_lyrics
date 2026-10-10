from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

MATERIALIZED_AUDIO_MANIFEST = "materialized_audio_slices.json"
SLICE_PREFIX_RE = re.compile(r"^(V1-\d{4})_", re.IGNORECASE)


def _path_key(value: str | Path) -> str:
    return os.path.normcase(str(Path(value).expanduser().resolve()))


def load_materialized_audio_slice_index(work_root: str | Path) -> tuple[dict[str, dict[str, Any]], str]:
    manifest_path = Path(work_root) / MATERIALIZED_AUDIO_MANIFEST
    if not manifest_path.is_file():
        return {}, "materialized_audio_manifest_missing"
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}, "materialized_audio_manifest_unreadable"

    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}, "materialized_audio_manifest_invalid"

    index: dict[str, dict[str, Any]] = {}
    ambiguous: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        output = str(row.get("output") or "").strip()
        source = str(row.get("source") or "").strip()
        video_id = str(row.get("video_id") or "").strip()
        if not output or not source or not video_id:
            continue
        key = _path_key(output)
        if key in index:
            ambiguous.add(key)
        else:
            index[key] = row
    for key in ambiguous:
        index.pop(key, None)
    status = "loaded" if index else "materialized_audio_manifest_empty"
    return index, status


def resolve_rendered_clip(
    audio_path: str | Path,
    video_id: str,
    slice_index: dict[str, dict[str, Any]],
    render_output_root: str | Path | None,
) -> tuple[str, str]:
    if not render_output_root:
        return "", "render_output_root_missing"
    row = slice_index.get(_path_key(audio_path))
    if not row:
        return "", "audio_slice_not_mapped"
    if str(row.get("video_id") or "") != video_id:
        return "", "video_id_mismatch"

    source = Path(str(row.get("source") or ""))
    if not source.name or video_id not in source.name:
        return "", "source_identity_mismatch"
    match = SLICE_PREFIX_RE.match(Path(audio_path).name)
    if not match:
        return "", "audio_slice_name_unrecognized"

    render_root = Path(render_output_root).expanduser()
    source_folder = render_root / source.stem
    rendered_path = source_folder / f"{match.group(1)}_{source.stem}.mp4"
    if not rendered_path.is_file():
        return str(rendered_path), "rendered_slice_missing"
    return str(rendered_path.resolve()), "matched_exact_source_and_slice"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _now_local() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _select_ocr_screenshots(screenshots: list[str], max_images: int) -> list[str]:
    limit = max(1, int(max_images))
    if len(screenshots) <= limit:
        return screenshots
    if limit == 1:
        return screenshots[:1]
    if limit == 2:
        return [screenshots[0], screenshots[-1]]

    early_count = min(4, limit - 2, len(screenshots))
    selected_indices = set(range(early_count))
    remaining = min(limit - early_count, len(screenshots) - early_count)
    span = len(screenshots) - early_count - 1
    for sample_number in range(1, remaining + 1):
        selected_indices.add(early_count + round(sample_number * span / remaining))
    for index in range(len(screenshots)):
        if len(selected_indices) >= limit:
            break
        selected_indices.add(index)
    return [screenshots[index] for index in sorted(selected_indices)[:limit]]


def write_low_quality_visual_evidence(
    tasks: list[dict[str, Any]],
    low_quality_task_ids: set[str],
    *,
    config: dict[str, Any],
) -> dict[str, Any]:
    selected = [task for task in tasks if str(task.get("task_id") or "") in low_quality_task_ids]
    screenshot_config = config.get("screenshots", {}) if isinstance(config, dict) else {}
    screenshots_enabled = bool(screenshot_config.get("enabled", False))
    ocr_enabled = bool(screenshot_config.get("ocr_enabled", True))
    max_samples = max(1, int(screenshot_config.get("max_samples", 12)))
    ocr_max_images = max(1, int(screenshot_config.get("ocr_max_images", 6)))
    interval_sec = max(1, int(screenshot_config.get("interval_sec", 40)))
    model_root = (config.get("paths") or {}).get("model_root") if isinstance(config, dict) else None
    sampling_config = {
        "interval_sec": interval_sec,
        "max_samples": max_samples,
        "ocr_enabled": ocr_enabled,
        "ocr_max_images": ocr_max_images,
        "model_root": str(model_root or ""),
    }
    try:
        from app.media.video_screenshots import extract_video_screenshots
        from app.ocr.easyocr_runner import extract_image_ocr_texts

        dependency_error = ""
    except Exception as exc:  # noqa: BLE001 - optional visual processing must not break audio ASR.
        extract_video_screenshots = None
        extract_image_ocr_texts = None
        dependency_error = f"{type(exc).__name__}: {exc}"
    summary: dict[str, Any] = {
        "status": "complete",
        "selected_low_quality_slices": len(selected),
        "matched_rendered_slices": 0,
        "screenshot_count": 0,
        "ocr_text_count": 0,
        "failed_slices": 0,
        "unavailable_slices": 0,
        "no_ocr_text_slices": 0,
        "visual_warning_slices": 0,
        "ocr_error_count": 0,
        "sampling_config": sampling_config,
        "started_at": _now_local(),
        "items": [],
    }

    for task in selected:
        audio_path = Path(str(task.get("file_path") or ""))
        attempt_started_at = _now_local()
        sidecar_path = Path(task["artifact_root"]) / "visual_evidence" / f"{audio_path.stem}.json"
        rendered_path = str(task.get("visual_path") or "")
        rendered_status = str(task.get("visual_status") or "rendered_slice_unavailable")
        item: dict[str, Any] = {
            "task_id": str(task.get("task_id") or ""),
            "video_id": str(task.get("video_id") or ""),
            "audio_slice": audio_path.name,
            "rendered_video": rendered_path,
            "rendered_video_status": rendered_status,
            "status": "not_started",
            "started_at": attempt_started_at,
            "screenshot_paths": [],
            "ocr_texts": [],
            "ocr_errors": [],
            "ocr_screenshot_paths": [],
        }
        print(
            f"[{item['started_at']}] visual-evidence-start video_id={item['video_id']} "
            f"slice={item['audio_slice']} rendered_status={rendered_status}",
            flush=True,
        )

        if not rendered_path or not Path(rendered_path).is_file():
            item["status"] = rendered_status
        elif not screenshots_enabled:
            item["status"] = "screenshots_disabled"
        elif dependency_error:
            item["status"] = "visual_dependencies_unavailable"
            item["error"] = dependency_error
        else:
            try:
                rendered_stat = Path(rendered_path).stat()
                cached: dict[str, Any] = {}
                if sidecar_path.is_file():
                    try:
                        cached = json.loads(sidecar_path.read_text(encoding="utf-8-sig"))
                    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                        cached = {}
                cache_matches = (
                    isinstance(cached, dict)
                    and cached.get("task_id") == item["task_id"]
                    and cached.get("rendered_video") == rendered_path
                    and cached.get("rendered_video_size") == rendered_stat.st_size
                    and cached.get("rendered_video_mtime_ns") == rendered_stat.st_mtime_ns
                    and cached.get("sampling_config") == sampling_config
                    and cached.get("status") in {
                        "complete",
                        "complete_no_ocr_text",
                        "complete_with_ocr_warnings",
                    }
                    and isinstance(cached.get("screenshot_paths"), list)
                    and isinstance(cached.get("ocr_screenshot_paths"), list)
                    and isinstance(cached.get("ocr_texts"), list)
                    and isinstance(cached.get("ocr_errors", []), list)
                )
                if cache_matches:
                    item = cached
                    item["started_at"] = attempt_started_at
                    item["evidence_created_at"] = cached.get("evidence_created_at") or cached.get("finished_at")
                    item["cache_reused"] = True
                else:
                    shots = extract_video_screenshots(
                        rendered_path,
                        sidecar_path.parent / audio_path.stem / "frames",
                        interval_sec=interval_sec,
                        max_samples=max_samples,
                    )
                    item["screenshot_paths"] = shots
                    ocr_screenshots = _select_ocr_screenshots(shots, ocr_max_images)
                    item["ocr_screenshot_paths"] = ocr_screenshots
                    item["rendered_video_size"] = rendered_stat.st_size
                    item["rendered_video_mtime_ns"] = rendered_stat.st_mtime_ns
                    item["sampling_config"] = sampling_config
                    if ocr_enabled and shots:
                        ocr_errors: list[str] = []
                        item["ocr_texts"] = extract_image_ocr_texts(
                            ocr_screenshots,
                            model_root=model_root,
                            max_texts=16,
                            gpu=False,
                            errors=ocr_errors,
                        )
                        item["ocr_errors"] = ocr_errors
                        item["ocr_status"] = (
                            "complete_with_warnings"
                            if ocr_errors and item["ocr_texts"]
                            else "failed"
                            if ocr_errors
                            else "complete"
                            if item["ocr_texts"]
                            else "complete_no_text"
                        )
                    elif not ocr_enabled:
                        item["ocr_status"] = "disabled"
                        item["status"] = "ocr_disabled"
                    else:
                        item["ocr_status"] = "no_screenshots"
                        item["status"] = "no_screenshots"
                    if ocr_enabled and shots:
                        item["status"] = (
                            "complete_with_ocr_warnings"
                            if item["ocr_errors"] and item["ocr_texts"]
                            else "visual_ocr_failed"
                            if item["ocr_errors"]
                            else "complete"
                            if item["ocr_texts"]
                            else "complete_no_ocr_text"
                        )
                    item["evidence_created_at"] = _now_local()
                    item["cache_reused"] = False
            except Exception as exc:  # noqa: BLE001 - visual evidence must never fail audio ASR.
                item["status"] = "visual_processing_failed"
                item["error"] = f"{type(exc).__name__}: {exc}"

        item["finished_at"] = _now_local()
        try:
            _atomic_write_json(sidecar_path, item)
        except Exception as exc:  # noqa: BLE001 - optional evidence persistence must not fail audio recognition.
            item["status"] = "sidecar_write_failed"
            item["error"] = f"{type(exc).__name__}: {exc}"
        summary["items"].append(
            {
                "video_id": item.get("video_id", ""),
                "audio_slice": item.get("audio_slice", ""),
                "started_at": item.get("started_at", ""),
                "finished_at": item.get("finished_at", ""),
                "status": item.get("status", ""),
                "cache_reused": bool(item.get("cache_reused", False)),
                "screenshot_count": len(item.get("screenshot_paths") or []),
                "ocr_screenshot_count": len(item.get("ocr_screenshot_paths") or []),
                "ocr_text_count": len(item.get("ocr_texts") or []),
                "ocr_error_count": len(item.get("ocr_errors") or []),
                "sidecar": str(sidecar_path.resolve()),
            }
        )
        if item.get("rendered_video_status") == "matched_exact_source_and_slice":
            summary["matched_rendered_slices"] += 1
        summary["screenshot_count"] += len(item.get("screenshot_paths") or [])
        if item.get("status") in {"visual_processing_failed", "visual_ocr_failed", "sidecar_write_failed"}:
            summary["failed_slices"] += 1
        elif item.get("status") == "complete_with_ocr_warnings":
            summary["visual_warning_slices"] += 1
        elif item.get("status") not in {"complete", "complete_no_ocr_text"}:
            summary["unavailable_slices"] += 1
        if item.get("status") == "complete_no_ocr_text":
            summary["no_ocr_text_slices"] += 1
        summary["ocr_error_count"] += len(item.get("ocr_errors") or [])
        summary["ocr_text_count"] += len(item.get("ocr_texts") or [])
        print(
            f"[{item['finished_at']}] visual-evidence video_id={item.get('video_id')} "
            f"slice={item.get('audio_slice')} status={item.get('status')} "
            f"screenshots={len(item.get('screenshot_paths') or [])} "
            f"ocr_screenshots={len(item.get('ocr_screenshot_paths') or [])} "
            f"ocr_texts={len(item.get('ocr_texts') or [])} "
            f"ocr_errors={len(item.get('ocr_errors') or [])}",
            flush=True,
        )

    if summary["failed_slices"]:
        summary["status"] = "complete_with_visual_failures"
    elif summary["unavailable_slices"]:
        summary["status"] = "complete_with_visual_gaps"
    elif summary["visual_warning_slices"]:
        summary["status"] = "complete_with_visual_warnings"
    elif summary["no_ocr_text_slices"]:
        summary["status"] = "complete_without_ocr_matches"
    summary["finished_at"] = _now_local()
    print(
        f"[{summary['finished_at']}] visual-evidence-summary status={summary['status']} "
        f"selected={summary['selected_low_quality_slices']} matched={summary['matched_rendered_slices']} "
        f"screenshots={summary['screenshot_count']} ocr_texts={summary['ocr_text_count']} "
        f"unavailable={summary['unavailable_slices']} visual_warnings={summary['visual_warning_slices']} "
        f"ocr_errors={summary['ocr_error_count']} failed={summary['failed_slices']}",
        flush=True,
    )
    return summary
