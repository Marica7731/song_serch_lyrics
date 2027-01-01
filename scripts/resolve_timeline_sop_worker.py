from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any


VIDEO_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")
SOURCE_DATE_RE = re.compile(r"\[(\d{4}-\d{2}-\d{2})\]\[([A-Za-z0-9_-]{11})\]")
RENDER_TIMEOUT_SECONDS = 12 * 60 * 60
POLL_SECONDS = 15


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1)


def _write_event(path: Path, *, started_monotonic: float, lane: str, state: str, detail: str = "") -> None:
    event = {
        "timestamp": _stamp(),
        "elapsed_seconds": round(time.monotonic() - started_monotonic, 3),
        "lane": lane,
        "state": state,
        "detail": detail,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        handle.flush()
    print(
        f"[{event['timestamp']}] +{event['elapsed_seconds']:.1f}s "
        f"[{lane}] {state} | {detail}",
        flush=True,
    )


def _job_values(jobs: Any) -> list[dict[str, Any]]:
    if isinstance(jobs, dict):
        values = list(jobs.values())
    elif isinstance(jobs, list):
        values = jobs
    else:
        values = []
    return [item for item in values if isinstance(item, dict)]


def _resolve_sources(run_root: Path) -> list[dict[str, Any]]:
    from app.songfind.comment_precheck import (
        _group_all_timeline_pairs,
        _load_ignored_edl_events,
        _resolve_timeline_pairs,
    )

    pairs = _resolve_timeline_pairs(run_root, None, None)
    if not pairs:
        raise RuntimeError("Resolve exported ALE/EDL files, but the existing parser found no same-stem pair")
    grouped = _group_all_timeline_pairs(
        pairs,
        ignored_edl_events=_load_ignored_edl_events(run_root),
    )
    sources: list[dict[str, Any]] = []
    unknown_events = len(grouped.get("UNKNOWN", []))
    for video_id, events in grouped.items():
        if video_id == "UNKNOWN" or not events:
            continue
        names = list(dict.fromkeys(str(event.source_name or "") for event in events if event.source_name))
        if len(names) != 1:
            raise RuntimeError(
                f"Timeline source {video_id} resolves to {len(names)} distinct source names; refusing to guess"
            )
        source_name = names[0]
        date_match = SOURCE_DATE_RE.search(source_name)
        folder_name = Path(source_name).stem
        sources.append(
            {
                "video_id": video_id,
                "source_name": source_name,
                "folder_name": folder_name,
                "clip_date": date_match.group(1) if date_match else "",
                "expected_count": len(events),
                "event_numbers": [int(event.index) for event in events],
            }
        )
    if not sources:
        raise RuntimeError("Resolve timeline has no source events with an explicit 11-character video ID")
    return sources


def _first_video_item(timeline: Any) -> tuple[Any, str, str, int]:
    best: tuple[Any, str, str, int] | None = None
    for track in range(1, int(timeline.GetTrackCount("video") or 0) + 1):
        for item in timeline.GetItemListInTrack("video", track) or []:
            media = item.GetMediaPoolItem()
            props = media.GetClipProperty() if media else {}
            source_path = str(props.get("File Path") or "") if isinstance(props, dict) else ""
            source_name = str(media.GetName() or "").strip() if media else ""
            date_match = SOURCE_DATE_RE.search(source_path)
            id_match = VIDEO_ID_RE.search(source_path)
            if not source_path or not id_match or not source_name:
                continue
            start_frame = int(item.GetStart())
            if best is None or start_frame < best[3]:
                video_id = date_match.group(2) if date_match else id_match.group(1)
                best = (item, video_id, source_name, start_frame)
    if best is None:
        raise RuntimeError("Could not identify the first timeline video item from its source file name")
    item, video_id, source_name, start_frame = best
    source_stem = Path(source_name).stem
    if video_id not in source_stem:
        raise RuntimeError(
            f"Resolve Source Name {source_name!r} does not contain its source video ID {video_id!r}"
        )
    return item, video_id, source_stem, start_frame


def _timeline_source_items(timeline: Any, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate Resolve clip identities against ALE/EDL without splitting the render job."""
    expected_by_id = {str(item.get("video_id") or ""): item for item in sources}
    counts = {video_id: 0 for video_id in expected_by_id}
    timeline_items: list[dict[str, Any]] = []
    for track in range(1, int(timeline.GetTrackCount("video") or 0) + 1):
        for item in timeline.GetItemListInTrack("video", track) or []:
            media = item.GetMediaPoolItem()
            props = media.GetClipProperty() if media else {}
            source_path = str(props.get("File Path") or "") if isinstance(props, dict) else ""
            source_name = str(media.GetName() or "").strip() if media else ""
            # A named compound clip has no filesystem path. Only accept the
            # explicit Source Name shared by the media pool and the ALE export.
            if not source_path and source_name and isinstance(props, dict) and props.get("File Name") == source_name:
                if any(Path(str(s.get("source_name") or "")).stem == source_name for s in sources):
                    source_path = source_name
            date_match = SOURCE_DATE_RE.search(source_path)
            id_match = VIDEO_ID_RE.search(source_path)
            if not source_path or not id_match or not source_name:
                continue
            video_id = date_match.group(2) if date_match else id_match.group(1)
            source = expected_by_id.get(video_id)
            if source is None:
                raise RuntimeError(f"Timeline clip source {video_id!r} is missing from its ALE/EDL source list")
            expected_name = Path(str(source.get("source_name") or "")).stem
            actual_name = Path(source_name).stem
            if actual_name != expected_name:
                raise RuntimeError(
                    f"Timeline source {video_id!r} name mismatch: Resolve={actual_name!r}, ALE/EDL={expected_name!r}"
                )
            start_frame = int(item.GetStart())
            end_frame = int(item.GetEnd())
            if end_frame <= start_frame:
                raise RuntimeError(
                    f"Timeline clip for {video_id!r} has an invalid frame range {start_frame}:{end_frame}"
                )
            counts[video_id] += 1
            timeline_items.append(
                {
                    "item": item,
                    "video_id": video_id,
                    "source_name": actual_name,
                    "start_frame": start_frame,
                    "end_frame": end_frame,
                }
            )

    for source in sources:
        video_id = str(source.get("video_id") or "")
        expected_count = int(source.get("expected_count") or 0)
        if counts.get(video_id) != expected_count:
            raise RuntimeError(
                f"Timeline clip count for {video_id!r} is {counts.get(video_id, 0)}, "
                f"but ALE/EDL expects {expected_count}"
            )
    timeline_items.sort(key=lambda entry: (entry["start_frame"], entry["end_frame"]))
    return timeline_items


def _render_settings_for_timeline(
    render_output_root: str | Path,
    mark_in: int,
    mark_out: int,
) -> tuple[Path, dict[str, Any]]:
    root = Path(render_output_root).expanduser().resolve()
    target_dir_template = root / "%{Source Name}"
    settings: dict[str, Any] = {
        "SelectAllFrames": False,
        "MarkIn": mark_in,
        "MarkOut": mark_out,
        "TargetDir": str(target_dir_template),
        # Resolve expands Source Name per clip inside this one Individual Clips job.
        # Preserve the 4500 preset's Source Name filename and V1- numbering.
    }
    return target_dir_template, settings


def _verify_render_job(
    job: dict[str, Any] | None,
    status: dict[str, Any],
    *,
    timeline_name: str,
    source_names: list[str],
    expected_target_dir: str,
    acceptable_target_dirs: list[str] | None = None,
) -> list[str]:
    if not job:
        return ["render job readback is missing"]
    expected: dict[str, Any] = {
        "TimelineName": timeline_name,
        "IsExportVideo": True,
        "IsExportAudio": True,
        "RenderMode": "Individual clips",
        "AudioCodec": "flac",
        "AudioBitDepth": 24,
        "AudioSampleRate": 48000,
    }
    mismatches = [
        f"{key}={job.get(key)!r} expected={value!r}"
        for key, value in expected.items()
        if job.get(key) != value
    ]
    output_filename = str(job.get("OutputFilename") or "")
    numbered_prefix = re.match(r"^(V1-\d+_)", output_filename)
    known_source_names = [Path(name).stem for name in source_names if name]
    if not numbered_prefix:
        mismatches.append(
            f"OutputFilename={output_filename!r} does not start with the configured V1-numbered Source Name"
        )
    else:
        remaining_name = output_filename[numbered_prefix.end() :]
        if re.match(r"V1-\d+_", remaining_name):
            mismatches.append(f"OutputFilename={output_filename!r} contains a duplicated V1- clip prefix")
        elif not known_source_names or not any(name in remaining_name for name in known_source_names):
            mismatches.append(
                f"OutputFilename={output_filename!r} does not identify any ALE/EDL Source Name"
            )
    target_dir = str(job.get("TargetDir") or "")
    normalized_target = os.path.normcase(os.path.normpath(target_dir))
    allowed_target_dirs = [expected_target_dir, *(acceptable_target_dirs or [])]
    normalized_allowed = {
        os.path.normcase(os.path.normpath(item))
        for item in allowed_target_dirs
        if item
    }
    if normalized_target not in normalized_allowed:
        mismatches.append(
            f"TargetDir={target_dir!r} expected one of the configured Source Name path readbacks "
            f"{allowed_target_dirs!r}"
        )
    if status.get("JobStatus") != "Ready":
        mismatches.append(f"new render job state is {status.get('JobStatus')!r}, expected 'Ready'")
    return mismatches


def _verify_render_output_files(
    output_root: str | Path,
    sources: list[dict[str, Any]],
    render_started_epoch: float,
    *,
    excluded_event_numbers: set[int] | None = None,
) -> dict[str, Any]:
    root = Path(output_root).expanduser().resolve()
    excluded = {int(value) for value in (excluded_event_numbers or set()) if int(value) > 0}
    checks: list[dict[str, Any]] = []
    for source in sources:
        video_id = str(source.get("video_id") or "")
        source_name = Path(str(source.get("source_name") or "")).stem
        render_expected_count = int(source.get("expected_count") or 0)
        try:
            event_numbers = {
                int(value)
                for value in source.get("event_numbers") or []
                if int(value) > 0
            }
        except (TypeError, ValueError):
            event_numbers = set()
        excluded_for_source = sorted(event_numbers & excluded)
        expected_count = render_expected_count - len(excluded_for_source)
        source_folder = (root / source_name).resolve()
        if source_folder.parent != root:
            raise RuntimeError(f"Source output folder escapes the configured render root: {source_folder}")
        id_pattern = re.compile(rf"\[{re.escape(video_id)}\]")
        name_pattern = re.compile(rf"^V1-\d+_{re.escape(source_name)}$")
        files = sorted(
            (
                path
                for path in source_folder.glob("V1-*.mp4")
                if path.is_file()
                and id_pattern.search(path.stem)
                and path.stat().st_mtime >= render_started_epoch - 2
            ),
            key=lambda path: path.name.casefold(),
        )
        unexpected_names = [path.name for path in files if not name_pattern.fullmatch(path.stem)]
        empty_files = [path.name for path in files if path.stat().st_size <= 0]
        passed = (
            bool(video_id)
            and bool(source_name)
            and render_expected_count > 0
            and expected_count >= 0
            and len(files) == expected_count
            and not unexpected_names
            and not empty_files
        )
        checks.append(
            {
                "video_id": video_id,
                "source_name": source_name,
                "output_folder": str(source_folder),
                "render_expected_count": render_expected_count,
                "expected_count": expected_count,
                "actual_count": len(files),
                "excluded_event_numbers": excluded_for_source,
                "files": [str(path.resolve()) for path in files],
                "unexpected_names": unexpected_names,
                "empty_files": empty_files,
                "status": "passed" if passed else "failed",
            }
        )
    unexpected_root_files = sorted(
        path.name
        for path in root.glob("V1-*.mp4")
        if path.is_file() and path.stat().st_mtime >= render_started_epoch - 2
    )
    return {
        "output_root": str(root.resolve()),
        "checked_at": _stamp(),
        "unexpected_root_files": unexpected_root_files,
        "status": "passed"
        if checks and all(item["status"] == "passed" for item in checks) and not unexpected_root_files
        else "failed",
        "sources": checks,
    }


def _verify_preexisting_render_outputs(
    output_root: str | Path,
    sources: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Reuse only a complete, correctly named, non-empty, ffprobe-valid prior render set."""
    root = Path(output_root).expanduser().resolve()
    files_by_source: list[tuple[dict[str, Any], list[Path]]] = []
    all_files: list[Path] = []
    for source in sources:
        video_id = str(source.get("video_id") or "")
        source_name = Path(str(source.get("source_name") or "")).stem
        expected_count = int(source.get("expected_count") or 0)
        source_folder = (root / source_name).resolve()
        if not video_id or not source_name or source_folder.parent != root:
            raise RuntimeError(f"Invalid existing render source path: {source_folder}")
        files = sorted(path for path in source_folder.glob("V1-*.mp4") if path.is_file())
        if files:
            event_numbers = [int(value) for value in source.get("event_numbers", [])]
            if event_numbers:
                expected_names = {f"V1-{number:04d}_{source_name}.mp4" for number in event_numbers}
                if {path.name for path in files} != expected_names:
                    raise RuntimeError(
                        f"Existing render names do not match the timeline event manifest for {video_id}"
                    )
            if len(files) != expected_count:
                raise RuntimeError(
                    f"Existing render count is incomplete for {video_id}: expected={expected_count} actual={len(files)}"
                )
            if any(path.stat().st_size <= 0 for path in files):
                raise RuntimeError(f"Existing render contains an empty file for {video_id}")
        files_by_source.append((source, files))
        all_files.extend(files)

    if not any(files for _source, files in files_by_source):
        return None
    if any(not files for _source, files in files_by_source):
        raise RuntimeError("Existing renders are present for only some sources; refusing a mixed reuse/render run")
    if not all_files:
        raise RuntimeError("Existing render folders contain no reusable V1 media")

    first_output_mtime = min(path.stat().st_mtime for path in all_files)
    audit = _verify_render_output_files(root, sources, first_output_mtime - 2)
    if audit.get("status") != "passed":
        raise RuntimeError("Existing rendered files failed source-folder and event-count validation")

    try:
        from scripts.resolve_timeline_sop_batch_worker import _ffprobe_rendered_mp4
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Could not load ffprobe validation: {type(exc).__name__}") from exc
    probe_results: dict[str, bool | None] = {}
    with ThreadPoolExecutor(max_workers=8) as executor:
        pending = {executor.submit(_ffprobe_rendered_mp4, path): path for path in all_files}
        for future in as_completed(pending):
            path = pending[future]
            try:
                probe_results[str(path)] = future.result()
            except Exception:  # noqa: BLE001
                probe_results[str(path)] = False
    invalid = [path for path, status in probe_results.items() if status is not True]
    if invalid:
        raise RuntimeError(f"Existing render failed ffprobe for {len(invalid)} of {len(all_files)} files")

    audit["ffprobe"] = {"checked": len(probe_results), "valid": len(probe_results), "status": "passed"}
    audit["reused_existing_outputs"] = True
    return {
        "audit": audit,
        "files": [str(path.resolve()) for path in sorted(all_files, key=lambda item: (item.parent.name, item.name))],
        "first_output_mtime": first_output_mtime,
        "last_output_mtime": max(path.stat().st_mtime for path in all_files),
    }


def _find_timeline_by_number(project: Any, timeline_number: int) -> tuple[Any, dict[str, Any]]:
    pattern = re.compile(rf"\s*Timeline[\s_-]*0*{timeline_number}\s*", re.IGNORECASE)
    timeline_matches: list[tuple[int, Any]] = []
    timeline_count = int(project.GetTimelineCount() or 0)
    for index in range(1, timeline_count + 1):
        timeline = project.GetTimelineByIndex(index)
        name = str(timeline.GetName() or "") if timeline else ""
        if name and pattern.fullmatch(name):
            timeline_matches.append((index, timeline))

    if len(timeline_matches) != 1:
        expression = pattern.pattern
        raise RuntimeError(
            f"Expected exactly one project timeline matching /{expression}/; "
            f"found {len(timeline_matches)}"
        )

    index, timeline = timeline_matches[0]
    return timeline, {
        "timeline_index": index,
        "timeline_match_name": str(timeline.GetName() or ""),
        "timeline_match_pattern": pattern.pattern,
    }


def _export_ready_payload(
    *,
    timeline_number: int,
    timeline_name: str,
    project_name: str,
    timeline_unique_id: str,
    timeline_match: dict[str, Any],
    ale_path: Path,
    edl_path: Path,
    sources: list[dict[str, Any]],
    unknown_event_count: int,
) -> dict[str, Any]:
    return {
        "timestamp": _stamp(),
        "timeline_number": timeline_number,
        "timeline_name": timeline_name,
        "project_name": project_name,
        "timeline_unique_id": timeline_unique_id,
        **timeline_match,
        "ale_path": str(ale_path),
        "edl_path": str(edl_path),
        "source_count": len(sources),
        "event_count": sum(int(item["expected_count"]) for item in sources),
        "unknown_event_count": unknown_event_count,
    }


def _source_signature(sources: list[dict[str, Any]]) -> tuple[tuple[Any, ...], ...]:
    return tuple(
        sorted(
            (
                str(item.get("video_id") or ""),
                str(item.get("source_name") or ""),
                int(item.get("expected_count") or 0),
                tuple(sorted(int(value) for value in item.get("event_numbers", []))),
            )
            for item in sources
        )
    )


def _load_verified_existing_exports(
    run_root: Path,
    *,
    timeline_number: int,
    timeline_name: str,
    project_name: str,
    timeline_unique_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Reuse only exports whose receipt, live timeline identity, and parsed events agree."""
    ready_path = run_root / "resolve_export_ready.json"
    sources_path = run_root / "timeline_sources.json"
    ale_path = run_root / f"Timeline {timeline_number}.ale"
    edl_path = run_root / f"Timeline {timeline_number}.edl"
    if not any(path.exists() for path in (ready_path, sources_path, ale_path, edl_path)):
        return None
    if not all(path.is_file() for path in (ready_path, sources_path, ale_path, edl_path)):
        raise RuntimeError("Existing timeline exports are incomplete; refusing to overwrite them")

    try:
        ready = json.loads(ready_path.read_text(encoding="utf-8"))
        saved_sources = json.loads(sources_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Existing timeline export receipts are unreadable: {type(exc).__name__}") from exc
    if not isinstance(ready, dict) or not isinstance(saved_sources, dict):
        raise RuntimeError("Existing timeline export receipts have an invalid schema")
    if (
        int(ready.get("timeline_number") or 0) != timeline_number
        or str(ready.get("timeline_name") or "") != timeline_name
        or str(ready.get("project_name") or "") != project_name
        or str(ready.get("timeline_unique_id") or "") != timeline_unique_id
    ):
        raise RuntimeError("Existing timeline export receipt does not match the live Resolve timeline")
    if (
        Path(str(ready.get("ale_path") or "")).resolve() != ale_path.resolve()
        or Path(str(ready.get("edl_path") or "")).resolve() != edl_path.resolve()
        or ale_path.stat().st_size <= 0
        or edl_path.stat().st_size <= 0
    ):
        raise RuntimeError("Existing ALE/EDL paths or files do not match their export receipt")
    if (
        int(saved_sources.get("timeline_number") or 0) != timeline_number
        or str(saved_sources.get("project_name") or "") != project_name
        or str(saved_sources.get("timeline_unique_id") or "") != timeline_unique_id
    ):
        raise RuntimeError("Existing source manifest does not match the live Resolve timeline")
    saved_exports = saved_sources.get("exports")
    if not isinstance(saved_exports, list):
        raise RuntimeError("Existing source manifest has no export file receipt")
    export_rows = {str(item.get("path") or ""): item for item in saved_exports if isinstance(item, dict)}
    for path in (ale_path, edl_path):
        row = export_rows.get(str(path))
        if not row or int(row.get("bytes") or 0) != path.stat().st_size:
            raise RuntimeError(f"Existing source manifest does not verify {path.name}")

    sources = _resolve_sources(run_root)
    saved_list = saved_sources.get("sources")
    if not isinstance(saved_list, list) or _source_signature(saved_list) != _source_signature(sources):
        raise RuntimeError("Existing timeline source manifest does not match freshly parsed ALE/EDL events")
    event_count = sum(int(item["expected_count"]) for item in sources)
    unknown_event_count = len(_group_all_events_for_unknown(run_root))
    if (
        int(ready.get("source_count") or 0) != len(sources)
        or int(ready.get("event_count") or 0) != event_count
        or int(ready.get("unknown_event_count") or 0) != unknown_event_count
    ):
        raise RuntimeError("Existing timeline export counts do not match freshly parsed ALE/EDL events")
    return ready, sources


def _run(args: argparse.Namespace) -> int:
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    run_root = Path(args.run_root).resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    state_path = run_root / "resolve_render_state.json"
    ready_path = run_root / "resolve_export_ready.json"
    event_path = run_root / "timeline_sop_events.jsonl"
    started_monotonic = time.monotonic()
    started_at = _stamp()
    state: dict[str, Any] = {
        "timeline_number": args.timeline_number,
        "timeline_name": f"Timeline {args.timeline_number}",
        "started_at": started_at,
        "updated_at": started_at,
        "export_state": "starting",
        "render_state": "starting",
        "terminal": "running",
    }

    def update(**values: Any) -> None:
        state.update(values)
        state["updated_at"] = _stamp()
        state["elapsed_seconds"] = round(time.monotonic() - started_monotonic, 3)
        _write_json(state_path, state)
        _write_event(
            event_path,
            started_monotonic=started_monotonic,
            lane="resolve",
            state=str(values.get("render_state") or values.get("export_state") or "progress"),
            detail=str(values.get("detail") or ""),
        )

    _write_json(state_path, state)
    resolve_install_root = Path(
        os.environ.get("RESOLVE_INSTALL_ROOT") or r"G:\DaVinci Resolve"
    )
    resolve_modules = Path(
        os.environ.get("RESOLVE_SCRIPT_API")
        or resolve_install_root / "ResolvePython" / "lib" / "modules"
    )
    print(
        f"[{started_at}] RESOLVE_WORKER_START timeline={args.timeline_number}; "
        f"python={sys.version.split()[0]}; modules={resolve_modules}",
        flush=True,
    )
    if not resolve_modules.is_dir():
        update(
            export_state="failed",
            render_state="failed",
            terminal="failed",
            error=f"Resolve scripting module directory not found: {resolve_modules}",
        )
        return 2
    sys.path.insert(0, str(resolve_modules))
    try:
        import DaVinciResolveScript as dvr

        resolve = dvr.scriptapp("Resolve")
        project_manager = resolve.GetProjectManager() if resolve else None
        project = project_manager.GetCurrentProject() if project_manager else None
        if not resolve or not project:
            raise RuntimeError("Resolve is not running with an open project")
        if project.IsRenderingInProgress():
            raise RuntimeError("Resolve already has an active render; no timeline exports or jobs were changed")
        timeline, timeline_match = _find_timeline_by_number(project, args.timeline_number)
        timeline_name = str(timeline.GetName() or "")
        state.update(
            project_name=str(project.GetName()),
            timeline_unique_id=str(timeline.GetUniqueId()),
            **timeline_match,
        )
        _write_json(state_path, state)

        ale_path = run_root / f"Timeline {args.timeline_number}.ale"
        edl_path = run_root / f"Timeline {args.timeline_number}.edl"
        project_name = str(project.GetName())
        timeline_unique_id = str(timeline.GetUniqueId())
        existing_exports = _load_verified_existing_exports(
            run_root,
            timeline_number=args.timeline_number,
            timeline_name=timeline_name,
            project_name=project_name,
            timeline_unique_id=timeline_unique_id,
        )
        if existing_exports is not None:
            export_receipt, sources = existing_exports
            state["export_reused_existing_files"] = True
            state["export_original_timestamp"] = export_receipt.get("timestamp")
        else:
            ale_type = getattr(resolve, "EXPORT_ALE", None)
            edl_type = getattr(resolve, "EXPORT_EDL", None)
            none_type = getattr(resolve, "EXPORT_NONE", None)
            if ale_type is None or edl_type is None or none_type is None:
                raise RuntimeError("Resolve ALE/EDL export constants are unavailable")
            if any(path.exists() for path in (ale_path, edl_path, run_root / "timeline_sources.json", ready_path)):
                raise RuntimeError("Unreceipted timeline exports already exist; refusing to overwrite them")
            for path, export_type in ((ale_path, ale_type), (edl_path, edl_type)):
                accepted = bool(timeline.Export(str(path), export_type, none_type))
                if not accepted or not path.is_file() or path.stat().st_size == 0:
                    raise RuntimeError(f"Resolve did not produce a complete export: {path.name}")
            sources = _resolve_sources(run_root)
            _write_json(
                run_root / "timeline_sources.json",
                {
                    "timeline_number": args.timeline_number,
                    "project_name": project_name,
                    "timeline_unique_id": timeline_unique_id,
                    "exports": [
                        {"path": str(ale_path), "bytes": ale_path.stat().st_size},
                        {"path": str(edl_path), "bytes": edl_path.stat().st_size},
                    ],
                    "sources": sources,
                },
            )
            export_receipt = _export_ready_payload(
                timeline_number=args.timeline_number,
                timeline_name=timeline_name,
                project_name=project_name,
                timeline_unique_id=timeline_unique_id,
                timeline_match=timeline_match,
                ale_path=ale_path,
                edl_path=edl_path,
                sources=sources,
                unknown_event_count=len(_group_all_events_for_unknown(run_root)),
            )
            _write_json(ready_path, export_receipt)
        update(
            export_state="completed",
            detail=(
                f"timeline_exports={ale_path.name},{edl_path.name}; sources={len(sources)}; "
                f"reused={existing_exports is not None}"
            ),
        )

        try:
            _start_and_wait_render(
                resolve,
                project,
                timeline,
                timeline_name,
                args.render_output_root,
                sources,
                state,
                state_path,
                event_path,
                started_monotonic,
                update,
            )
        except Exception as exc:  # noqa: BLE001 - export is an independent lane from rendering.
            error = f"{type(exc).__name__}: {exc}"
            update(render_state="failed", render_error=error, detail=error)
            print(f"RESOLVE_RENDER_FAILED: {error}", file=sys.stderr, flush=True)
            state["terminal"] = "partial"
            _write_json(state_path, state)
            return 3
        if state.get("render_state") == "completed":
            state["terminal"] = "completed"
            _write_json(state_path, state)
            return 0
        state["terminal"] = "partial"
        _write_json(state_path, state)
        return 3
    except Exception as exc:  # noqa: BLE001 - persist terminal evidence for the parent orchestrator.
        error = f"{type(exc).__name__}: {exc}"
        update(
            export_state=state.get("export_state") if state.get("export_state") == "completed" else "failed",
            render_state="failed",
            terminal="failed",
            error=error,
        )
        print(f"RESOLVE_WORKER_FAILED: {error}", file=sys.stderr, flush=True)
        return 2


def _group_all_events_for_unknown(run_root: Path) -> list[Any]:
    from app.songfind.comment_precheck import (
        _group_all_timeline_pairs,
        _load_ignored_edl_events,
        _resolve_timeline_pairs,
    )

    pairs = _resolve_timeline_pairs(run_root, None, None)
    grouped = _group_all_timeline_pairs(pairs, ignored_edl_events=_load_ignored_edl_events(run_root))
    return list(grouped.get("UNKNOWN", []))


def _start_and_wait_render(
    resolve: Any,
    project: Any,
    timeline: Any,
    timeline_name: str,
    render_output_root: str,
    sources: list[dict[str, Any]],
    state: dict[str, Any],
    state_path: Path,
    event_path: Path,
    started_monotonic: float,
    update: Any,
) -> None:
    run_root = state_path.parent
    timeline_number = int(state.get("timeline_number") or 0)
    if project.IsRenderingInProgress():
        raise RuntimeError("Resolve already has an active render; this workflow will not alter its queue")
    if "4500" not in (project.GetRenderPresetList() or []):
        raise RuntimeError("The Resolve render preset '4500' is unavailable")

    previous_timeline = project.GetCurrentTimeline()
    previous_page = resolve.GetCurrentPage()
    previous_timecode = ""
    if previous_timeline:
        try:
            previous_timecode = str(previous_timeline.GetCurrentTimecode() or "")
        except Exception:  # noqa: BLE001
            previous_timecode = ""
    created_job_id = ""
    try:
        if not project.SetCurrentTimeline(timeline):
            raise RuntimeError(f"Could not select {timeline_name}")
        timeline_items = _timeline_source_items(timeline, sources)
        if not timeline_items:
            raise RuntimeError("Resolve timeline contains no source items to render")
        first_item_entry = timeline_items[0]
        first_video_id = str(first_item_entry["video_id"])
        first_source_name = str(first_item_entry["source_name"])
        first_frame = int(first_item_entry["start_frame"])
        mark_out = int(timeline.GetEndFrame()) - 1
        if mark_out < first_frame:
            raise RuntimeError(
                f"Timeline end frame {mark_out} precedes its first source frame {first_frame}"
            )
        fps_value = float(timeline.GetSetting("timelineFrameRate"))
        fps = max(1, int(round(fps_value)))
        hours = first_frame // (fps * 3600)
        minutes = (first_frame // (fps * 60)) % 60
        seconds = (first_frame // fps) % 60
        subframe = first_frame % fps
        timecode = f"{hours:02d}:{minutes:02d}:{seconds:02d}:{subframe:02d}"
        if not timeline.SetCurrentTimecode(timecode):
            raise RuntimeError(f"Could not move the playhead to the first clip of {timeline_name}")

        first_item = first_item_entry["item"]
        media_pool = project.GetMediaPool()
        media = first_item.GetMediaPoolItem()
        if not media_pool or not media or not media_pool.SetSelectedClip(media):
            raise RuntimeError("Could not select the first timeline source clip in the media pool")
        if not resolve.OpenPage("deliver"):
            raise RuntimeError("Could not open Resolve Deliver page")
        if not project.SetCurrentRenderMode(0):
            raise RuntimeError("Could not select Individual Clips render mode")
        if not project.LoadRenderPreset("4500"):
            raise RuntimeError("Resolve did not load render preset 4500")
        if project.GetCurrentRenderMode() != 0:
            raise RuntimeError("Render preset 4500 did not retain Individual Clips mode")

        root = Path(render_output_root).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        target_dir_template, render_settings = _render_settings_for_timeline(
            root,
            first_frame,
            mark_out,
        )
        source_directories: list[str] = []
        source_groups: list[dict[str, Any]] = []
        for source in sources:
            source_name = Path(str(source.get("source_name") or "")).stem
            source_folder = (root / source_name).resolve()
            if not source_name or source_folder.parent != root:
                raise RuntimeError(f"Invalid Source Name output folder for {source!r}: {source_folder}")
            source_directories.append(str(source_folder))
            source_groups.append(
                {
                    "video_id": str(source.get("video_id") or ""),
                    "source_name": source_name,
                    "target_dir": str(source_folder),
                    "expected_count": int(source.get("expected_count") or 0),
                }
            )

        state.update(
            render_output_root=str(root),
            render_target_dir_template=str(target_dir_template),
            render_source_directories=source_directories,
            render_source_groups=source_groups,
            render_mark_in=first_frame,
            render_mark_out=mark_out,
            render_jobs=[],
        )
        _write_json(state_path, state)

        reused = _verify_preexisting_render_outputs(root, sources)
        if reused is not None:
            first_output_mtime = float(reused["first_output_mtime"])
            output_mtime = datetime.fromtimestamp(first_output_mtime).astimezone().isoformat(timespec="milliseconds")
            reuse_receipt = {
                "status": "passed",
                "reuse_mode": "existing_render_outputs",
                "checked_at": _stamp(),
                "timeline_number": timeline_number,
                "timeline_unique_id": state.get("timeline_unique_id"),
                "run_root": str(run_root),
                "output_root": str(root),
                "new_render_job_started": False,
                "render_duration_measured_this_run": False,
                "first_output_mtime": first_output_mtime,
                "last_output_mtime": float(reused["last_output_mtime"]),
                "file_count": len(reused["files"]),
                "output_audit": reused["audit"],
            }
            _write_json(run_root / "resolve_existing_outputs_reuse_receipt.json", reuse_receipt)
            state.update(
                render_state="completed",
                render_reused_existing_outputs=True,
                render_reuse_receipt=str(run_root / "resolve_existing_outputs_reuse_receipt.json"),
                render_started_at=output_mtime,
                render_started_epoch=first_output_mtime,
                render_finished_at=_stamp(),
                render_final_status={"JobStatus": "ReusedExistingOutputs", "CompletionPercentage": 100},
                render_job_status={"JobStatus": "ReusedExistingOutputs", "CompletionPercentage": 100},
                render_output_audit=reused["audit"],
                render_output_progress={
                    "checked_at": reuse_receipt["checked_at"],
                    "expected_total": len(reused["files"]),
                    "observed_total": len(reused["files"]),
                    "reused_existing_outputs": True,
                },
                render_jobs=[],
            )
            _write_json(state_path, state)
            update(
                render_state="completed",
                detail=(
                    f"reused and ffprobe-verified existing outputs={len(reused['files'])}; "
                    "no new Resolve render job ran, so this run has no fresh render-duration measurement"
                ),
            )
            return 0

        deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
        last_report = 0.0
        if not project.SetRenderSettings(render_settings):
            raise RuntimeError(
                f"Resolve rejected the Source Name output template {target_dir_template}"
            )

        job_id = project.AddRenderJob()
        if not job_id:
            raise RuntimeError("Resolve did not add the single full-timeline Individual Clips render job")
        created_job_id = str(job_id)
        job = next(
            (item for item in _job_values(project.GetRenderJobs()) if str(item.get("JobId") or "") == created_job_id),
            None,
        )
        status = project.GetRenderJobStatus(created_job_id) or {}
        job_receipt = {
            "job_id": created_job_id,
            "video_ids": [str(source.get("video_id") or "") for source in sources],
            "source_names": [Path(str(source.get("source_name") or "")).stem for source in sources],
            "target_dir_template": str(target_dir_template),
            "mark_in": first_frame,
            "mark_out": mark_out,
            "readback": job,
            "status": status,
        }
        state["render_jobs"] = [job_receipt]
        state.update(
            render_job_id=created_job_id,
            render_target_directory=str(target_dir_template),
            render_settings_applied=render_settings,
            render_job_readback=job,
            render_job_status=status,
        )
        _write_json(state_path, state)
        first_source_folder = str(root / Path(first_source_name).stem)
        mismatches = _verify_render_job(
            job,
            status,
            timeline_name=timeline_name,
            source_names=[str(source.get("source_name") or "") for source in sources],
            expected_target_dir=str(target_dir_template),
            acceptable_target_dirs=[str(root), first_source_folder],
        )
        if job and job.get("MarkIn") != first_frame:
            mismatches.append("MarkIn differs from the timeline's earliest source clip")
        if job and job.get("MarkOut") != mark_out:
            mismatches.append("MarkOut does not cover the full timeline")
        if job and job.get("FormatWidth") != int(timeline.GetSetting("timelineResolutionWidth")):
            mismatches.append("render width differs from timeline resolution")
        if job and job.get("FormatHeight") != int(timeline.GetSetting("timelineResolutionHeight")):
            mismatches.append("render height differs from timeline resolution")
        if mismatches:
            current_status = project.GetRenderJobStatus(created_job_id) or {}
            if current_status.get("JobStatus") == "Ready":
                project.DeleteRenderJob(created_job_id)
                created_job_id = ""
                state["render_jobs"] = []
                _write_json(state_path, state)
            raise RuntimeError("New Resolve render job readback mismatch: " + "; ".join(mismatches))

        render_started_epoch = time.time()
        if not project.StartRendering([created_job_id]):
            current_status = project.GetRenderJobStatus(created_job_id) or {}
            if current_status.get("JobStatus") == "Ready":
                project.DeleteRenderJob(created_job_id)
                created_job_id = ""
                state["render_jobs"] = []
                _write_json(state_path, state)
            raise RuntimeError("Resolve refused to start the verified full-timeline render job")
        job_receipt["started_at"] = _stamp()
        job_receipt["started_epoch"] = render_started_epoch
        state.update(
            render_state="running",
            render_started_at=state.get("render_started_at") or job_receipt["started_at"],
            first_video_id=first_video_id,
            first_source_name=first_source_name,
            render_job_id=created_job_id,
            render_job_ids=[created_job_id],
        )
        _write_json(state_path, state)
        update(
            render_state="running",
            detail=f"job={created_job_id}; sources={len(sources)}; target_template={target_dir_template}; "
            f"mark_in={first_frame}; mark_out={mark_out}",
        )

        while time.monotonic() < deadline:
            status = project.GetRenderJobStatus(created_job_id) or {}
            job_status = str(status.get("JobStatus") or "")
            progress = status.get("CompletionPercentage")
            job_receipt["status"] = status
            state["render_job_status"] = status
            _write_json(state_path, state)
            if job_status.lower() in {"complete", "completed", "render complete"}:
                output_audit = _verify_render_output_files(root, sources, render_started_epoch)
                job_receipt["output_audit"] = output_audit
                if output_audit["status"] != "passed":
                    state["render_state"] = "failed"
                    state["render_output_audit"] = output_audit
                    state["render_output_error"] = "Rendered files do not match Source Name folders and ALE/EDL counts"
                    _write_json(state_path, state)
                    update(
                        render_state="failed",
                        detail=f"single job={created_job_id}; Source Name folder audit failed; receipt={state_path}",
                    )
                    raise RuntimeError(
                        "Rendered files do not match Source Name folders and ALE/EDL event counts; "
                        "inspect render_output_audit before removing this attempt's outputs"
                    )
                break
            if job_status.lower() in {"failed", "cancelled", "canceled"}:
                state["render_state"] = "failed"
                state["render_final_status"] = status
                _write_json(state_path, state)
                update(render_state="failed", detail=f"single job={created_job_id}; status={job_status}")
                raise RuntimeError(f"Resolve render job reached terminal state {job_status!r}")
            now = time.monotonic()
            if now - last_report >= 30:
                last_report = now
                state["render_progress"] = progress
                _write_json(state_path, state)
                update(
                    render_state="running",
                    detail=f"single job={created_job_id}; status={job_status}; progress={progress}",
                )
            time.sleep(POLL_SECONDS)
        else:
            state["render_state"] = "timed_out"
            state["render_timeout_seconds"] = RENDER_TIMEOUT_SECONDS
            _write_json(state_path, state)
            update(
                render_state="timed_out",
                detail=f"single job={created_job_id}; render continues in Resolve; no cancellation issued",
            )
            raise RuntimeError("Resolve render exceeded the 12-hour observation limit; the job was not cancelled")

        job_receipt["completed_at"] = _stamp()
        state["render_output_audit"] = job_receipt.get("output_audit")
        state["render_jobs"] = [job_receipt]
        state["render_state"] = "completed"
        state["render_finished_at"] = _stamp()
        state["render_final_status"] = state.get("render_job_status")
        _write_json(state_path, state)
        update(
            render_state="completed",
            detail=f"jobs=1; output_groups={len(output_audit['sources'])}; "
            f"files={sum(item['actual_count'] for item in output_audit['sources'])}; root={root}",
        )
    finally:
        if previous_timeline:
            try:
                project.SetCurrentTimeline(previous_timeline)
                if previous_timecode:
                    previous_timeline.SetCurrentTimecode(previous_timecode)
            except Exception:  # noqa: BLE001 - do not hide the render result during UI restoration.
                pass
        if previous_page:
            try:
                resolve.OpenPage(previous_page)
            except Exception:  # noqa: BLE001
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export one Resolve timeline and start its 4500 render.")
    parser.add_argument("--timeline-number", type=int, required=True)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--render-output-root", default=r"E:\clip\a")
    args = parser.parse_args(argv)
    if not 1 <= args.timeline_number <= 999:
        parser.error("timeline number must be between 1 and 999")
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
