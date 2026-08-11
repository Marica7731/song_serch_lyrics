"""Fail closed on final/merged songlist naming and optional legacy evidence."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import final_song_identity_error  # noqa: E402


VIDEO_HEADING_RE = re.compile(
    r"^##\s+.*\[(?P<video_id>[A-Za-z0-9_-]{11})\].*$",
    re.MULTILINE,
)
VIDEO_FILENAME_RE = re.compile(
    r"^文件名：歌单_\[[^\]]+\]\[(?P<video_id>[A-Za-z0-9_-]{11})\]_VTuber\.md\s*$",
    re.MULTILINE,
)
TEXT_BLOCK_RE = re.compile(r"```text\s*\n(.*?)\n```", re.DOTALL)
MAIN_LINE_RE = re.compile(r"^(?P<index>\d{2})\. (?P<title>.+) - (?P<artist>.+)$")
EVIDENCE_LINE_RE = re.compile(
    r"^- (?P<index>\d{2})\. (?P<title>.+) / (?P<artist>.+) "
    r"\| (?P<url>https?://\S+)$"
)
UNCONFIRMED_MARKER = "未确认"


def _video_sections(text: str) -> list[tuple[str, str]]:
    # Historical merged files delimit videos with repeated `文件名：...` lines,
    # while newer files use a video-bearing H2. Prefer the filename delimiter so
    # nested `## 主结果` headings can never be mistaken for section boundaries.
    delimiters = list(VIDEO_FILENAME_RE.finditer(text))
    if not delimiters:
        delimiters = list(VIDEO_HEADING_RE.finditer(text))
    if not delimiters:
        return [("single", text)]
    return [
        (
            match.group("video_id"),
            text[
                match.end() :
                delimiters[index + 1].start()
                if index + 1 < len(delimiters)
                else len(text)
            ],
        )
        for index, match in enumerate(delimiters)
    ]


def validate_markdown(
    path: Path,
    *,
    allow_unconfirmed: bool = False,
    require_evidence: bool = False,
) -> tuple[int, int]:
    text = path.read_text(encoding="utf-8-sig")
    sections = _video_sections(text)
    song_total = 0
    for section_id, section in sections:
        blocks = TEXT_BLOCK_RE.findall(section)
        if not blocks:
            raise ValueError(f"{path.name}: {section_id}: missing main text block")
        main_rows = []
        for line_number, line in enumerate(blocks[0].splitlines(), 1):
            value = line.strip()
            if not value:
                continue
            match = MAIN_LINE_RE.fullmatch(value)
            if match is None:
                raise ValueError(
                    f"{path.name}: {section_id}: invalid main line "
                    f"{line_number}: {value}"
                )
            main_rows.append(match)
        if not main_rows:
            raise ValueError(f"{path.name}: {section_id}: main text block has no songs")
        evidence_rows = [
            match
            for line in section.splitlines()
            if (match := EVIDENCE_LINE_RE.fullmatch(line.strip()))
        ]
        evidence = {match.group("index"): match for match in evidence_rows}
        if len(evidence_rows) != len(evidence):
            raise ValueError(f"{path.name}: {section_id}: duplicate evidence index")
        unconfirmed_count = 0
        for row in main_rows:
            index = row.group("index")
            title = row.group("title")
            artist = row.group("artist")
            if title == UNCONFIRMED_MARKER or artist == UNCONFIRMED_MARKER:
                if title != artist:
                    raise ValueError(
                        f"{path.name}: {section_id} row {index}: "
                        "partial unconfirmed identity is forbidden"
                    )
                if not allow_unconfirmed:
                    raise ValueError(
                        f"{path.name}: {section_id} row {index}: "
                        "unconfirmed identity requires --allow-unconfirmed"
                    )
                unconfirmed_count += 1
                continue
            naming_error = final_song_identity_error(title, artist)
            if naming_error:
                raise ValueError(
                    f"{path.name}: {section_id} row {index}: {naming_error}"
                )
            if require_evidence:
                proof = evidence.get(index)
                if proof is None:
                    raise ValueError(
                        f"{path.name}: {section_id} row {index}: missing independent evidence URL"
                    )
                if (proof.group("title"), proof.group("artist")) != (title, artist):
                    raise ValueError(
                        f"{path.name}: {section_id} row {index}: evidence identity differs"
                    )
        if require_evidence:
            expected_evidence = len(main_rows) - unconfirmed_count
            if len(evidence) != expected_evidence:
                raise ValueError(
                    f"{path.name}: {section_id}: evidence/song counts "
                    f"{len(evidence)}/{expected_evidence}"
                )
        song_total += len(main_rows)
    return len(sections), song_total


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("songlist", type=Path)
    parser.add_argument("--allow-unconfirmed", action="store_true")
    parser.add_argument("--require-evidence", action="store_true")
    args = parser.parse_args()
    sections, songs = validate_markdown(
        args.songlist.resolve(),
        allow_unconfirmed=args.allow_unconfirmed,
        require_evidence=args.require_evidence,
    )
    print(
        f"NAMING_VALIDATION_OK sections={sections} songs={songs} "
        f"file={args.songlist.resolve()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
