"""Validate final songlist Markdown files against same-root ALE/EDL timelines."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (  # noqa: E402
    _extract_video_id,
    _group_all_timeline_pairs,
    _load_comment_event_overrides,
    _load_ignored_edl_events,
    _resolve_timeline_pairs,
    final_song_identity_error,
)


TEXT_BLOCK_RE = re.compile(r"```text\s*\n(.*?)\n```", re.DOTALL)
MAIN_LINE_RE = re.compile(r"^(?P<index>\d{2})\. (?P<title>.+) - (?P<artist>.+)$")
START_LINE_RE = re.compile(
    r"^(?P<start>\d+:\d{2}:\d{2}) (?P<index>\d{2})\. (?P<title>.+) / (?P<artist>.+)$"
)
RANGE_LINE_RE = re.compile(
    r"^(?P<start>\d+:\d{2}:\d{2}) ~ (?P<end>\d+:\d{2}:\d{2}) "
    r"(?P<index>\d{2})\. (?P<title>.+) / (?P<artist>.+)$"
)
EVIDENCE_LINE_RE = re.compile(
    r"^- (?P<index>\d{2})\. (?P<title>.+) / (?P<artist>.+) "
    r"\| (?P<url>https?://\S+)$"
)
UNRESOLVED_MARKERS = ("未确定", "待核对", "未記載", "未确认")
PENDING_MARKERS = ("待核验", "待处理", "待搜索", "待回传")


def _parse_block(block: str, pattern: re.Pattern[str], path: Path, label: str) -> list[re.Match[str]]:
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    matches: list[re.Match[str]] = []
    for line_number, line in enumerate(lines, 1):
        match = pattern.fullmatch(line)
        if not match:
            raise ValueError(f"{path.name}: invalid {label} line {line_number}: {line}")
        matches.append(match)
    return matches


def validate_songlists_report(
    root: Path,
    *,
    allow_unconfirmed: bool = False,
    require_all_videos: bool = False,
    require_verified_evidence: bool = False,
    include_pending: bool = False,
) -> tuple[int, int, int] | tuple[int, int, int, int]:
    events_by_video = _group_all_timeline_pairs(
        _resolve_timeline_pairs(root, None, None),
        ignored_edl_events=_load_ignored_edl_events(root),
    )
    files = sorted(root.glob("歌单_*_VTuber.md"))
    if not files:
        raise ValueError(f"No final songlists found under {root}")
    verified_by_video = (
        _load_comment_event_overrides(root)
        if require_verified_evidence
        else {}
    )

    seen: set[str] = set()
    song_total = 0
    unconfirmed_total = 0
    pending_total = 0
    for path in files:
        video_id = _extract_video_id(path.name)
        if not video_id:
            raise ValueError(f"{path.name}: filename has no [VIDEO_ID]")
        if video_id in seen:
            raise ValueError(f"{video_id}: more than one final songlist")
        seen.add(video_id)

        events = events_by_video.get(video_id)
        if not events:
            raise ValueError(f"{path.name}: no matching ALE/EDL events")
        text = path.read_text(encoding="utf-8-sig")
        blocks = TEXT_BLOCK_RE.findall(text)
        if len(blocks) != 3:
            raise ValueError(f"{path.name}: expected 3 text blocks, got {len(blocks)}")

        main = _parse_block(blocks[0], MAIN_LINE_RE, path, "main")
        starts = _parse_block(blocks[1], START_LINE_RE, path, "start-index")
        ranges = _parse_block(blocks[2], RANGE_LINE_RE, path, "range-index")
        inline_matches = [
            match
            for line in text.splitlines()
            if (match := EVIDENCE_LINE_RE.fullmatch(line.strip()))
        ]
        inline_evidence = {match.group("index"): match for match in inline_matches}
        if len(inline_matches) != len(inline_evidence):
            raise ValueError(f"{path.name}: duplicate independent evidence index")
        expected_count = len(events)
        if not (len(main) == len(starts) == len(ranges) == expected_count):
            raise ValueError(
                f"{path.name}: main/start/range/EDL counts "
                f"{len(main)}/{len(starts)}/{len(ranges)}/{expected_count}"
            )

        for position, (main_line, start_line, range_line, event) in enumerate(
            zip(main, starts, ranges, events, strict=True),
            1,
        ):
            expected_index = f"{position:02d}"
            indexes = {
                main_line.group("index"),
                start_line.group("index"),
                range_line.group("index"),
            }
            if indexes != {expected_index}:
                raise ValueError(f"{path.name}: inconsistent index at row {position}: {sorted(indexes)}")
            identities = {
                (main_line.group("title"), main_line.group("artist")),
                (start_line.group("title"), start_line.group("artist")),
                (range_line.group("title"), range_line.group("artist")),
            }
            if len(identities) != 1:
                raise ValueError(f"{path.name}: song/artist differs across blocks at row {position}")
            title, artist = next(iter(identities))
            if start_line.group("start") != event.src_in:
                raise ValueError(
                    f"{path.name}: row {position} start {start_line.group('start')} != EDL {event.src_in}"
                )
            if (range_line.group("start"), range_line.group("end")) != (event.src_in, event.src_out):
                raise ValueError(
                    f"{path.name}: row {position} range "
                    f"{range_line.group('start')}~{range_line.group('end')} != "
                    f"EDL {event.src_in}~{event.src_out}"
                )
            is_unconfirmed = any(
                marker in value
                for marker in UNRESOLVED_MARKERS
                for value in (title, artist)
            )
            is_pending = any(
                marker in value
                for marker in PENDING_MARKERS
                for value in (title, artist)
            )
            naming_error = (
                ""
                if is_unconfirmed or is_pending
                else final_song_identity_error(title, artist)
            )
            if naming_error:
                raise ValueError(
                    f"{path.name}: invalid song identity at row {position}: "
                    f"{title} / {artist}: {naming_error}"
                )
            if require_verified_evidence and not is_unconfirmed and not is_pending:
                inline = inline_evidence.get(expected_index)
                verified = verified_by_video.get(video_id, {}).get(event.index)
                if inline is not None:
                    if (
                        inline.group("title"),
                        inline.group("artist"),
                    ) != (title, artist):
                        raise ValueError(
                            f"{path.name}: row {position} differs from inline evidence"
                        )
                elif verified is None:
                    raise ValueError(
                        f"{path.name}: row {position} EDL event #{event.index} "
                        "has no independent verification entry"
                    )
                elif (title, artist) != (verified.title, verified.artist):
                    raise ValueError(
                        f"{path.name}: row {position} differs from verified evidence: "
                        f"{title} / {artist} != {verified.title} / {verified.artist}"
                    )
            if is_unconfirmed and not allow_unconfirmed:
                raise ValueError(f"{path.name}: unresolved song at row {position}")
            if is_pending and not allow_unconfirmed:
                raise ValueError(f"{path.name}: pending song at row {position}")
            unconfirmed_total += int(is_unconfirmed)
            pending_total += int(is_pending)
        song_total += expected_count

    if require_all_videos:
        missing = sorted(set(events_by_video) - seen)
        extra = sorted(seen - set(events_by_video))
        if missing or extra:
            raise ValueError(
                f"songlist coverage differs from ALE/EDL videos: missing={missing} extra={extra}"
            )

    if include_pending:
        return len(files), song_total, unconfirmed_total, pending_total
    return len(files), song_total, unconfirmed_total


def validate_songlists(root: Path) -> tuple[int, int]:
    file_count, song_total, _ = validate_songlists_report(root)
    return file_count, song_total


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root_dir", type=Path)
    parser.add_argument("--allow-unconfirmed", action="store_true")
    parser.add_argument("--require-all-videos", action="store_true")
    parser.add_argument(
        "--require-verified-evidence",
        action="store_true",
        help="legacy strict mode: require a matching local verification entry for each song",
    )
    args = parser.parse_args()
    root = args.root_dir.resolve()
    file_count, song_total, unconfirmed_total, pending_total = validate_songlists_report(
        root,
        allow_unconfirmed=args.allow_unconfirmed,
        require_all_videos=args.require_all_videos,
        require_verified_evidence=args.require_verified_evidence,
        include_pending=True,
    )
    print(
        f"VALIDATION_OK files={file_count} songs={song_total} "
        f"unconfirmed={unconfirmed_total} "
        f"pending={pending_total} "
        f"ignored_edl_events={len(_load_ignored_edl_events(root))} root={root}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
