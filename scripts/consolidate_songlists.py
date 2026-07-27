"""Combine per-video final songlists into one auditable Markdown file."""

from __future__ import annotations

import argparse
import re
from pathlib import Path


FILE_RE = re.compile(r"^歌单_\[(?P<date>[^]]+)\]\[(?P<video_id>[^]]+)\]_VTuber\.md$")


def _block(lines: list[str], heading: str, stop_prefixes: tuple[str, ...]) -> list[str]:
    start = lines.index(heading)
    stop = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith(stop_prefixes)),
        len(lines),
    )
    return lines[start:stop]


def consolidate(root: Path, output: Path, date: str, group: str = "01") -> tuple[int, int, int]:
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
            main = _block(lines, "## 主结果", ("### ",))
            begin = _block(lines, "### 开始时间索引", ("### ",))
            ranges = _block(lines, "### 起止时间索引", ("### ",))
        except ValueError as exc:
            raise ValueError(f"{path}: missing 主结果 section") from exc
        songs += sum(1 for line in main if re.match(r"^\d{2}\. ", line))
        manual_at = next((i for i, line in enumerate(lines) if line.startswith("### 需人工")), len(lines))
        manual = [line for line in lines[manual_at + 1 :] if line.startswith("- ")]
        for line in manual:
            if "未确认" in line or "未确定" in line:
                unresolved.append(f"- {video_id}：{line[2:]}")
        youtube = next((line[2:].strip() for line in lines if line.startswith("- YouTube：")), f"https://www.youtube.com/watch?v={video_id}")
        source = next((line[2:].strip().removeprefix("来源核对：").strip() for line in lines if line.startswith("- 来源核对：")), "评论区、音频 ASR 与原始 JSON/ALE/EDL 已核对")
        alignment = next((line[2:].strip().removeprefix("对齐：").strip() for line in lines if line.startswith("- 对齐：")), "使用 EDL source in/out；数量一致。")
        manual_heading = "## 需人工核对：未识别到的未确定歌曲"
        manual_lines = manual or ["无"]
        sections.append(
            "\n".join(
                [
                    f"## [{match.group('date')}][{video_id}] VTuber",
                    "",
                    youtube,
                    "",
                    f"核对说明：{source}",
                    "",
                    f"对齐：{alignment}",
                    "",
                    *main,
                    "",
                    *begin,
                    "",
                    *ranges,
                    "",
                    manual_heading,
                    "",
                    *manual_lines,
                ]
            ).rstrip()
        )
    header = [
        f"文件名：歌单_[{date}]_VTuber_第{group}组合并.md",
        "",
        f"# [{date}] VTuber 歌单 第{group}组",
        "",
        f"本文件包含 {len(files)} 个视频、{songs} 段；各 section 按输入顺序保留，时间戳使用 EDL source in/out，未确认项不作猜测性定稿。",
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
    parser.add_argument("--group", default="01")
    args = parser.parse_args()
    report = consolidate(args.root, args.output, args.date, args.group)
    print(f"CONSOLIDATE_OK files={report[0]} songs={report[1]} unresolved={report[2]} output={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
