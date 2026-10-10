from __future__ import annotations

import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Iterable

import cv2
import numpy as np

from app.utils.io import ensure_dir


def _media_duration(media_path: str) -> float:
    try:
        output = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                media_path,
            ],
            text=True,
            encoding="utf-8",
            errors="ignore",
        ).strip()
        return max(0.0, float(output))
    except Exception:
        return 0.0


def _sample_points(duration: float, interval_sec: int, max_samples: int) -> list[float]:
    if duration <= 0:
        return [0.0]
    points = sorted({point for point in (0.0, 2.0, 5.0, 10.0, 20.0, 30.0) if point < duration})
    points = points[:max_samples]
    tail = max(0.0, duration - 2.0)
    include_tail = duration > 5 and len(points) < max_samples and all(
        abs(point - tail) > 3.0 for point in points
    )
    regular_limit = max_samples - (1 if include_tail else 0)
    current = float(interval_sec)
    while current < duration and len(points) < regular_limit:
        point = round(current, 2)
        if point not in points:
            points.append(point)
        current += interval_sec
    if include_tail and len(points) < max_samples:
        points.append(round(tail, 2))
    return sorted(set(points))[:max_samples]


def _extract_frame(video_path: str, out_path: Path, timestamp: float) -> Path | None:
    ensure_dir(out_path.parent)
    if out_path.exists():
        return out_path
    command = [
        "ffmpeg",
        "-y",
        "-ss",
        str(timestamp),
        "-i",
        video_path,
        "-frames:v",
        "1",
        str(out_path),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True)
    except Exception:
        return None
    return out_path if out_path.exists() else None


def _clean_ocr_text(text: str) -> str:
    clean = re.sub(r"\s+", " ", text or "").strip()
    clean = re.sub(r"(♪|★|☆|◆|◇|■|□|※)+", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def _load_image_unicode_safe(image_path: str | Path):
    data = np.fromfile(str(image_path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def _is_ocr_candidate(text: str) -> bool:
    stripped = text.replace(" ", "")
    if len(stripped) < 4:
        return False
    if re.fullmatch(r"\d{1,2}:\d{2}", stripped):
        return False
    if re.fullmatch(r"\d{1,2}/\d{1,2}", stripped):
        return False
    if re.fullmatch(r"[\W_]+", stripped):
        return False
    jp_chars = len(re.findall(r"[ぁ-んァ-ン一-龯ー]", stripped))
    latin_chars = len(re.findall(r"[A-Za-z0-9]", stripped))
    return jp_chars >= 2 or latin_chars >= 4


def _dedupe_texts(items: list[str], max_texts: int) -> list[str]:
    kept: list[str] = []
    fingerprints: set[str] = set()
    for text in items:
        clean = _clean_ocr_text(text)
        if not _is_ocr_candidate(clean):
            continue
        fp = re.sub(r"\s+", "", clean).lower()
        if fp in fingerprints:
            continue
        fingerprints.add(fp)
        kept.append(clean[:120])
        if len(kept) >= max_texts:
            break
    return kept


@lru_cache(maxsize=2)
def _get_reader(model_root: str | None, gpu: bool):
    try:
        import easyocr
    except ImportError as exc:
        raise RuntimeError("easyocr is not installed") from exc
    if model_root:
        easyocr_root = Path(model_root) / "easyocr"
        ensure_dir(easyocr_root)
        os.environ.setdefault("EASYOCR_MODULE_PATH", str(easyocr_root))
    return easyocr.Reader(["ja", "en"], gpu=gpu, verbose=False)


def extract_image_ocr_texts(
    image_paths: Iterable[str | Path],
    model_root: str | None = None,
    max_texts: int = 16,
    gpu: bool = False,
    errors: list[str] | None = None,
) -> list[str]:
    paths = [Path(path) for path in image_paths]
    if not paths:
        return []
    reader = _get_reader(model_root, gpu)
    collected: list[str] = []
    for image_path in paths:
        try:
            image = _load_image_unicode_safe(image_path)
            if image is None:
                if errors is not None:
                    errors.append(f"{image_path.name}: image_decode_failed")
                continue
            for _, text, confidence in reader.readtext(image, detail=1, paragraph=False):
                if float(confidence) >= 0.25:
                    collected.append(text)
        except Exception as exc:
            if errors is not None:
                errors.append(f"{image_path.name}: {type(exc).__name__}: {exc}")
            continue
    return _dedupe_texts(collected, max_texts=max_texts)


def extract_video_ocr_texts(
    video_path: str,
    cache_dir: str | Path,
    model_root: str | None = None,
    interval_sec: int = 40,
    max_samples: int = 8,
    max_texts: int = 8,
    gpu: bool = False,
) -> list[str]:
    cache_root = ensure_dir(cache_dir)
    duration = _media_duration(video_path)
    points = _sample_points(duration, interval_sec=interval_sec, max_samples=max_samples)
    frame_paths = []
    for idx, point in enumerate(points):
        frame_path = _extract_frame(video_path, cache_root / f"frame_{idx:03d}.jpg", point)
        if frame_path:
            frame_paths.append(frame_path)
    if not frame_paths:
        return []

    reader = _get_reader(model_root, gpu)
    collected: list[str] = []
    for frame_path in frame_paths:
        try:
            image = _load_image_unicode_safe(frame_path)
            if image is None:
                continue
            for _, text, confidence in reader.readtext(image, detail=1, paragraph=False):
                if float(confidence) < 0.25:
                    continue
                collected.append(text)
        except Exception:
            continue
    return _dedupe_texts(collected, max_texts=max_texts)
