from __future__ import annotations

from pathlib import Path


def scan_videos(root_dir: str, recursive: bool = True, exts: list[str] | None = None) -> list[str]:
    exts = [ext.lower() for ext in (exts or [".mp4", ".mkv", ".webm", ".flv", ".avi", ".mov"])]
    root = Path(root_dir)
    results = []
    if recursive:
        for path in root.rglob("*"):
            if any(part.startswith("_") for part in path.relative_to(root).parts[:-1]):
                continue
            if path.is_file() and path.suffix.lower() in exts:
                results.append(str(path.resolve()))
    else:
        for path in root.iterdir():
            if path.is_file() and path.suffix.lower() in exts:
                results.append(str(path.resolve()))
    return sorted(results)
