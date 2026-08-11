"""Normalize GPT merged songlist outputs against same-root ALE/EDL events.

The web model is allowed to vary headings and explanatory prose.  This importer
keeps only the first main-songlist text block for each ``[date][video]``
section, then regenerates both timestamp blocks from ALE/EDL source timecodes.
It never searches the web and never changes a supplied song identity.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (  # noqa: E402
    _group_all_timeline_pairs,
    _load_ignored_edl_events,
    _resolve_timeline_pairs,
    final_song_identity_error,
)


SECTION_RE = re.compile(
    r"^#\s+\[(?P<date>\d{4}-\d{2}-\d{2})\]"
    r"\[(?P<video_id>[A-Za-z0-9_-]{11})\].*$",
    re.MULTILINE,
)
TEXT_BLOCK_RE = re.compile(r"```text\s*\n(?P<body>.*?)\n```", re.DOTALL)
MAIN_LINE_RE = re.compile(
    r"^(?P<index>\d{2})\. (?P<title>.+) - (?P<artist>.+)$"
)


@dataclass(frozen=True)
class SongIdentity:
    title: str
    artist: str


@dataclass(frozen=True)
class ImportedSection:
    date: str
    video_id: str
    songs: tuple[SongIdentity, ...]
    source_path: Path


def _main_block(section_text: str, source_path: Path, video_id: str) -> str:
    main_heading = re.search(r"^##\s+主歌单\s*$", section_text, re.MULTILINE)
    if main_heading is None:
        raise ValueError(f"{source_path.name}: {video_id}: missing ## 主歌单")
    match = TEXT_BLOCK_RE.search(section_text, main_heading.end())
    if match is None:
        raise ValueError(f"{source_path.name}: {video_id}: missing main text block")
    return match.group("body")


def _parse_songs(block: str, source_path: Path, video_id: str) -> tuple[SongIdentity, ...]:
    songs: list[SongIdentity] = []
    for line_number, raw_line in enumerate(block.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        match = MAIN_LINE_RE.fullmatch(line)
        if match is None:
            raise ValueError(
                f"{source_path.name}: {video_id}: invalid main line {line_number}: {line}"
            )
        expected_index = f"{len(songs) + 1:02d}"
        if match.group("index") != expected_index:
            raise ValueError(
                f"{source_path.name}: {video_id}: index {match.group('index')} "
                f"!= {expected_index}"
            )
        title = match.group("title").strip()
        artist = match.group("artist").strip()
        naming_error = final_song_identity_error(title, artist)
        if naming_error:
            raise ValueError(
                f"{source_path.name}: {video_id}: row {expected_index}: {naming_error}"
            )
        songs.append(SongIdentity(title=title, artist=artist))
    if not songs:
        raise ValueError(f"{source_path.name}: {video_id}: empty main songlist")
    return tuple(songs)


def parse_merged_output(path: Path) -> list[ImportedSection]:
    text = path.read_text(encoding="utf-8-sig")
    matches = list(SECTION_RE.finditer(text))
    if not matches:
        raise ValueError(f"{path}: no [date][video] sections")
    sections: list[ImportedSection] = []
    for index, match in enumerate(matches):
        section_end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        section_text = text[match.start() : section_end]
        video_id = match.group("video_id")
        sections.append(
            ImportedSection(
                date=match.group("date"),
                video_id=video_id,
                songs=_parse_songs(_main_block(section_text, path, video_id), path, video_id),
                source_path=path,
            )
        )
    return sections


def load_sections(paths: list[Path]) -> dict[str, ImportedSection]:
    sections: dict[str, ImportedSection] = {}
    for path in paths:
        for section in parse_merged_output(path.resolve()):
            previous = sections.get(section.video_id)
            if previous is not None:
                raise ValueError(
                    f"duplicate video {section.video_id}: "
                    f"{previous.source_path.name} and {section.source_path.name}"
                )
            sections[section.video_id] = section
    return sections


def render_section(section: ImportedSection, events: list[object]) -> tuple[str, str]:
    if len(section.songs) != len(events):
        raise ValueError(
            f"{section.video_id}: GPT songs {len(section.songs)} != EDL events {len(events)}"
        )
    filename = f"歌单_[{section.date}][{section.video_id}]_VTuber.md"
    main_lines: list[str] = []
    start_lines: list[str] = []
    range_lines: list[str] = []
    for index, (song, event) in enumerate(zip(section.songs, events, strict=True), 1):
        row = f"{index:02d}. {song.title} - {song.artist}"
        identity = f"{index:02d}. {song.title} / {song.artist}"
        main_lines.append(row)
        start_lines.append(f"{event.src_in} {identity}")
        range_lines.append(f"{event.src_in} ~ {event.src_out} {identity}")
    document = "\n".join(
        [
            f"文件名：{filename}",
            "",
            f"# [{section.date}][{section.video_id}] VTuber",
            "",
            "## 主歌单",
            "",
            "```text",
            *main_lines,
            "```",
            "",
            "## 开始时间版索引",
            "",
            "```text",
            *start_lines,
            "```",
            "",
            "## 起止时间版索引",
            "",
            "```text",
            *range_lines,
            "```",
            "",
        ]
    )
    return filename, document


def _date_label(sections: list[ImportedSection]) -> str:
    dates = sorted({section.date for section in sections})
    if len(dates) == 1:
        return dates[0]
    return f"{dates[0]}至{dates[-1]}"


def _write_new_or_identical(path: Path, text: str) -> None:
    payload = text.rstrip() + "\n"
    if path.exists():
        existing = path.read_text(encoding="utf-8-sig")
        if existing == payload:
            return
        raise FileExistsError(f"refusing to overwrite non-identical file: {path}")
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(payload, encoding="utf-8")
    temporary.replace(path)


def import_outputs(root: Path, input_paths: list[Path]) -> tuple[list[Path], Path, int]:
    root = root.resolve()
    sections_by_video = load_sections(input_paths)
    events_by_video = _group_all_timeline_pairs(
        _resolve_timeline_pairs(root, None, None),
        ignored_edl_events=_load_ignored_edl_events(root),
    )
    expected = set(events_by_video)
    supplied = set(sections_by_video)
    if expected != supplied:
        raise ValueError(
            "GPT/ALE-EDL video coverage differs: "
            f"missing={sorted(expected - supplied)} extra={sorted(supplied - expected)}"
        )

    ordered_sections = [sections_by_video[video_id] for video_id in events_by_video]
    rendered: list[tuple[Path, str]] = []
    song_total = 0
    for section in ordered_sections:
        filename, document = render_section(section, events_by_video[section.video_id])
        rendered.append((root / filename, document))
        song_total += len(section.songs)

    date_label = _date_label(ordered_sections)
    merged_path = root / f"歌单_[{date_label}]_VTuber_完整汇总.md"
    merged_text = "\n\n---\n\n".join(document.rstrip() for _, document in rendered)
    merged_text = "\n".join(
        [
            f"文件名：{merged_path.name}",
            "",
            "# 完整汇总歌单",
            "",
            merged_text,
            "",
        ]
    )

    root.mkdir(parents=True, exist_ok=True)
    for path, document in rendered:
        _write_new_or_identical(path, document)
    _write_new_or_identical(merged_path, merged_text)
    return [path for path, _ in rendered], merged_path, song_total


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root_dir", type=Path)
    parser.add_argument("inputs", nargs="+", type=Path)
    args = parser.parse_args()
    files, merged, songs = import_outputs(args.root_dir, args.inputs)
    print(
        f"GPT_SONGLIST_IMPORT_OK files={len(files)} songs={songs} "
        f"merged={merged}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
