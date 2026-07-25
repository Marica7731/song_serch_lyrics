"""Inspect every parsed timestamp-song source in a cached YouTube info JSON."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (  # noqa: E402
    _extract_info_json_comment_texts,
    _load_info_json_timestamp_song_sources,
    _parse_timestamp_songs,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("info_json", type=Path)
    parser.add_argument("--ascii", action="store_true")
    args = parser.parse_args()

    path = args.info_json.resolve()
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    raw_texts = _extract_info_json_comment_texts(data)
    sources = _load_info_json_timestamp_song_sources(path)
    payload = {
        "raw_text_count": len(raw_texts),
        "raw_texts": [
            {
                "text_index": index,
                "parsed_song_count": len(_parse_timestamp_songs([text])),
                "text": text,
            }
            for index, text in enumerate(raw_texts, 1)
        ],
        "source_count": len(sources),
        "sources": [
            {
                "source_index": index,
                "song_count": len(source),
                "songs": [
                    {
                        "time": song.time,
                        "title": song.title,
                        "artist": song.artist,
                        "raw": song.raw,
                    }
                    for song in source
                ],
            }
            for index, source in enumerate(sources, 1)
        ],
    }
    print(json.dumps(payload, ensure_ascii=args.ascii, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
