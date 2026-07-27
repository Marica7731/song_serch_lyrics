"""Build directly usable search prompts for unresolved song slices."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


TARGETS = {
    "l64ztRsS6XI": "comment_precheck_20260727_l64_resolved.json",
    "igsLpt3R58E": "comment_precheck_20260727_igsLpt3R58E_resolved.json",
    "_V2TtbsnmHo": "comment_precheck_20260727__V2TtbsnmHo_resolved.json",
}


def _read_srt(path: Path) -> str:
    if not path.exists():
        return "未提供"
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    chunks: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        chunks.append(line)
    return " ".join(chunks)[:1800] or "未提供"


def _srt_for(root: Path, video_id: str, event_number: int) -> Path | None:
    for path in root.rglob(f"V1-{event_number:04d}*{video_id}*.srt"):
        return path
    for path in root.rglob(f"V1-{event_number:04d}*{video_id}*.SRT"):
        return path
    return None


def build(work_root: Path, output: Path, date: str) -> tuple[int, int]:
    entries: list[tuple[str, dict, str]] = []
    for video_id, filename in TARGETS.items():
        payload = json.loads((work_root / filename).read_text(encoding="utf-8-sig"))
        item = next(i for i in payload["items"] if i["video_id"] == video_id)
        for row in item["slice_decisions"]:
            if row.get("song") not in {"未确认", "未确定", ""}:
                continue
            srt = _srt_for(work_root.parent.parent / "a", video_id, int(row["event_number"]))
            asr = _read_srt(srt) if srt else "未提供"
            entries.append((video_id, row, asr))
    lines = [
        f"文件名：未确定歌曲搜歌_[{date}]_VTuber_第01组.md",
        "",
        f"# 未确定歌曲搜歌提示词（{len(entries)} 条）",
        "",
        "请逐条联网搜索并核对。优先使用 ASR 中连续日文歌词、官方歌词页、官方发行页或可信音乐平台；不要只凭评论候选猜测。",
        "每条请返回：编号、标准歌名、标准原唱/作者，并说明命中的歌词证据和来源链接。无法确认时保留 `未确定 - 未确定`。",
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
                "请搜索并输出：`歌名 - 歌手`；附 1 个可靠来源链接和一句歌词命中说明。",
                "",
            ]
        )
    output.write_text("\n".join(lines), encoding="utf-8")
    return len(entries), len(set(video_id for video_id, _, _ in entries))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("work_root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--date", default="2026-07-27")
    args = parser.parse_args()
    entries, videos = build(args.work_root, args.output, args.date)
    print(f"SEARCH_PROMPT_OK entries={entries} videos={videos} output={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
