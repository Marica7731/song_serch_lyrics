"""Compare the sealed independent decisions with the historical songlist once."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any


VIDEO_SECTION_RE = re.compile(
    r"(?ms)^文件名：歌单_\[[^\]]+\]\[(?P<video>[A-Za-z0-9_-]{11})\]_VTuber\.md\s*$"
    r"(?P<body>.*?)(?=^文件名：歌单_\[[^\]]+\]\[[A-Za-z0-9_-]{11}\]_VTuber\.md|\Z)"
)
MAIN_BLOCK_RE = re.compile(r"(?ms)^## 主歌单\s*\n\s*```text\s*\n(.*?)\n```")
MAIN_LINE_RE = re.compile(r"^(?P<index>\d{2})\. (?P<song>.+) - (?P<artist>.+)$")


def _load_reference(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8-sig")
    rows: list[dict[str, Any]] = []
    for match in VIDEO_SECTION_RE.finditer(text):
        block = MAIN_BLOCK_RE.search(match.group("body"))
        if block is None:
            raise ValueError(f"{path}: {match.group('video')} missing main block")
        for line in block.group(1).splitlines():
            parsed = MAIN_LINE_RE.fullmatch(line.strip())
            if parsed is None:
                raise ValueError(f"{path}: invalid main line: {line}")
            rows.append(
                {
                    "video_id": match.group("video"),
                    "index": int(parsed.group("index")),
                    "song": parsed.group("song"),
                    "artist": parsed.group("artist"),
                }
            )
    return rows


def _load_independent(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return [
        {
            "video_id": row["video_id"],
            "index": row["event_number"],
            "song": row["song"],
            "artist": row["artist"],
        }
        for row in payload["rows"]
    ]


def _key(row: dict[str, Any]) -> tuple[str, int]:
    return str(row["video_id"]), int(row["index"])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("reference_merged", type=Path)
    parser.add_argument("independent_decisions", type=Path)
    parser.add_argument("output_json", type=Path)
    parser.add_argument("output_md", type=Path)
    args = parser.parse_args()

    reference_rows = _load_reference(args.reference_merged)
    independent_rows = _load_independent(args.independent_decisions)
    reference = {_key(row): row for row in reference_rows}
    independent = {_key(row): row for row in independent_rows}
    if len(reference_rows) != 328 or len(reference) != 328:
        raise ValueError("reference must contain 328 unique composite keys")
    if len(independent_rows) != 328 or len(independent) != 328:
        raise ValueError("independent decisions must contain 328 unique composite keys")
    if set(reference) != set(independent):
        raise ValueError("reference and independent composite keys differ")

    differences: list[dict[str, Any]] = []
    per_video: dict[str, int] = {}
    for key, ref_row in reference.items():
        ind_row = independent[key]
        if (ref_row["song"], ref_row["artist"]) == (ind_row["song"], ind_row["artist"]):
            continue
        video_id, index = key
        differences.append(
            {
                "video_id": video_id,
                "index": index,
                "reference": {
                    "song": ref_row["song"],
                    "artist": ref_row["artist"],
                },
                "independent": {
                    "song": ind_row["song"],
                    "artist": ind_row["artist"],
                },
            }
        )
        per_video[video_id] = per_video.get(video_id, 0) + 1

    payload = {
        "schema": "independent-vs-reference-blind-comparison-v1",
        "reference": str(args.reference_merged.parent),
        "independent": str(args.independent_decisions.parent),
        "video_count": len({video for video, _ in independent}),
        "song_count": len(independent),
        "difference_count": len(differences),
        "per_video": dict(sorted(per_video.items())),
        "differences": differences,
    }
    args.output_json.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    lines = [
        "# 独立结果 vs 历史结果一次性盲对比",
        "",
        f"- 视频数：{payload['video_count']}",
        f"- 歌曲数：{payload['song_count']}",
        f"- 差异行数：{payload['difference_count']}",
        "",
    ]
    for video_id, count in payload["per_video"].items():
        lines.append(f"- `{video_id}`: {count}")
    lines.append("")
    for row in differences:
        lines.append(
            f"- `{row['video_id']}` #{row['index']:02d}: "
            f"reference `{row['reference']['song']} - {row['reference']['artist']}`; "
            f"independent `{row['independent']['song']} - {row['independent']['artist']}`"
        )
    lines.append("")
    args.output_md.write_text("\n".join(lines), encoding="utf-8")

    print(
        json.dumps(
            {
                "videos": payload["video_count"],
                "songs": payload["song_count"],
                "differences": payload["difference_count"],
                "output_json": str(args.output_json),
                "output_md": str(args.output_md),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
