from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any


RENDER_TIMEOUT_SECONDS = 12 * 60 * 60
POLL_SECONDS = 3


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for attempt in range(8):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.05 * (attempt + 1))


def _append_run_recovery_log(run_root: Path, payload: dict[str, Any]) -> None:
    record = {"timestamp": _stamp(), **payload}
    path = run_root / "logs" / "resolve_automatic_recovery.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _render_output_progress(timeline_state: dict[str, Any]) -> dict[str, Any]:
    sources: list[dict[str, Any]] = []
    for group in timeline_state.get("render_source_groups") or []:
        if not isinstance(group, dict):
            continue
        folder = Path(str(group.get("target_dir") or ""))
        try:
            files = [path for path in folder.glob("V1-*.mp4") if path.is_file()]
            newest = max((path.stat().st_mtime for path in files), default=None)
        except OSError:
            files = []
            newest = None
        sources.append(
            {
                "video_id": str(group.get("video_id") or ""),
                "expected_count": int(group.get("expected_count") or 0),
                "observed_count": len(files),
                "newest_file_mtime": newest,
            }
        )
    return {
        "checked_at": _stamp(),
        "expected_total": sum(item["expected_count"] for item in sources),
        "observed_total": sum(item["observed_count"] for item in sources),
        "sources": sources,
    }


