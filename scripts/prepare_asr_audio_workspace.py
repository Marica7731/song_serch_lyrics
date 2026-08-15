"""Migrate and prune the external ASR audio workspace without running ASR."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (  # noqa: E402
    _group_all_timeline_pairs,
    _load_ignored_edl_events,
    _resolve_timeline_pairs,
)
from scripts.materialize_edl_audio_slices import (  # noqa: E402
    _resolve_ffmpeg,
    build_slice_plan,
    prepare_materialization_workspace,
    recycle_unrelated_audio_slice_directories,
)


def prepare_workspace(root: Path, work_root: Path) -> dict:
    root = root.resolve()
    work_root = work_root.resolve()
    pairs = _resolve_timeline_pairs(root, None, None)
    ignored = _load_ignored_edl_events(root)
    events_by_video = _group_all_timeline_pairs(
        pairs,
        ignored_edl_events=ignored,
    )
    video_ids = set(events_by_video)
    ffmpeg = _resolve_ffmpeg(None)
    ffprobe = ffmpeg.with_name(
        "ffprobe.exe" if ffmpeg.suffix.lower() == ".exe" else "ffprobe"
    )
    plan = []
    for pair in pairs:
        plan.extend(
            build_slice_plan(
                root=root,
                edl_path=pair.edl,
                ale_path=pair.ale,
                selected_video_ids=video_ids,
                output_root=work_root,
                audio_format="wav",
                require_all_selected=False,
                ffprobe=ffprobe,
            )
        )
    if len(plan) != sum(len(events) for events in events_by_video.values()):
        raise ValueError(
            f"slice plan/event count mismatch: {len(plan)} != "
            f"{sum(len(events) for events in events_by_video.values())}"
        )
    prune = recycle_unrelated_audio_slice_directories(work_root, video_ids)
    cleanup = prepare_materialization_workspace(
        work_root,
        plan,
        work_root / "materialized_audio_slices.json",
    )
    return {
        "root": str(root),
        "work_root": str(work_root),
        "videos": len(video_ids),
        "events": len(plan),
        "migrated": cleanup.get("migrated", []),
        "resumable": len(cleanup.get("resumable", [])),
        "recycled": [*prune.get("recycled", []), *cleanup.get("recycled", [])],
        "ignored": prune.get("ignored", []),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--work-root", type=Path, required=True)
    args = parser.parse_args()
    report = prepare_workspace(args.root, args.work_root)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(
        f"ASR_WORKSPACE_PREPARE_OK videos={report['videos']} "
        f"events={report['events']} migrated={len(report['migrated'])} "
        f"resumable={report['resumable']} recycled={len(report['recycled'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
