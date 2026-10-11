from __future__ import annotations

import argparse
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
    os.replace(temporary, path)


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


def _render_settings_for_source(
    render_output_root: str | Path,
    first_source_name: str,
    first_video_id: str,
    mark_in: int,
    mark_out: int,
) -> tuple[Path, dict[str, Any]]:
    source_stem = Path(str(first_source_name).strip()).stem
    if not source_stem or first_video_id not in source_stem:
        raise RuntimeError(
            f"Could not derive a Resolve Source Name containing video ID {first_video_id!r}"
        )
    root = Path(render_output_root).expanduser().resolve()
    settings: dict[str, Any] = {
        "SelectAllFrames": False,
        "MarkIn": mark_in,
        "MarkOut": mark_out,
        "TargetDir": str(root),
        # Preserve the 4500 preset's Filename Uses=Source Name and V1- numbering.
        # Setting CustomName here would replace Source Name with a fixed value.
    }
    return root, settings


def _verify_render_job(
    job: dict[str, Any] | None,
    status: dict[str, Any],
    *,
    timeline_name: str,
    source_names: list[str],
    expected_target_dir: str,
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
    normalized_expected = os.path.normcase(os.path.normpath(expected_target_dir))
    if normalized_target != normalized_expected:
        mismatches.append(f"TargetDir={target_dir!r} expected={expected_target_dir!r}")
    if status.get("JobStatus") != "Ready":
        mismatches.append(f"new render job state is {status.get('JobStatus')!r}, expected 'Ready'")
    return mismatches


def _verify_render_output_files(
    output_root: str | Path,
    sources: list[dict[str, Any]],
    render_started_epoch: float,
) -> dict[str, Any]:
    root = Path(output_root)
    checks: list[dict[str, Any]] = []
    for source in sources:
        video_id = str(source.get("video_id") or "")
        source_name = Path(str(source.get("source_name") or "")).stem
        expected_count = int(source.get("expected_count") or 0)
        id_pattern = re.compile(rf"\[{re.escape(video_id)}\]")
        name_pattern = re.compile(rf"^V1-\d+_{re.escape(source_name)}$")
        files = sorted(
            (
                path
                for path in root.glob("V1-*.mp4")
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
            and expected_count > 0
            and len(files) == expected_count
            and not unexpected_names
            and not empty_files
        )
        checks.append(
            {
                "video_id": video_id,
                "source_name": source_name,
                "expected_count": expected_count,
                "actual_count": len(files),
                "files": [str(path.resolve()) for path in files],
                "unexpected_names": unexpected_names,
                "empty_files": empty_files,
                "status": "passed" if passed else "failed",
            }
        )
    return {
        "output_root": str(root.resolve()),
        "checked_at": _stamp(),
        "status": "passed" if checks and all(item["status"] == "passed" for item in checks) else "failed",
        "sources": checks,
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

        ale_type = getattr(resolve, "EXPORT_ALE", None)
        edl_type = getattr(resolve, "EXPORT_EDL", None)
        none_type = getattr(resolve, "EXPORT_NONE", None)
        if ale_type is None or edl_type is None or none_type is None:
            raise RuntimeError("Resolve ALE/EDL export constants are unavailable")
        ale_path = run_root / f"Timeline {args.timeline_number}.ale"
        edl_path = run_root / f"Timeline {args.timeline_number}.edl"
        for path, export_type in ((ale_path, ale_type), (edl_path, edl_type)):
            if path.exists():
                raise RuntimeError(f"Refusing to overwrite an existing timeline export: {path}")
            accepted = bool(timeline.Export(str(path), export_type, none_type))
            if not accepted or not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError(f"Resolve did not produce a complete export: {path.name}")
        sources = _resolve_sources(run_root)
        _write_json(
            run_root / "timeline_sources.json",
            {
                "timeline_number": args.timeline_number,
                "project_name": str(project.GetName()),
                "timeline_unique_id": str(timeline.GetUniqueId()),
                "exports": [
                    {"path": str(ale_path), "bytes": ale_path.stat().st_size},
                    {"path": str(edl_path), "bytes": edl_path.stat().st_size},
                ],
                "sources": sources,
            },
        )
        _write_json(
            ready_path,
            _export_ready_payload(
                timeline_number=args.timeline_number,
                timeline_name=timeline_name,
                project_name=str(project.GetName()),
                timeline_unique_id=str(timeline.GetUniqueId()),
                timeline_match=timeline_match,
                ale_path=ale_path,
                edl_path=edl_path,
                sources=sources,
                unknown_event_count=len(_group_all_events_for_unknown(run_root)),
            ),
        )
        update(
            export_state="completed",
            detail=f"timeline_exports={ale_path.name},{edl_path.name}; sources={len(sources)}",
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
            update(render_state="failed", render_error=f"{type(exc).__name__}: {exc}")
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
        first_item, first_video_id, first_source_name, first_frame = _first_video_item(timeline)
        matching_sources = [item for item in sources if str(item.get("video_id") or "") == first_video_id]
        if len(matching_sources) != 1:
            raise RuntimeError(
                f"Resolve first source {first_video_id} maps to {len(matching_sources)} ALE/EDL groups"
            )
        edl_source_name = Path(str(matching_sources[0].get("source_name") or "")).stem
        if edl_source_name != first_source_name:
            raise RuntimeError(
                f"Resolve Source Name {first_source_name!r} does not match ALE/EDL Source Name {edl_source_name!r}"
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
        if not resolve.OpenPage("media"):
            raise RuntimeError("Could not open Resolve Media page")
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

        first_media = first_item.GetMediaPoolItem()
        expected_mark_in = first_frame
        expected_mark_out = int(timeline.GetEndFrame()) - 1
        target_dir, render_settings = _render_settings_for_source(
            render_output_root,
            first_source_name,
            first_video_id,
            expected_mark_in,
            expected_mark_out,
        )
        target_dir.mkdir(parents=True, exist_ok=True)
        if not project.SetRenderSettings(render_settings):
            raise RuntimeError(f"Resolve rejected render settings for root output directory {target_dir}")
        state.update(
            render_target_directory=str(target_dir),
            render_source_name=first_source_name,
            render_settings_applied=render_settings,
        )
        _write_json(state_path, state)

        job_id = project.AddRenderJob()
        if not job_id:
            raise RuntimeError("Resolve did not add a render job")
        created_job_id = str(job_id)
        job = next(
            (
                item
                for item in _job_values(project.GetRenderJobs())
                if str(item.get("JobId") or "") == created_job_id
            ),
            None,
        )
        status = project.GetRenderJobStatus(job_id) or {}
        state.update(render_job_readback=job, render_job_status=status)
        _write_json(state_path, state)
        mismatches = _verify_render_job(
            job,
            status,
            timeline_name=timeline_name,
            source_names=[str(item.get("source_name") or "") for item in sources],
            expected_target_dir=str(target_dir),
        )
        if job and job.get("MarkIn") != expected_mark_in:
            mismatches.append("MarkIn differs from the first timeline clip")
        if job and job.get("MarkOut") != expected_mark_out:
            mismatches.append("MarkOut differs from the timeline end")
        if job and job.get("FormatWidth") != int(timeline.GetSetting("timelineResolutionWidth")):
            mismatches.append("render width differs from timeline resolution")
        if job and job.get("FormatHeight") != int(timeline.GetSetting("timelineResolutionHeight")):
            mismatches.append("render height differs from timeline resolution")
        if mismatches:
            current_status = project.GetRenderJobStatus(job_id) or {}
            if current_status.get("JobStatus") == "Ready":
                project.DeleteRenderJob(job_id)
                created_job_id = ""
            raise RuntimeError("New Resolve render job readback mismatch: " + "; ".join(mismatches))
        render_started_epoch = time.time()
        if not project.StartRendering([job_id]):
            current_status = project.GetRenderJobStatus(job_id) or {}
            if current_status.get("JobStatus") == "Ready":
                project.DeleteRenderJob(job_id)
                created_job_id = ""
            raise RuntimeError("Resolve refused to start the verified timeline render job")
        state.update(
            render_state="running",
            render_job_id=created_job_id,
            render_started_at=_stamp(),
            first_video_id=first_video_id,
            first_source_name=first_source_name,
            render_output_root=str(render_output_root),
            render_job_readback=job,
        )
        _write_json(state_path, state)
        update(
            render_state="running",
            detail=f"job={created_job_id}; mode=Individual clips; first_source={first_video_id}",
        )
        deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
        last_report = 0.0
        while time.monotonic() < deadline:
            status = project.GetRenderJobStatus(job_id) or {}
            job_status = str(status.get("JobStatus") or "")
            progress = status.get("CompletionPercentage")
            if job_status.lower() in {"complete", "completed", "render complete"}:
                output_audit = _verify_render_output_files(
                    render_output_root,
                    sources,
                    render_started_epoch,
                )
                state["render_output_audit"] = output_audit
                _write_json(state_path, state)
                if output_audit["status"] != "passed":
                    state["render_state"] = "failed"
                    state["render_output_error"] = "Rendered files do not match the EDL Source Name groups"
                    update(
                        render_state="failed",
                        detail=f"output audit failed; receipt={state_path}",
                    )
                    raise RuntimeError(
                        "Rendered files do not match the EDL Source Name groups; "
                        "inspect render_output_audit before removing this attempt's outputs"
                    )
                state["render_state"] = "completed"
                state["render_finished_at"] = _stamp()
                state["render_final_status"] = status
                update(
                    render_state="completed",
                    detail=f"job={created_job_id}; progress={progress}; "
                    f"output_groups={len(output_audit['sources'])}; files={sum(item['actual_count'] for item in output_audit['sources'])}",
                )
                return
            if job_status.lower() in {"failed", "cancelled", "canceled"}:
                state["render_state"] = "failed"
                state["render_final_status"] = status
                update(render_state="failed", detail=f"job={created_job_id}; status={job_status}")
                raise RuntimeError(f"Resolve render job reached terminal state {job_status!r}")
            now = time.monotonic()
            if now - last_report >= 30:
                last_report = now
                state["render_progress"] = progress
                state["render_job_status"] = status
                update(
                    render_state="running",
                    detail=f"job={created_job_id}; status={job_status}; progress={progress}",
                )
            time.sleep(POLL_SECONDS)
        state["render_state"] = "timed_out"
        state["render_timeout_seconds"] = RENDER_TIMEOUT_SECONDS
        update(
            render_state="timed_out",
            detail=f"job={created_job_id}; render continues in Resolve; no cancellation issued",
        )
        raise RuntimeError("Resolve render exceeded the 12-hour observation limit; the job was not cancelled")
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