def _observe_existing(state_path: Path, render_output_root: Path) -> int:
    """Reconnect to recorded Resolve job IDs and observe them without queueing or changing jobs."""
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from scripts.resolve_timeline_sop_worker import _verify_render_output_files

    state = _read_json(state_path)
    if not state or not isinstance(state.get("jobs"), list) or not state["jobs"]:
        raise ValueError(f"No recorded Resolve jobs are available to observe: {state_path}")
    batch_id = str(state.get("batch_id") or "")
    active: list[tuple[dict[str, Any], Path, dict[str, Any], str]] = []
    for item in state["jobs"]:
        if not isinstance(item, dict):
            continue
        run_root = Path(str(item.get("run_root") or "")).resolve()
        receipt_path = run_root / "resolve_render_state.json"
        receipt = _read_json(receipt_path)
        job_id = str(item.get("job_id") or "")
        if (
            not receipt
            or not job_id
            or str(receipt.get("batch_id") or "") != batch_id
            or str(receipt.get("render_job_id") or "") != job_id
        ):
            raise RuntimeError(f"Recorded Resolve job identity does not match its run receipt: {receipt_path}")
        # A timed_out receipt means observation stopped, not that the Resolve
        # job stopped. Reconnect before ever considering a new render.
        if receipt.get("render_state") in {"completed", "failed"}:
            continue
        active.append((item, receipt_path, receipt, job_id))
    if not active:
        _event(state_path, timeline_number=None, state="already_terminal", detail="all recorded Resolve jobs have terminal receipts")
        return 0

    resolve_install_root = Path(os.environ.get("RESOLVE_INSTALL_ROOT") or r"G:\DaVinci Resolve")
    resolve_modules = Path(
        os.environ.get("RESOLVE_SCRIPT_API")
        or resolve_install_root / "ResolvePython" / "lib" / "modules"
    )
    if not resolve_modules.is_dir():
        raise FileNotFoundError(f"Resolve scripting module directory not found: {resolve_modules}")
    sys.path.insert(0, str(resolve_modules))
    import DaVinciResolveScript as dvr

    resolve = dvr.scriptapp("Resolve")
    manager = resolve.GetProjectManager() if resolve else None
    project = manager.GetCurrentProject() if manager else None
    if not resolve or not project:
        raise RuntimeError("Resolve is not running with an open project; existing jobs were not changed")
    expected_projects = {str(receipt.get("project_name") or "") for _, _, receipt, _ in active}
    current_project = str(project.GetName() or "")
    if expected_projects != {current_project}:
        raise RuntimeError(
            f"Resolve is open on project {current_project!r}, expected {sorted(expected_projects)!r}; existing jobs were not changed"
        )

    now = _stamp()
    state.update(
        state="observing_existing_render",
        recovery_observer_started_at=now,
        recovery_observer_pid=os.getpid(),
        recovered_from_error=state.get("error"),
        updated_at=now,
    )
    _write_json(state_path, state)
    _event(
        state_path,
        timeline_number=None,
        state="observer_started",
        detail=f"reattached to {len(active)} recorded Resolve job(s); no render was added, restarted, or cancelled",
    )

    deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
    remaining = {job_id for _, _, _, job_id in active}
    last_report = time.monotonic()
    while remaining and time.monotonic() < deadline:
        for item, receipt_path, receipt, job_id in active:
            if job_id not in remaining:
                continue
            status = project.GetRenderJobStatus(job_id) or {}
            if not status:
                raise RuntimeError(f"Resolve no longer returned status for recorded job {job_id}; job was not changed")
            receipt["render_job_status"] = status
            receipt["render_progress"] = status.get("CompletionPercentage")
            jobs = receipt.get("render_jobs") or []
            if jobs and isinstance(jobs[0], dict):
                jobs[0]["status"] = status
            progress = _render_output_progress(receipt)
            receipt["render_output_progress"] = progress
            receipt["updated_at"] = _stamp()
            status_name = str(status.get("JobStatus") or "").lower()
            if status_name in {"complete", "completed", "render complete"}:
                sources_receipt = _read_json(Path(str(item["run_root"])) / "timeline_sources.json") or {}
                started_epoch = float(receipt.get("render_batch_started_epoch") or receipt.get("render_started_epoch") or 0)
                audit = _verify_render_output_files(
                    render_output_root,
                    sources_receipt.get("sources") or [],
                    started_epoch,
                )
                receipt["render_output_audit"] = audit
                receipt["render_finished_at"] = _stamp()
                if audit["status"] == "passed":
                    receipt.update(render_state="completed", terminal="completed", render_final_status=status)
                    event_state = "completed"
                else:
                    receipt.update(
                        render_state="failed",
                        terminal="partial",
                        render_final_status=status,
                        render_output_error="Rendered files do not match Source Name folders and ALE/EDL counts",
                    )
                    event_state = "partial"
                remaining.remove(job_id)
            elif status_name in {"failed", "cancelled", "canceled"}:
                receipt.update(
                    render_state="failed",
                    terminal="partial",
                    render_final_status=status,
                    render_error=f"Resolve render job reached terminal state {status.get('JobStatus')!r}",
                    render_finished_at=_stamp(),
                )
                remaining.remove(job_id)
                event_state = "failed"
            else:
                receipt["render_state"] = "running" if "render" in status_name or "progress" in status_name else receipt.get("render_state", "running")
                event_state = "progress"
            _write_json(receipt_path, receipt)
            if event_state != "progress":
                _event(
                    state_path,
                    timeline_number=int(item["timeline_number"]),
                    state=event_state,
                    detail=f"job={job_id}; status={status.get('JobStatus')}; output_files={progress['observed_total']}/{progress['expected_total']}; audit={receipt.get('render_output_audit', {}).get('status', 'pending')}",
                )

        if time.monotonic() - last_report >= 30 and remaining:
            last_report = time.monotonic()
            summaries = []
            for item, _, receipt, job_id in active:
                if job_id not in remaining:
                    continue
                status = receipt.get("render_job_status") or {}
                progress = receipt.get("render_output_progress") or {}
                summaries.append(
                    f"Timeline {item['timeline_number']}={status.get('JobStatus')} {status.get('CompletionPercentage')}%; "
                    f"files={progress.get('observed_total')}/{progress.get('expected_total')}"
                )
            _event(state_path, timeline_number=None, state="progress", detail="; ".join(summaries))
        if remaining:
            time.sleep(POLL_SECONDS)

    if remaining:
        state.update(
            state="timed_out",
            error="Resolve observation timed out; existing jobs were not cancelled",
            updated_at=_stamp(),
        )
        _write_json(state_path, state)
        _event(state_path, timeline_number=None, state="timed_out", detail="recorded Resolve jobs remain untouched")
        return 3

    complete = all(receipt.get("render_state") == "completed" for _, _, receipt, _ in active)
    state.update(
        state="completed" if complete else "partial",
        updated_at=_stamp(),
        finished_at=_stamp(),
    )
    if not complete:
        state["error"] = "At least one observed Resolve job ended without a passing Source Name output audit"
    _write_json(state_path, state)
    _event(state_path, timeline_number=None, state=state["state"], detail=f"observed_jobs={len(active)}")
    return 0 if complete else 3


