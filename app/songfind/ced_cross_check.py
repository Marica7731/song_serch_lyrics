#!/usr/bin/env python3
"""Independent CED-mini stereo cross-check for GPT songlist timestamps.

Compares existing Whisper-JA + GPT songlist intervals against an independent
CED-mini + stereo Mid/Side scan (ported from MIT-licensed
eXl5eQ/youtube-song-segmenter). NEVER replaces GPT naming or auto-edits
songlist timestamps; strictly emits review hints:
  - missed_song_candidates (unmatched CED main singing intervals)
  - intro_outro_diffs (large start/end deltas such as missed long intros)
  - possible_spoken_truncations (short CED fragments adjacent to a song)

Refuses mono audio explicitly because duplicating mono to stereo cannot
recover Mid/Side accompaniment separation.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_CED_DIR = Path(
    os.environ.get(
        "CED_MINI_MODEL_DIR",
        r"G:\codex-work\auto_karaoke_clip_sop\models\ced_mini",
    )
)
DEFAULT_SEGMENTER_SCRIPT = Path(
    os.environ.get(
        "CED_SEGMENTER_SCRIPT",
        r"G:\codex-work\auto_karaoke_clip_sop\scripts\blind_segmenter.py",
    )
)
DEFAULT_TIMESTAMP_RE = re.compile(
    r"^\s*(?:\d+[.)]\s*)?(\d{1,2}:\d{2}(?::\d{2})?)\s*[-–~〜]\s*(\d{1,2}:\d{2}(?::\d{2})?)\s+(.+?)\s*$"
)


def parse_timestamp_sec(text: str) -> float:
    parts = [int(p) for p in text.strip().split(":")]
    if len(parts) == 2:
        return float(parts[0] * 60 + parts[1])
    if len(parts) == 3:
        return float(parts[0] * 3600 + parts[1] * 60 + parts[2])
    raise ValueError(f"Unsupported timestamp format: {text}")


def interval_iou(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    inter = max(0.0, min(a_end, b_end) - max(a_start, b_start))
    if inter <= 0.0:
        return 0.0
    union = max(a_end, b_end) - min(a_start, b_start)
    return inter / union if union > 0.0 else 0.0


def parse_songlist_text(text: str) -> list[dict[str, Any]]:
    songs: list[dict[str, Any]] = []
    for line in text.splitlines():
        m = DEFAULT_TIMESTAMP_RE.match(line)
        if not m:
            continue
        start_s = parse_timestamp_sec(m.group(1))
        end_s = parse_timestamp_sec(m.group(2))
        if end_s <= start_s:
            continue
        songs.append(
            {
                "index": len(songs) + 1,
                "start": round(start_s, 2),
                "end": round(end_s, 2),
                "label": m.group(3).strip(),
            }
        )
    return songs


def probe_audio_channels(media_path: Path) -> int:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=channels",
            "-of",
            "default=nw=1:nk=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return int(proc.stdout.strip().splitlines()[0])


def compare_intervals(
    songlist_songs: list[dict[str, Any]],
    ced_songs: list[dict[str, Any]],
    ced_short_candidates: list[dict[str, Any]] | None = None,
    *,
    iou_threshold: float = 0.5,
    diff_alert_sec: float = 10.0,
    truncation_gap_sec: float = 45.0,
) -> dict[str, Any]:
    """Compare GPT songlist intervals vs independent CED-mini intervals."""
    short_list = list(ced_short_candidates or [])
    candidates: list[tuple[float, int, int]] = []
    for si, song in enumerate(songlist_songs):
        for ci, ced in enumerate(ced_songs):
            iou = interval_iou(
                float(song["start"]),
                float(song["end"]),
                float(ced["start"]),
                float(ced["end"]),
            )
            if iou >= iou_threshold:
                candidates.append((iou, si, ci))
    candidates.sort(reverse=True)

    used_s: set[int] = set()
    used_c: set[int] = set()
    paired: list[dict[str, Any]] = []
    intro_outro_diffs: list[dict[str, Any]] = []
    possible_truncations: list[dict[str, Any]] = []

    for iou, si, ci in candidates:
        if si in used_s or ci in used_c:
            continue
        used_s.add(si)
        used_c.add(ci)
        song = songlist_songs[si]
        ced = ced_songs[ci]
        d_start = round(float(ced["start"]) - float(song["start"]), 2)
        d_end = round(float(ced["end"]) - float(song["end"]), 2)
        row = {
            "song_index": song.get("index", si + 1),
            "label": song.get("label", ""),
            "song_start": float(song["start"]),
            "song_end": float(song["end"]),
            "ced_start": float(ced["start"]),
            "ced_end": float(ced["end"]),
            "delta_start_sec": d_start,
            "delta_end_sec": d_end,
            "iou": round(iou, 3),
        }
        paired.append(row)
        if abs(d_start) >= diff_alert_sec or abs(d_end) >= diff_alert_sec:
            intro_outro_diffs.append(row)

        for sh in short_list:
            sh_start, sh_end = float(sh["start"]), float(sh["end"])
            # Short CED fragment overlaps the song tail or sits right after CED end
            overlaps_song = max(0.0, min(sh_end, float(song["end"])) - max(sh_start, float(song["start"]))) > 5.0
            near_ced_end = 0.0 <= (sh_start - float(ced["end"])) <= truncation_gap_sec
            if overlaps_song or near_ced_end:
                possible_truncations.append(
                    {
                        "song_index": song.get("index", si + 1),
                        "label": song.get("label", ""),
                        "ced_end": float(ced["end"]),
                        "song_end": float(song["end"]),
                        "short_start": sh_start,
                        "short_end": sh_end,
                        "short_duration": round(sh_end - sh_start, 1),
                    }
                )

    missed = [ced for ci, ced in enumerate(ced_songs) if ci not in used_c]
    unmatched_songlist = [song for si, song in enumerate(songlist_songs) if si not in used_s]
    return {
        "paired_count": len(paired),
        "songlist_count": len(songlist_songs),
        "ced_main_count": len(ced_songs),
        "ced_short_count": len(short_list),
        "paired": sorted(paired, key=lambda x: x["song_index"]),
        "missed_song_candidates": missed,
        "unmatched_songlist": unmatched_songlist,
        "intro_outro_diffs": sorted(intro_outro_diffs, key=lambda x: x["song_index"]),
        "possible_spoken_truncations": possible_truncations,
    }


def run_ced_cross_check(
    stereo_media: Path,
    songlist_songs: list[dict[str, Any]],
    out_dir: Path,
    *,
    ced_dir: Path = DEFAULT_CED_DIR,
    segmenter_script: Path = DEFAULT_SEGMENTER_SCRIPT,
    cpu_threads: int = 4,
    min_song_sec: float = 60.0,
) -> dict[str, Any]:
    """Run optional non-blocking CED-mini stereo cross-check; skip cleanly if unavailable."""
    if not stereo_media.is_file():
        return {"status": "skipped", "reason": "stereo_media_missing"}
    try:
        channels = probe_audio_channels(stereo_media)
    except Exception as exc:
        return {"status": "skipped", "reason": f"probe_failed:{type(exc).__name__}"}
    if channels < 2:
        return {"status": "skipped", "reason": f"mono_input_channels_{channels}_cannot_recover_mid_side"}
    if not (ced_dir / "model.onnx").is_file() or not segmenter_script.is_file():
        return {"status": "skipped", "reason": "ced_model_or_script_missing"}

    out_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "py",
            "-3.11",
            "-B",
            "-X",
            "utf8",
            str(segmenter_script),
            str(stereo_media),
            "--out",
            str(out_dir),
            "--ced-dir",
            str(ced_dir),
            "--min-song-sec",
            str(min_song_sec),
            "--cpu-threads",
            str(cpu_threads),
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if proc.returncode != 0:
        return {"status": "failed", "reason": f"segmenter_exit_{proc.returncode}", "stderr": proc.stderr[-500:]}

    seg_data = json.loads((out_dir / "segments.json").read_text(encoding="utf-8"))
    report = compare_intervals(
        songlist_songs,
        seg_data.get("songs") or [],
        seg_data.get("short_candidates") or [],
    )
    report["status"] = "ok"
    report["source_channels"] = channels
    report["segments_json"] = str(out_dir / "segments.json")
    (out_dir / "ced_cross_check.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return report
