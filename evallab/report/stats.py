"""Small statistics the reports share."""

from __future__ import annotations

import math


def wilson(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """The Wilson score interval for a proportion. Unlike the plain normal interval it stays inside 0..1 and
    is honest at the extremes: 0 of 30 is "up to about 11%", not "exactly 0%"."""
    if total == 0:
        return 0.0, 1.0
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    # At the extremes the bound is exactly 0 (no successes) or exactly 1 (all of them); floating point leaves
    # 1e-16 of residue, which would put the estimate outside its own interval.
    low = 0.0 if successes == 0 else max(0.0, centre - half)
    high = 1.0 if successes == total else min(1.0, centre + half)
    return low, high