def _event(state_path: Path, *, timeline_number: int | None, state: str, detail: str) -> None:
    timestamp = _stamp()
    record = {
        "timestamp": timestamp,
        "lane": "resolve_queue",
        "timeline_number": timeline_number,
        "state": state,
        "detail": detail,
    }
    log_path = state_path.parent / "resolve_batch_queue_events.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
    suffix = f" Timeline {timeline_number}" if timeline_number is not None else ""
    print(f"[{timestamp}]{suffix} [resolve_queue] {state} | {detail}", flush=True)


def _run(plan_path: Path, render_output_root: Path, state_path: Path) -> int:
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from scripts.resolve_timeline_sop_worker import (
        _find_timeline_by_number,
        _job_values,
        _render_settings_for_timeline,
        _resolve_sources,
        _timeline_source_items,
        _verify_render_job,
        _verify_render_output_files,
    )

    plan = _read_json(plan_path)
    if not plan or not isinstance(plan.get("timelines"), list) or not plan["timelines"]:
        raise ValueError(f"Invalid or empty Resolve batch plan: {plan_path}")
    entries = plan["timelines"]
    state: dict[str, Any] = {
        "schema": "timeline-resolve-queue/v1",
        "batch_id": plan.get("batch_id"),
        "state": "preparing",
        "started_at": _stamp(),
        "updated_at": _stamp(),
        "worker_pid": os.getpid(),
        "jobs": [],
    }
    _write_json(state_path, state)
    _event(state_path, timeline_number=None, state="preparing", detail=f"timelines={len(entries)}")
    run_states: dict[int, tuple[Path, dict[str, Any]]] = {}
    previous_render_states: dict[int, dict[str, Any]] = {}
    for entry in entries:
        number = int(entry["timeline_number"])
        run_root = Path(str(entry["run_root"])).resolve()
        run_root.mkdir(parents=True, exist_ok=True)
        render_state_path = run_root / "resolve_render_state.json"
        previous_render_state = _read_json(render_state_path) or {}
        previous_render_states[number] = previous_render_state
        timeline_state: dict[str, Any] = {
            **previous_render_state,
            "timeline_number": number,
            "timeline_name": f"Timeline {number}",
            "started_at": _stamp(),
            "updated_at": _stamp(),
            "export_state": "starting",
            "render_state": "starting",
            "terminal": "running",
            "batch_id": state.get("batch_id"),
            "render_attempt": int(previous_render_state.get("render_attempt") or 0) + 1,
            "previous_render_state": previous_render_state.get("render_state") or "none",
        }
        run_states[number] = (render_state_path, timeline_state)
        _write_json(render_state_path, timeline_state)
    added_job_ids: list[str] = []
    started = False
    resolve = None
    project = None
    previous_timeline = None
    previous_page = None
    previous_timecode = ""
    try:
        resolve_install_root = Path(os.environ.get("RESOLVE_INSTALL_ROOT") or r"G:\DaVinci Resolve")
        resolve_modules = Path(
            os.environ.get("RESOLVE_SCRIPT_API")
            or resolve_install_root / "ResolvePython" / "lib" / "modules"
        )
        if not resolve_modules.is_dir():
            raise FileNotFoundError(f"Resolve scripting module directory not found: {resolve_modules}")
        sys.path.insert(0, str(resolve_modules))
        import DaVinciResolveScript as dvr

        resolve = dvr.scriptapp("Resolve")
        manager = resolve.GetProjectManager() if resolve else None
        project = manager.GetCurrentProject() if manager else None
        if not resolve or not project:
            raise RuntimeError("Resolve is not running with an open project")
        if project.IsRenderingInProgress():
            raise RuntimeError("Resolve already has an active render; batch jobs were not added")
        if "4500" not in (project.GetRenderPresetList() or []):
            raise RuntimeError("The Resolve render preset '4500' is unavailable")

        previous_timeline = project.GetCurrentTimeline()
        previous_page = resolve.GetCurrentPage()
        if previous_timeline:
            try:
                previous_timecode = str(previous_timeline.GetCurrentTimecode() or "")
            except Exception:  # noqa: BLE001
                previous_timecode = ""

        source_output_owners: dict[str, int] = {}
        queued: list[dict[str, Any]] = []
        for entry in entries:
            number = int(entry["timeline_number"])
            _event(state_path, timeline_number=number, state="exporting", detail="matching project timeline and exporting ALE/EDL")
            run_root = Path(str(entry["run_root"])).resolve()
            render_state_path, timeline_state = run_states[number]
            ready_path = run_root / "resolve_export_ready.json"

            timeline, match = _find_timeline_by_number(project, number)
            name = str(timeline.GetName() or "")
            ale_path = run_root / f"Timeline {number}.ale"
            edl_path = run_root / f"Timeline {number}.edl"
            prior = previous_render_states.get(number) or {}
            prior_ready = _read_json(ready_path) or {}
            exports_present = all(path.is_file() and path.stat().st_size > 0 for path in (ale_path, edl_path))
            exports_reused = False
            sources: list[dict[str, Any]] = []
            if (
                exports_present
                and int(prior_ready.get("timeline_number") or 0) == number
                and int(prior_ready.get("source_count") or 0) > 0
            ):
                try:
                    sources = _resolve_sources(run_root)
                    exports_reused = len(sources) == int(prior_ready["source_count"])
                except Exception as exc:  # noqa: BLE001 - preserve the failed export and rebuild from Resolve.
                    _append_run_recovery_log(
                        run_root,
                        {
                            "event": "saved_ale_edl_recovery_required",
                            "timeline_number": number,
                            "error": f"{type(exc).__name__}: {exc}"[:1200],
                        },
                    )
            if not exports_reused:
                if ale_path.exists() or edl_path.exists():
                    archive_dir = run_root / "logs" / "resolve_export_attempts" / _stamp().replace(":", "-")
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    for path in (ale_path, edl_path):
                        if path.exists():
                            path.replace(archive_dir / path.name)
                    _append_run_recovery_log(
                        run_root,
                        {
                            "event": "incomplete_ale_edl_archived_before_retry",
                            "timeline_number": number,
                            "archived_to": str(archive_dir),
                            "prior_render_state": prior.get("render_state") or "none",
                        },
                    )
                ale_type = getattr(resolve, "EXPORT_ALE", None)
                edl_type = getattr(resolve, "EXPORT_EDL", None)
                none_type = getattr(resolve, "EXPORT_NONE", None)
                if ale_type is None or edl_type is None or none_type is None:
                    raise RuntimeError("Resolve ALE/EDL export constants are unavailable")
                for path, export_type in ((ale_path, ale_type), (edl_path, edl_type)):
                    if not timeline.Export(str(path), export_type, none_type) or not path.is_file() or path.stat().st_size == 0:
                        raise RuntimeError(f"Resolve did not produce a complete export: {path.name}")
                sources = _resolve_sources(run_root)
            elif prior.get("render_state") in {"failed", "timed_out"}:
                _append_run_recovery_log(
                    run_root,
                    {
                        "event": "existing_ale_edl_reused_for_render_retry",
                        "timeline_number": number,
                        "source_count": len(sources),
                        "prior_render_state": prior.get("render_state"),
                    },
                )
            _write_json(
                run_root / "timeline_sources.json",
                {
                    "timeline_number": number,
                    "project_name": str(project.GetName()),
                    "timeline_unique_id": str(timeline.GetUniqueId()),
                    "exports": [
                        {"path": str(ale_path), "bytes": ale_path.stat().st_size},
                        {"path": str(edl_path), "bytes": edl_path.stat().st_size},
                    ],
                    "sources": sources,
                },
            )
            ready_payload = {
                "timestamp": _stamp(),
                "timeline_number": number,
                "timeline_name": name,
                "project_name": str(project.GetName()),
                "timeline_unique_id": str(timeline.GetUniqueId()),
                **match,
                "ale_path": str(ale_path),
                "edl_path": str(edl_path),
                "source_count": len(sources),
                "event_count": sum(int(item["expected_count"]) for item in sources),
            }
            _write_json(ready_path, ready_payload)
            _event(
                state_path,
                timeline_number=number,
                state="export_reused" if exports_reused else "exported",
                detail=f"sources={len(sources)} events={sum(int(item['expected_count']) for item in sources)}",
            )

            if not project.SetCurrentTimeline(timeline):
                raise RuntimeError(f"Could not select {name}")
            items = _timeline_source_items(timeline, sources)
            first = items[0]
            first_item = first["item"]
            first_frame = int(first["start_frame"])
            mark_out = int(timeline.GetEndFrame()) - 1
            if mark_out < first_frame:
                raise RuntimeError(f"Timeline end frame {mark_out} precedes its first source frame {first_frame}")
            fps = max(1, int(round(float(timeline.GetSetting("timelineFrameRate")))))
            timecode = f"{first_frame // (fps * 3600):02d}:{(first_frame // (fps * 60)) % 60:02d}:{(first_frame // fps) % 60:02d}:{first_frame % fps:02d}"
            if not timeline.SetCurrentTimecode(timecode):
                raise RuntimeError(f"Could not move the playhead to the first clip of {name}")
            media_pool = project.GetMediaPool()
            media = first_item.GetMediaPoolItem()
            if not media_pool or not media or not media_pool.SetSelectedClip(media):
                raise RuntimeError("Could not select the first timeline source clip in the media pool")
            if not resolve.OpenPage("deliver"):
                raise RuntimeError("Could not open Resolve Deliver page")
            if not project.SetCurrentRenderMode(0) or not project.LoadRenderPreset("4500") or project.GetCurrentRenderMode() != 0:
                raise RuntimeError("Resolve did not apply preset 4500 in Individual Clips mode")

            root = render_output_root.expanduser().resolve()
            root.mkdir(parents=True, exist_ok=True)
            target_template, settings = _render_settings_for_timeline(root, first_frame, mark_out)
            directories: list[str] = []
            groups: list[dict[str, Any]] = []
            for source in sources:
                source_name = Path(str(source.get("source_name") or "")).stem
                output_dir = (root / source_name).resolve()
                if not source_name or output_dir.parent != root:
                    raise RuntimeError(f"Invalid Source Name output folder: {output_dir}")
                owner = source_output_owners.get(str(output_dir).casefold())
                if owner is not None:
                    raise RuntimeError(
                        f"Timelines {owner} and {number} resolve to the same Source Name output folder: {output_dir}"
                    )
                source_output_owners[str(output_dir).casefold()] = number
                existing_files = sorted(path for path in output_dir.glob("V1-*.mp4") if path.is_file()) if output_dir.is_dir() else []
                if existing_files:
                    previous = previous_render_states.get(number) or {}
                    previous_groups = {
                        str(group.get("video_id") or ""): str(group.get("target_dir") or "")
                        for group in previous.get("render_source_groups") or []
                        if isinstance(group, dict)
                    }
                    video_id = str(source.get("video_id") or "")
                    import_receipt = run_root / "biliup_imports" / f"{video_id}.json"
                    if (
                        previous.get("render_state") != "failed"
                        or Path(previous_groups.get(video_id) or "").resolve() != output_dir
                        or import_receipt.exists()
                    ):
                        raise RuntimeError(
                            f"Source output folder already contains V1 media and is not safe to retry: {output_dir} "
                            f"({len(existing_files)} files); prior_state={previous.get('render_state')}; "
                            f"import_receipt={import_receipt.exists()}"
                        )
                    intent = {
                        "event": "failed_render_outputs_delete_pending",
                        "timeline_number": number,
                        "video_id": video_id,
                        "output_dir": str(output_dir),
                        "files": [str(path) for path in existing_files],
                    }
                    _append_run_recovery_log(run_root, intent)
                    for file_path in existing_files:
                        if file_path.parent.resolve() != output_dir or not file_path.name.startswith("V1-"):
                            raise RuntimeError(f"Refusing to clean a file outside the failed Resolve output folder: {file_path}")
                        file_path.unlink()
                    _append_run_recovery_log(
                        run_root,
                        {
                            **intent,
                            "event": "failed_render_outputs_cleaned_for_retry",
                            "deleted_count": len(existing_files),
                        },
                    )
                directories.append(str(output_dir))
                groups.append(
                    {
                        "video_id": str(source.get("video_id") or ""),
                        "source_name": source_name,
                        "target_dir": str(output_dir),
                        "expected_count": int(source.get("expected_count") or 0),
                    }
                )

            timeline_state.update(
                project_name=str(project.GetName()),
                timeline_unique_id=str(timeline.GetUniqueId()),
                timeline_match=match,
                render_output_root=str(root),
                render_target_dir_template=str(target_template),
                render_source_directories=directories,
                render_source_groups=groups,
                render_mark_in=first_frame,
                render_mark_out=mark_out,
                render_jobs=[],
                export_state="completed",
            )
            _write_json(render_state_path, timeline_state)

            if not project.SetRenderSettings(settings):
                raise RuntimeError(f"Resolve rejected Source Name output template {target_template}")
            job_id = project.AddRenderJob()
            if not job_id:
                raise RuntimeError(f"Resolve did not add the full-timeline job for {name}")
            job_id = str(job_id)
            added_job_ids.append(job_id)
            job = next((value for value in _job_values(project.GetRenderJobs()) if str(value.get("JobId") or "") == job_id), None)
            status = project.GetRenderJobStatus(job_id) or {}
            mismatches = _verify_render_job(
                job,
                status,
                timeline_name=name,
                source_names=[str(item.get("source_name") or "") for item in sources],
                expected_target_dir=str(target_template),
                acceptable_target_dirs=[str(root), str(root / Path(str(sources[0]["source_name"])).stem)],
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
                if str(status.get("JobStatus") or "").lower() == "ready":
                    project.DeleteRenderJob(job_id)
                    added_job_ids.remove(job_id)
                raise RuntimeError(f"Timeline {number} render readback mismatch: " + "; ".join(mismatches))
            timeline_state.update(
                render_state="queued",
                render_job_id=job_id,
                render_job_ids=[job_id],
                render_target_directory=str(target_template),
                render_settings_applied=settings,
                render_job_readback=job,
                render_job_status=status,
                render_jobs=[
                    {
                        "job_id": job_id,
                        "video_ids": [str(item.get("video_id") or "") for item in sources],
                        "source_names": [Path(str(item.get("source_name") or "")).stem for item in sources],
                        "target_dir_template": str(target_template),
                        "mark_in": first_frame,
                        "mark_out": mark_out,
                        "readback": job,
                        "status": status,
                    }
                ],
            )
            _write_json(render_state_path, timeline_state)
            queued.append({"timeline_number": number, "run_root": str(run_root), "job_id": job_id})
            state.update(jobs=queued, updated_at=_stamp())
            _write_json(state_path, state)
            _event(state_path, timeline_number=number, state="queued", detail=f"job={job_id}; queue_depth={len(queued)}")

        job_ids = [str(item["job_id"]) for item in queued]
        if not project.StartRendering(job_ids):
            statuses = {job_id: project.GetRenderJobStatus(job_id) or {} for job_id in job_ids}
            changed = any(
                str(value.get("JobStatus") or "").lower()
                not in {"ready", "queued", "pending"}
                for value in statuses.values()
            )
            if not changed:
                for job_id in list(added_job_ids):
                    status = project.GetRenderJobStatus(job_id) or {}
                    if str(status.get("JobStatus") or "").lower() == "ready":
                        project.DeleteRenderJob(job_id)
                added_job_ids.clear()
                raise RuntimeError(f"Resolve refused to start the verified batch queue; statuses={statuses}")
            _event(state_path, timeline_number=None, state="start_readback", detail=f"StartRendering returned false; observed statuses={statuses}")
        started = True
        started_at = _stamp()
        started_epoch = time.time()
        state.update(state="running", started_rendering_at=started_at, updated_at=started_at, jobs=queued)
        _write_json(state_path, state)
        _event(state_path, timeline_number=None, state="running", detail=f"Resolve accepted {len(job_ids)} verified jobs in one queue")
        for number, (render_state_path, timeline_state) in run_states.items():
            timeline_state.update(
                render_state="queued",
                render_queue_started_at=started_at,
                render_batch_started_epoch=started_epoch,
                updated_at=started_at,
            )
            _write_json(render_state_path, timeline_state)

        deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
        remaining = set(range(len(queued)))
        last_progress_report = time.monotonic()
        while remaining and time.monotonic() < deadline:
            for index in list(remaining):
                item = queued[index]
                number = int(item["timeline_number"])
                job_id = str(item["job_id"])
                render_state_path, timeline_state = run_states[number]
                status = project.GetRenderJobStatus(job_id) or {}
                status_name = str(status.get("JobStatus") or "")
                timeline_state["render_job_status"] = status
                timeline_state["render_jobs"][0]["status"] = status
                timeline_state["render_progress"] = status.get("CompletionPercentage")
                output_progress = _render_output_progress(timeline_state)
                timeline_state["render_output_progress"] = output_progress
                if status_name.lower() in {"complete", "completed", "render complete"}:
                    timeline_state.setdefault("render_started_at", started_at)
                    timeline_state.setdefault("render_started_epoch", started_epoch)
                    source_receipt = _read_json(Path(item["run_root"]) / "timeline_sources.json") or {}
                    output_audit = _verify_render_output_files(
                        render_output_root,
                        source_receipt.get("sources") or [],
                        started_epoch,
                    )
                    timeline_state["render_output_audit"] = output_audit
                    timeline_state["render_finished_at"] = _stamp()
                    if output_audit["status"] == "passed":
                        timeline_state.update(render_state="completed", terminal="completed", render_final_status=status)
                    else:
                        timeline_state.update(
                            render_state="failed",
                            terminal="partial",
                            render_final_status=status,
                            render_output_error="Rendered files do not match Source Name folders and ALE/EDL counts",
                        )
                    _write_json(render_state_path, timeline_state)
                    _event(
                        state_path,
                        timeline_number=number,
                        state=timeline_state["render_state"],
                        detail=f"job={job_id}; output_audit={output_audit['status']}",
                    )
                    remaining.remove(index)
                elif status_name.lower() in {"failed", "cancelled", "canceled"}:
                    timeline_state.update(
                        render_state="failed",
                        terminal="partial",
                        render_final_status=status,
                        render_error=f"Resolve render job reached terminal state {status_name!r}",
                        render_finished_at=_stamp(),
                    )
                    _write_json(render_state_path, timeline_state)
                    _event(state_path, timeline_number=number, state="failed", detail=f"job={job_id}; status={status_name}")
                    remaining.remove(index)
                else:
                    normalized_status = status_name.lower().replace("_", " ")
                    is_running = "render" in normalized_status or "progress" in normalized_status
                    if is_running:
                        timeline_state["render_state"] = "running"
                        if not timeline_state.get("render_started_at"):
                            timeline_state["render_started_at"] = _stamp()
                            timeline_state["render_started_epoch"] = time.time()
                    _write_json(render_state_path, timeline_state)
            state["jobs"] = queued
            state["updated_at"] = _stamp()
            _write_json(state_path, state)
            if time.monotonic() - last_progress_report >= 30 and remaining:
                last_progress_report = time.monotonic()
                summaries = []
                for index in sorted(remaining):
                    item = queued[index]
                    status = project.GetRenderJobStatus(str(item["job_id"])) or {}
                    output_progress = _render_output_progress(run_states[int(item["timeline_number"])][1])
                    summaries.append(
                        f"Timeline {item['timeline_number']}={status.get('JobStatus')} {status.get('CompletionPercentage')}%; "
                        f"files={output_progress['observed_total']}/{output_progress['expected_total']}"
                    )
                _event(state_path, timeline_number=None, state="progress", detail="; ".join(summaries))
            if remaining:
                time.sleep(POLL_SECONDS)

        if remaining:
            for index in remaining:
                item = queued[index]
                render_state_path, timeline_state = run_states[int(item["timeline_number"])]
                timeline_state.update(
                    render_state="timed_out",
                    terminal="partial",
                    render_timeout_seconds=RENDER_TIMEOUT_SECONDS,
                    render_error="Resolve queue observation timed out; no render job was cancelled",
                )
                _write_json(render_state_path, timeline_state)
            state.update(state="timed_out", error="Resolve queue observation timed out; jobs were not cancelled")
            _write_json(state_path, state)
            _event(state_path, timeline_number=None, state="timed_out", detail="jobs remain in Resolve; none were cancelled")
            return 3
        state.update(state="completed" if all(value[1].get("render_state") == "completed" for value in run_states.values()) else "partial")
        state["updated_at"] = _stamp()
        state["finished_at"] = state["updated_at"]
        _write_json(state_path, state)
        _event(state_path, timeline_number=None, state=state["state"], detail=f"jobs={len(queued)}")
        return 0 if state["state"] == "completed" else 3
    except Exception as exc:  # noqa: BLE001 - preserve queue ownership and per-timeline failures.
        error = f"{type(exc).__name__}: {exc}"
        for render_state_path, timeline_state in run_states.values():
            if timeline_state.get("render_state") in {"starting", "queued"}:
                timeline_state.update(
                    export_state=(
                        "completed"
                        if timeline_state.get("export_state") == "completed"
                        else "failed"
                    ),
                    render_state="failed",
                    terminal="partial",
                    render_error=error,
                    updated_at=_stamp(),
                )
                _write_json(render_state_path, timeline_state)
        state.update(state="partial" if started else "failed", error=error, traceback=traceback.format_exc(), updated_at=_stamp())
        _write_json(state_path, state)
        _event(state_path, timeline_number=None, state=state["state"], detail=error)
        return 3
    finally:
        if not started and project is not None:
            for job_id in list(added_job_ids):
                try:
                    status = project.GetRenderJobStatus(job_id) or {}
                    if str(status.get("JobStatus") or "").lower() == "ready":
                        project.DeleteRenderJob(job_id)
                except Exception:  # noqa: BLE001
                    pass
        if project is not None and previous_timeline is not None:
            try:
                project.SetCurrentTimeline(previous_timeline)
                if previous_timecode:
                    previous_timeline.SetCurrentTimecode(previous_timecode)
            except Exception:  # noqa: BLE001
                pass
        if resolve is not None and previous_page:
            try:
                resolve.OpenPage(previous_page)
            except Exception:  # noqa: BLE001
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Queue and render a batch of numbered Resolve timelines.")
    parser.add_argument("--batch-plan", type=Path)
    parser.add_argument("--render-output-root", type=Path, default=Path(r"E:\clip\a"))
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--observe-existing", action="store_true", help="observe recorded Resolve job IDs without starting or changing jobs")
    args = parser.parse_args(argv)
    if args.observe_existing:
        return _observe_existing(args.state, args.render_output_root)
    if not args.batch_plan:
        parser.error("--batch-plan is required unless --observe-existing is set")
    return _run(args.batch_plan, args.render_output_root, args.state)


if __name__ == "__main__":
    raise SystemExit(main())
