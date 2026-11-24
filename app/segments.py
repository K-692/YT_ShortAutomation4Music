"""Which parts of each source video already became a Short (so no segment is ever reused)."""
from __future__ import annotations

OVERLAP_TOLERANCE = 1.0  # seconds of overlap tolerated at a boundary (frame/rounding slack)


def merge(ranges: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[list[float]] = []
    for s, e in sorted((float(s), float(e)) for s, e in ranges if e > s):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(a, b) for a, b in out]


def free_gaps(duration: float, used: list[tuple[float, float]], min_len: float) -> list[tuple[float, float]]:
    """Unused stretches of the video that are at least `min_len` seconds long."""
    gaps, cursor = [], 0.0
    for s, e in merge(used):
        if s - cursor >= min_len:
            gaps.append((cursor, s))
        cursor = max(cursor, e)
    if duration - cursor >= min_len:
        gaps.append((cursor, duration))
    return gaps


def overlap_seconds(start: float, end: float, used: list[tuple[float, float]]) -> float:
    return max((min(end, e) - max(start, s) for s, e in used), default=0.0)


def overlaps_used(start: float, end: float, used: list[tuple[float, float]]) -> bool:
    return overlap_seconds(start, end, used) > OVERLAP_TOLERANCE
