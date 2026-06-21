from __future__ import annotations

import math

import numpy as np


def encode_melody(pitch_obj: dict) -> list[float]:
    f0 = np.array(pitch_obj.get("f0", []), dtype=float)
    voiced = f0[f0 > 0]
    if voiced.size == 0:
        return [0.0] * 16
    log_f0 = np.log2(voiced)
    centered = log_f0 - np.mean(log_f0)
    hist, _ = np.histogram(centered, bins=8, range=(-1.0, 1.0), density=True)
    deltas = np.diff(centered) if centered.size > 1 else np.zeros(8)
    dhist, _ = np.histogram(deltas, bins=8, range=(-0.5, 0.5), density=True)
    vector = np.concatenate([hist, dhist]).astype(float)
    norm = math.sqrt(float(np.dot(vector, vector))) or 1.0
    return (vector / norm).tolist()
