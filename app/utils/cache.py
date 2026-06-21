from __future__ import annotations

import hashlib
from pathlib import Path

from app.utils.io import ensure_dir, read_json, write_json


def fingerprint_file(path: str | Path) -> str:
    target = Path(path)
    stat = target.stat()
    raw = f"{target.resolve()}::{stat.st_size}::{int(stat.st_mtime)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class CacheStore:
    def __init__(self, root_dir: str | Path):
        self.root_dir = ensure_dir(root_dir)

    def path_for(self, key: str) -> Path:
        return self.root_dir / f"{key}.json"

    def load(self, key: str) -> dict | None:
        return read_json(self.path_for(key))

    def save(self, key: str, data: dict) -> Path:
        return write_json(self.path_for(key), data)
