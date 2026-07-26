"""Combine per-video final songlists into one auditable Markdown file."""

from __future__ import annotations

import argparse
import re
from pathlib import Path


FILE_RE = re.compile(r"^歌单_\[(?P<date>[^]]+)\]\[(?P<video_id>[^]]+)\]_VTuber\.md$")


def consolidate(root: Path, output: Path, date: str) -> tuple[int, int, int]:
    files = sorted(p for p in root.glob("歌单_*_VTuber.md") if FILE_RE.match(p.name))
    if not files:
        raise ValueError(f"no per-video songlists under {root}")
    sections: list[str] = []
    unresolved: list[str] = []
    songs = 0
    for path in files:
        match = FILE_RE.match(path.name)
        assert match
        video_id = match.group("video_id")
        text = path.read_text(encoding="utf-8-sig")
        lines = text.splitlines()
        try:
            start = lines.index("## 主结果")
            end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("### "))
        except (ValueError, StopIteration) as exc:
            raise ValueError(f"{path}: missing 主结果 section") from exc
        main = lines[start:end]
        songs += sum(1 for line in main if re.match(r"^\d{2}\. ", line))
        rest = lines[end:]
        manual_at = next((i for i, line in enumerate(rest) if line.startswith("### 需人工")), len(rest))
        body = main + rest[:manual_at]
        for line in rest[manual_at + 1 :]:
            if line.startswith("- ") and ("未确认" in line or "未确定" in line):
                unresolved.append(f"- {video_id}：{line[2:]}")
        metadata = [line for line in lines if line.startswith("- 来源核对：") or line.startswith("- 对齐：")]
        sections.append(
            "\n".join(
                [
                    f"## [{match.group('date')}][{video_id}] VTuber",
                    f"\n> 来源文件：`{path.name}`",
                    *metadata,
                    *body,
                ]
            ).rstrip()
        )
    header = [
        f"文件名：歌单_[{date}]_VTuber_完整汇总.md",
        "",
        f"# VTuber 歌单完整汇总（{len(files)} 个视频，{songs} 段）",
        "",
        "本文件由逐视频正式歌单合并生成；时间戳保持各视频 EDL 的 `src_in/src_out`，未确认项不作猜测性定稿。",
        "",
    ]
    footer = ["# 本组未确定歌曲汇总", ""]
    footer.extend(unresolved or ["无"])
    output.write_text("\n\n".join(["\n".join(header), *sections, "\n".join(footer)]) + "\n", encoding="utf-8")
    return len(files), songs, len(unresolved)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--date", default="2026-07-27")
    args = parser.parse_args()
    report = consolidate(args.root, args.output, args.date)
    print(f"CONSOLIDATE_OK files={report[0]} songs={report[1]} unresolved={report[2]} output={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
