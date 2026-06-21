from __future__ import annotations

from app.pipeline import identify_video


def process_video(file_path: str, config: dict) -> dict:
    return identify_video(file_path=file_path, config=config)
