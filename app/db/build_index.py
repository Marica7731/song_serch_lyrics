from __future__ import annotations

import json
import uuid
from pathlib import Path

from app.db.song_store import SongStore
from app.lyrics.ja_normalize import normalize_ja_lyrics
from app.utils.io import ensure_dir


def _load_song_file(path: Path) -> dict:
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        raw = path.read_text(encoding="utf-8")
        data = {"title": path.stem, "artist": "", "lyrics_raw": raw}
    norm = normalize_ja_lyrics(data.get("lyrics_raw", ""))
    return {
        "song_id": data.get("song_id") or str(uuid.uuid4()),
        "title": data.get("title", path.stem),
        "artist": data.get("artist", ""),
        "lyrics_raw": norm["raw"],
        "lyrics_kana": data.get("lyrics_kana") or norm["kana"],
        "lyrics_phoneme": data.get("lyrics_phoneme") or norm["phoneme"],
        "melody_ref": data.get("melody_ref", ""),
        "audio_ref": data.get("audio_ref", ""),
        "melody_vector": data.get("melody_vector", []),
    }


def build_song_db(songs_dir: str, out_dir: str) -> dict:
    root = Path(songs_dir)
    out_root = ensure_dir(out_dir)
    songs = []
    for path in sorted(root.glob("**/*")):
        if path.is_file() and path.suffix.lower() in {".json", ".txt"}:
            songs.append(_load_song_file(path))
    store = SongStore(out_root)
    store.save(songs)
    return {"count": len(songs), "db_path": str((out_root / 'songs.json').resolve())}
