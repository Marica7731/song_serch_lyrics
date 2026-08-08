"""Write final Markdown songlists for videos that passed comment precheck."""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (  # noqa: E402
    _extract_video_date,
    _group_all_timeline_pairs,
    _load_ignored_edl_events,
    _resolve_timeline_pairs,
    final_song_identity_error,
    has_independent_verification_evidence,
    independent_verification_url,
)


UNCONFIRMED_MARKER = "未确认"
UNRESOLVED_MARKERS = ("未确定", "待核对", "未記載", UNCONFIRMED_MARKER)
VERIFIED_ROW_DECISIONS = {"verified_source", "verified_asr"}
PENDING_DECISIONS = {
    "needs_asr",
    "pending_asr",
    "needs_web",
    "pending_web",
    "pending_verification",
    "use_comment",
    "needs_title_review",
    "comment_candidate_complete",
}
EXPLICIT_UNRESOLVED_STATES = {
    # This is deliberately a single, explicit terminal state.  Ordinary
    # needs_asr/use_comment/pending rows must remain blocked even when the
    # legacy --allow-unconfirmed compatibility flag is supplied.
    "final_unconfirmed",
}


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _format_date(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
    return ""


def _info_metadata(info_dir: Path, video_id: str) -> tuple[str, str]:
    path = info_dir / f"{video_id}.info.json"
    if not path.is_file():
        return "", ""
    data = _load_json(path)
    if not isinstance(data, dict):
        return "", ""
    date = _format_date(str(data.get("upload_date") or data.get("release_date") or ""))
    if not date:
        timestamp = data.get("release_timestamp") or data.get("timestamp")
        if isinstance(timestamp, (int, float)):
            date = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")
    channel = str(data.get("channel") or data.get("uploader") or "").strip()
    return date, channel


def _event_summary(events: list[Any]) -> str:
    timelines = sorted({event.timeline for event in events})
    event_numbers = [event.index for event in events]
    timeline_text = " + ".join(f"`{timeline}.ale` + `{timeline}.edl`" for timeline in timelines)
    if not event_numbers:
        return f"{timeline_text}，共 0 段"
    if len(event_numbers) == 1:
        event_text = f"事件 #{event_numbers[0]}"
    elif event_numbers == list(range(event_numbers[0], event_numbers[-1] + 1)):
        event_text = f"事件 #{event_numbers[0]}～#{event_numbers[-1]}"
    else:
        event_text = "事件 " + "、".join(f"#{number}" for number in event_numbers)
    return f"{timeline_text}，{event_text}，共 {len(event_numbers)} 段"


def _display_name(item: dict[str, Any], channel: str, source_name: str = "") -> str:
    if channel:
        return channel
    folder_name = str(item.get("folder_name") or source_name or "").strip()
    folder_name = re.sub(
        r"^\[\d{4}-\d{2}-\d{2}\]\[[A-Za-z0-9_-]{11}\]",
        "",
        folder_name,
    ).strip()
    if folder_name:
        short_name = re.split(r"[【\[]", folder_name, maxsplit=1)[0].strip()
        return short_name or folder_name
    return "VTuber"


def _validated_rows(
    item: dict[str, Any],
    *,
    allow_unconfirmed: bool = False,
    allow_needs_asr: bool = False,
) -> list[dict[str, Any]]:
    rows = [
        dict(row)
        for row in item.get("slice_decisions", [])
        if row.get("decision") != "ignored_small_slice"
    ]
    if len(rows) != item.get("expected_count"):
        raise ValueError(
            f"{item.get('video_id', '?')}: rows {len(rows)} != expected {item.get('expected_count')}"
        )
    for index, row in enumerate(rows, 1):
        title = str(row.get("song") or "").strip()
        artist = str(row.get("artist") or "").strip()
        unresolved = (
            not title
            or not artist
            or any(marker in title or marker in artist for marker in UNRESOLVED_MARKERS)
        )
        naming_error = "" if unresolved else final_song_identity_error(title, artist)
        evidence = str(row.get("evidence") or row.get("reason") or "")
        verified = (
            row.get("decision") in VERIFIED_ROW_DECISIONS
            and has_independent_verification_evidence(evidence)
        )
        if unresolved or naming_error or not verified:
            state = str(
                row.get("identity_status")
                or row.get("status")
                or row.get("verification_status")
                or ""
            ).strip().casefold()
            decision = str(row.get("decision") or "").strip().casefold()
            item_decision = str(item.get("decision") or "").strip().casefold()
            explicitly_unresolved = (
                state in EXPLICIT_UNRESOLVED_STATES
                or decision in EXPLICIT_UNRESOLVED_STATES
            )
            reason = (
                "已完成检索但歌名或歌手仍无法唯一确认"
                if explicitly_unresolved
                else "尚未完成 ASR/联网核验"
                if (
                    decision in PENDING_DECISIONS
                    or item_decision in PENDING_DECISIONS
                    or not verified
                )
                else naming_error
                if naming_error
                else "歌名或歌手未确认"
            )
            # ``--allow-unconfirmed`` is reserved for rows that an upstream
            # ASR/web review explicitly marked unresolved.  It must not turn
            # ordinary ``needs_asr`` or ``use_comment`` candidates into a
            # bulk placeholder just because a catalog query missed them.
            if allow_unconfirmed and explicitly_unresolved:
                candidate = f"{title or '未填写'} / {artist or '未填写'}"
                row["song"] = UNCONFIRMED_MARKER
                row["artist"] = UNCONFIRMED_MARKER
                row["_unconfirmed"] = True
                row["_unconfirmed_reason"] = f"候选 {candidate}；{reason}"
                continue
            state_label = "未确认" if explicitly_unresolved else "待核验"
            raise ValueError(
                f"{item.get('video_id', '?')}: final songlist blocked at row {index}: "
                f"{title} / {artist}: {state_label}，{reason}；"
                "不会生成不完整歌单"
            )
    return rows


def render_songlist(
    item: dict[str, Any],
    events: list[Any],
    *,
    date: str,
    channel: str,
    allow_unconfirmed: bool = False,
    allow_needs_asr: bool = False,
) -> tuple[str, str]:
    video_id = str(item["video_id"])
    rows = _validated_rows(
        item,
        allow_unconfirmed=allow_unconfirmed,
        allow_needs_asr=allow_needs_asr,
    )
    if len(events) != len(rows):
        raise ValueError(f"{video_id}: timeline events {len(events)} != rows {len(rows)}")
    for position, (row, event) in enumerate(zip(rows, events, strict=True), 1):
        if (row.get("source_in"), row.get("source_out")) != (event.src_in, event.src_out):
            raise ValueError(f"{video_id}: row {position} does not match EDL source range")

    filename = f"歌单_[{date}][{video_id}]_VTuber.md"
    display_name = _display_name(item, channel, events[0].source_name if events else "")
    unconfirmed = [
        (position, row, event)
        for position, (row, event) in enumerate(zip(rows, events, strict=True), 1)
        if row.get("_unconfirmed")
    ]
    source_notes = [
        f"- 来源核对：`youtube_comment_raw/{video_id}.info.json` 仅作为候选；"
        "已确认条目按 EDL 事件记录完成独立来源证据核验。"
    ]
    source_note = "\n".join(source_notes)
    lines = [
        f"文件名：{filename}",
        "",
        f"# [{date}][{video_id}] {display_name}",
        "",
        f"- YouTube：https://www.youtube.com/watch?v={video_id}",
        source_note,
        f"- 对齐：{_event_summary(events)}；以下时间统一使用 EDL `src_in/src_out`。",
        "",
        "## 主结果",
        "",
        "命名用歌单：",
        "",
        "```text",
    ]
    for index, row in enumerate(rows, 1):
        lines.append(f"{index:02d}. {row['song']} - {row['artist']}")
    lines.extend(["```", "", "### 开始时间索引", "", "```text"])
    for index, row in enumerate(rows, 1):
        lines.append(f"{row['source_in']} {index:02d}. {row['song']} / {row['artist']}")
    lines.extend(["```", "", "### 起止时间索引", "", "```text"])
    for index, row in enumerate(rows, 1):
        lines.append(
            f"{row['source_in']} ~ {row['source_out']} {index:02d}. {row['song']} / {row['artist']}"
        )
    lines.extend(["```", "", "### 独立核验证据", ""])
    verified_evidence_rows = [
        (
            index,
            row,
            independent_verification_url(
                str(row.get("evidence") or row.get("reason") or "")
            ),
        )
        for index, row in enumerate(rows, 1)
        if not row.get("_unconfirmed")
    ]
    for index, row, url in verified_evidence_rows:
        lines.append(f"- {index:02d}. {row['song']} / {row['artist']} | {url}")
    lines.extend(
        [
            "",
            "### 规范化备注",
            "",
            "- 已确认条目的歌名、歌手与合成音声音源已完成规范化；"
            "时间戳保持 EDL 原始 source 范围。",
            "",
            "### 需人工核对：已核验仍无法确认的歌曲",
            "",
        ]
    )
    if unconfirmed:
        for position, _row, event in unconfirmed:
            lines.append(
                f"- {position:02d}. EDL 事件 #{event.index}，"
                f"`{event.src_in} ~ {event.src_out}`："
                f"{_row.get('_unconfirmed_reason', '未确认')}。"
            )
    else:
        lines.append("无。")
    lines.append("")
    return filename, "\n".join(lines)


def write_songlists(
    precheck_path: Path,
    video_ids: list[str],
    *,
    root_dir: Path | None = None,
    output_dir: Path | None = None,
    info_dir: Path | None = None,
    overwrite: bool = False,
    dry_run: bool = False,
    allow_unconfirmed: bool = False,
    allow_needs_asr: bool = False,
) -> list[dict[str, Any]]:
    payload = _load_json(precheck_path)
    root = root_dir or Path(payload["root_dir"])
    output_root = output_dir or root
    info_root = info_dir or root / "youtube_comment_raw"
    items = {item["video_id"]: item for item in payload["items"]}
    events_by_video = _group_all_timeline_pairs(
        _resolve_timeline_pairs(root, None, None),
        ignored_edl_events=_load_ignored_edl_events(root),
    )
    results: list[dict[str, Any]] = []

    for video_id in video_ids:
        if video_id not in items:
            raise ValueError(f"{video_id}: not found in precheck JSON")
        item = items[video_id]
        info_date, channel = _info_metadata(info_root, video_id)
        events = events_by_video.get(video_id, [])
        source_date = next(
            (
                _extract_video_date(event.source_name)
                for event in events
                if _extract_video_date(event.source_name)
            ),
            "",
        )
        date = item.get("date") or info_date or source_date
        if not date:
            raise ValueError(f"{video_id}: no date in folder or info JSON")
        expected_filename = f"歌单_[{date}][{video_id}]_VTuber.md"
        path = output_root / expected_filename
        try:
            filename, text = render_songlist(
                item,
                events,
                date=date,
                channel=channel,
                allow_unconfirmed=allow_unconfirmed,
                allow_needs_asr=allow_needs_asr,
            )
        except ValueError as exc:
            # 缺口只隔离当前视频；已完成的视频仍可交付，但不为当前视频
            # 写入带占位身份的正式歌单。
            if "不会生成不完整歌单" not in str(exc):
                raise
            results.append(
                {
                    "video_id": video_id,
                    "path": str(path),
                    "songs": item["expected_count"],
                    "blocked": True,
                    "reason": str(exc),
                    "written": False,
                }
            )
            continue
        if path.exists() and not overwrite:
            raise FileExistsError(f"{path} already exists; pass --overwrite to replace it")
        if not dry_run:
            path.write_text(text, encoding="utf-8")
        results.append(
            {
                "video_id": video_id,
                "path": str(path),
                "songs": item["expected_count"],
                "blocked": False,
                "unconfirmed": len(
                    re.findall(
                        rf"^\d{{2}}\. {re.escape(UNCONFIRMED_MARKER)} - "
                        rf"{re.escape(UNCONFIRMED_MARKER)}$",
                        text,
                        flags=re.MULTILINE,
                    )
                ),
                "written": not dry_run,
            }
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("precheck_json", type=Path)
    parser.add_argument("--video-id", action="append", required=True)
    parser.add_argument("--root-dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--info-dir", type=Path)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--allow-unconfirmed",
        action="store_true",
        help="Deprecated compatibility flag; incomplete final songlists are always blocked.",
    )
    parser.add_argument(
        "--allow-needs-asr",
        action="store_true",
        help="Compatibility flag only; every non-placeholder row still requires verified_source/verified_asr evidence.",
    )
    args = parser.parse_args()

    results = write_songlists(
        args.precheck_json.resolve(),
        args.video_id,
        root_dir=args.root_dir.resolve() if args.root_dir else None,
        output_dir=args.output_dir.resolve() if args.output_dir else None,
        info_dir=args.info_dir.resolve() if args.info_dir else None,
        overwrite=args.overwrite,
        dry_run=args.dry_run,
        allow_unconfirmed=args.allow_unconfirmed,
        allow_needs_asr=args.allow_needs_asr,
    )
    print(json.dumps({"written": results}, ensure_ascii=False, indent=2))
    # A blocked video is a real workflow failure even when other videos were
    # written successfully. Keep the per-video results on stdout, but fail
    # closed so BAT/subprocess callers cannot mistake a partial batch for
    # success.
    return 2 if any(result.get("blocked") is True for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
