from __future__ import annotations

import numpy as np


def sanitize_pitch(f0: list[float]) -> list[float]:
    arr = np.array(f0, dtype=float)
    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    arr[arr < 40.0] = 0.0
    return arr.tolist()
