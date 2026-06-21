from __future__ import annotations

from pathlib import Path
from typing import Iterator

from app.utils.io import read_json, write_json


class SongStore:
    def __init__(self, index_dir: str | Path):
        self.index_dir = Path(index_dir)
        self.db_path = self.index_dir / "songs.json"
        self._songs = read_json(self.db_path, default=[])

    def iter_songs(self) -> Iterator[dict]:
        yield from self._songs

    def save(self, songs: list[dict]) -> Path:
        self._songs = songs
        return write_json(self.db_path, songs)

    def is_ready(self) -> bool:
        return self.db_path.exists()
