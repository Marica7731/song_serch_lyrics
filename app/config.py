from __future__ import annotations

import os
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yaml"


def _deep_merge(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    with path.open("r", encoding="utf-8") as fh:
        config = yaml.safe_load(fh) or {}
    return apply_env_overrides(config)


def apply_env_overrides(config: dict[str, Any]) -> dict[str, Any]:
    updated = deepcopy(config)
    model_root = os.environ.get("MUSIC_ID_MODEL_DIR")
    cache_root = os.environ.get("MUSIC_ID_CACHE_DIR")
    output_root = os.environ.get("MUSIC_ID_OUTPUT_DIR")
    if model_root:
        updated.setdefault("paths", {})["model_root"] = model_root
    if cache_root:
        updated.setdefault("paths", {})["cache_root"] = cache_root
    if output_root:
        updated.setdefault("paths", {})["output_root"] = output_root
    return updated


def override_config(config: dict[str, Any], overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    if not overrides:
        return config
    return _deep_merge(config, overrides)
