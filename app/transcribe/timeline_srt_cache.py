"""Local timestamp evidence shared by numbered timeline runs only."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path

from app.transcribe.multi_model import _is_srt_evidence_available


class TimelineSrtCache:
    def __init__(self, root: Path, decoder: str, model: str):
        self.root = root
        self.profile = (decoder, model)
        self.entries: dict[str, Path] = {}
        self.stats = {"restored": 0, "stored": 0, "errors": 0}

    def _entry(self, task: dict) -> Path:
        key = task["task_id"]
        if key not in self.entries:
            with Path(task["file_path"]).open("rb") as audio:
                digest = hashlib.file_digest(audio, "sha256").hexdigest()
            identity = json.dumps([*self.profile, task["video_id"], digest]).encode()
            name = hashlib.sha256(identity).hexdigest()
            self.entries[key] = self.root / name[:2] / (name + ".json")
        return self.entries[key]

    def _error(self, task: dict, exc: Exception) -> None:
        self.stats["errors"] += 1
        logging.getLogger(__name__).warning("Timeline SRT cache %s: %s", task["task_id"], type(exc).__name__)

    def restore(self, tasks: list[dict]) -> None:
        for task in tasks:
            target = Path(task["srt_path"])
            try:
                if target.exists():
                    continue
                entry = self._entry(task)
                if not entry.is_file():
                    continue
                record = json.loads(entry.read_bytes())
                body = record["srt"].encode("utf-8")
                if record["key"] != entry.stem or hashlib.sha256(body).hexdigest() != record["sha256"]:
                    raise ValueError("cache checksum mismatch")
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                    temp = Path(stream.name)
                    stream.write(body)
                try:
                    if not _is_srt_evidence_available(temp):
                        raise ValueError("missing timestamp evidence")
                    os.link(temp, target)  # never replace a current run's own SRT
                    self.stats["restored"] += 1
                finally:
                    temp.unlink(missing_ok=True)
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                self._error(task, exc)

    def store(self, tasks: list[dict]) -> None:
        for task in tasks:
            source = Path(task["srt_path"])
            try:
                if not _is_srt_evidence_available(source):
                    continue
                entry = self._entry(task)
                body = source.read_bytes()
                record = {"key": entry.stem, "sha256": hashlib.sha256(body).hexdigest(),
                          "srt": body.decode("utf-8")}
                entry.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=entry.parent, delete=False) as stream:
                    temp = Path(stream.name)
                    stream.write(json.dumps(record, ensure_ascii=False).encode("utf-8"))
                try:
                    temp.replace(entry)
                    self.stats["stored"] += 1
                finally:
                    temp.unlink(missing_ok=True)
            except (OSError, ValueError) as exc:
                self._error(task, exc)
