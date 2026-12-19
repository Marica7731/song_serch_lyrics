"""Build directly usable search prompts for unresolved song slices."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.prompt_rules import JAPANESE_LYRIC_SEARCH_RULE


TARGETS = {
    "l64ztRsS6XI": "comment_precheck_20260727_l64_resolved.json",
    "igsLpt3R58E": "comment_precheck_20260727_igsLpt3R58E_resolved.json",
    "_V2TtbsnmHo": "comment_precheck_20260727__V2TtbsnmHo_resolved.json",
}


def _read_srt(path: Path, max_chars: int = 4200) -> str:
    if not path.exists():
        return "未提供"
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    chunks: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        chunks.append(line)
    joined = " ".join(chunks)
    if not joined:
        return "未提供"
    if len(joined) <= max_chars:
        return joined
    # Keep both the opening and closing lyrics. A short hook at the end of a
    # slice is often the only searchable part, so a head-only truncation is
    # particularly harmful for the unresolved queue.
    head_chars = max_chars // 2
    tail_chars = max_chars - head_chars
    return f"{joined[:head_chars]}\n...[ASR 中间省略，仍需按连续歌词检索]...\n{joined[-tail_chars:]}"


def _srt_for(root: Path, video_id: str, event_number: int) -> Path | None:
    for path in root.rglob(f"V1-{event_number:04d}*{video_id}*.srt"):
        return path
    for path in root.rglob(f"V1-{event_number:04d}*{video_id}*.SRT"):
        return path
    return None


def _row_is_unresolved(row: dict) -> bool:
    unknown = {"", "未确认", "未确定", "unknown", "unresolved", "不确定"}
    song = str(row.get("song") or row.get("title") or "").strip().lower()
    artist = str(row.get("artist") or row.get("singer") or "").strip().lower()
    return song in unknown or artist in unknown or "未确认" in song or "未确定" in song


def _load_payload_items(work_root: Path, precheck: Path | None) -> list[tuple[dict, dict, Path]]:
    """Return ``(payload, video_item, source_root)`` for the requested inputs."""
    payloads: list[dict] = []
    if precheck is not None:
        payloads.append(json.loads(precheck.read_text(encoding="utf-8-sig")))
    else:
        for filename in TARGETS.values():
            path = work_root / filename
            if path.exists():
                payloads.append(json.loads(path.read_text(encoding="utf-8-sig")))

    result: list[tuple[dict, dict, Path]] = []
    for payload in payloads:
        source_root = Path(str(payload.get("root_dir") or (work_root.parent.parent / "a")))
        for item in payload.get("items", []):
            result.append((payload, item, source_root))
    return result


def build(work_root: Path, output: Path, date: str, precheck: Path | None = None) -> tuple[int, int]:
    entries: list[tuple[str, dict, str]] = []
    for _payload, item, source_root in _load_payload_items(work_root, precheck):
        video_id = str(item.get("video_id") or "未知视频")
        for row in item.get("slice_decisions", []):
            if not _row_is_unresolved(row):
                continue
            try:
                event_number = int(row["event_number"])
            except (KeyError, TypeError, ValueError):
                event_number = 0
            srt = _srt_for(source_root, video_id, event_number) if event_number else None
            asr = _read_srt(srt) if srt else "未提供"
            entries.append((video_id, row, asr))
    lines = [
        f"文件名：未确定歌曲搜歌_[{date}]_VTuber_第01组.md",
        "",
        f"# 未确定歌曲搜歌提示词（{len(entries)} 条）",
        "",
        "请以完整 ASR 歌词和独立联网检索为主，结合评论候选（仅作低权重辅助线索，不得跳过搜索或直接采信）核对歌名与歌手。可使用具有合理置信度的网站，不要求官网、固定来源数量或返回链接；不要因为第一轮没有直接命中就批量写未确定。",
        JAPANESE_LYRIC_SEARCH_RULE,
        "输出时只写标准 `歌名 - 歌手`。日文歌曲使用日文原标题，术力口/VOCALOID/UTAU/CeVIO 使用 `P主 feat.音源`；不要输出查询词、建议搜索片段、URL、来源、证据或核验散文。",
        "只有相关搜索后仍无合理候选，或同名候选与 ASR/评论冲突且无法区分时，才写 `未确定 - 未确定`。",
        "",
    ]
    for number, (video_id, row, asr) in enumerate(entries, 1):
        lines.extend(
            [
                f"## {number:02d}. {video_id} / EDL 事件 #{row['event_number']}",
                f"时间：{row['source_in']} ~ {row['source_out']}",
                f"切片文件：V1-{int(row['event_number']):04d}_{video_id}.wav",
                f"评论候选：{row.get('matched_comment') or '未提供'}",
                f"原始原因：{row.get('reason') or '未提供'}",
                "ASR：",
                "```text",
                asr,
                "```",
                "请自行搜索并只输出：`歌名 - 歌手`；不要附链接、来源、查询记录或建议搜索片段。",
                "",
            ]
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines), encoding="utf-8")
    return len(entries), len(set(video_id for video_id, _, _ in entries))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("work_root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--date", default="2026-07-27")
    parser.add_argument(
        "--precheck",
        type=Path,
        default=None,
        help="Use one arbitrary precheck JSON instead of the three legacy hard-coded files.",
    )
    args = parser.parse_args()
    entries, videos = build(args.work_root, args.output, args.date, args.precheck)
    print(f"SEARCH_PROMPT_OK entries={entries} videos={videos} output={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
