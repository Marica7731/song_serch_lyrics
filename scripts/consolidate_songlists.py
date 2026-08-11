"""Combine final songlists using the established GPT merged-file format."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import final_song_identity_error  # noqa: E402


FILE_RE = re.compile(r"^歌单_\[(?P<date>[^]]+)\]\[(?P<video_id>[^]]+)\]_VTuber\.md$")
SONG_LINE_RE = re.compile(
    r"^(?:(?:\d+:\d{2}:\d{2})(?: ~ \d+:\d{2}:\d{2})? )?"
    r"\d{2}\. (?P<title>.+) (?:-|/) (?P<artist>.+)$"
)
UNCONFIRMED_MARKER = "未确认"
BLOCK_RE = re.compile(
    r"^## (?P<heading>主歌单|开始时间版索引|起止时间版索引)\s*\n\s*"
    r"```text\s*\n(?P<body>.*?)\n```",
    re.MULTILINE | re.DOTALL,
)


def _canonical_document(path: Path, date: str, video_id: str) -> tuple[str, int, int]:
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text.startswith(f"文件名：{path.name}"):
        raise ValueError(f"{path}: missing exact 文件名 line")
    blocks = {match.group("heading"): match.group("body").strip() for match in BLOCK_RE.finditer(text)}
    expected_headings = ("主歌单", "开始时间版索引", "起止时间版索引")
    missing = [heading for heading in expected_headings if heading not in blocks]
    if missing:
        raise ValueError(f"{path}: missing canonical blocks: {', '.join(missing)}")

    counts: list[int] = []
    unresolved = 0
    for heading in expected_headings:
        rows = [line.strip() for line in blocks[heading].splitlines() if line.strip()]
        counts.append(len(rows))
        for line_number, line in enumerate(rows, 1):
            match_line = SONG_LINE_RE.fullmatch(line)
            if not match_line:
                raise ValueError(f"{path.name}: invalid {heading} row {line_number}: {line}")
            title = match_line.group("title")
            artist = match_line.group("artist")
            if title == UNCONFIRMED_MARKER or artist == UNCONFIRMED_MARKER:
                if title != artist:
                    raise ValueError(
                        f"{path.name}: invalid partial unconfirmed identity at {heading} row {line_number}"
                    )
                if heading == "主歌单":
                    unresolved += 1
                continue
            naming_error = final_song_identity_error(title, artist)
            if naming_error:
                raise ValueError(
                    f"{path.name}: invalid song identity at {heading} row {line_number}: "
                    f"{naming_error}"
                )
    if len(set(counts)) != 1:
        raise ValueError(f"{path.name}: canonical block counts differ: {counts}")

    document = "\n".join(
        [
            f"文件名：{path.name}",
            "",
            f"# [{date}][{video_id}] VTuber",
            "",
            "## 主歌单",
            "",
            "```text",
            blocks["主歌单"],
            "```",
            "",
            "## 开始时间版索引",
            "",
            "```text",
            blocks["开始时间版索引"],
            "```",
            "",
            "## 起止时间版索引",
            "",
            "```text",
            blocks["起止时间版索引"],
            "```",
        ]
    )
    return document, counts[0], unresolved


def consolidate(root: Path, output: Path, date: str, group: str = "01") -> tuple[int, int, int]:
    files = sorted(path for path in root.glob("歌单_*_VTuber.md") if FILE_RE.match(path.name))
    if not files:
        raise ValueError(f"no per-video songlists under {root}")

    documents: list[str] = []
    unresolved: list[str] = []
    songs = 0
    for path in files:
        match = FILE_RE.match(path.name)
        assert match
        video_id = match.group("video_id")
        document, document_songs, document_unresolved = _canonical_document(
            path,
            match.group("date"),
            video_id,
        )
        songs += document_songs
        unresolved.extend([video_id] * document_unresolved)
        documents.append(document)

    header = "\n".join(
        [
            f"文件名：{output.name}",
            "",
            "# 完整汇总歌单",
        ]
    )
    output.write_text(header + "\n" + "\n\n---\n\n".join(documents) + "\n", encoding="utf-8")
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
