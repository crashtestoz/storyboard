"""Match a chained scene's opening colour to the frame it continues from.

A scene rendered from the last frame of the scene before it should run on
without a seam, but H3 opens it a little darker or more saturated than that
frame. Across 46 chained joins on the GWEN boards (2026-12-11) the first
frame was typically 2-5 (of 255) darker than its start frame; on GWEN Summer
scene 1 -> 2 it was 9 darker and visibly more saturated, a jump at the cut.

At assembly, a scene that continues from the scene just before it in the cut
has each of its Y, U and V planes moved (mean and spread) to match the frame
of the scene before that the cut shows last. The correction then fades out
over the scene's first ``EASE`` seconds, back to its own colour, so nothing
renders again. It is measured on the files the cut uses, upscaled ones
included.
"""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path
from typing import Any

#: Seconds over which the correction eases back to the scene's own colour.
EASE = 1.5
#: Frames are measured this small: colour averages need no detail.
_W, _H = 96, 54
#: A change of spread beyond this is not drift; it is held to it.
MAX_GAIN = 1.25
#: Below this the join already matches (mean shift, 0-255, and spread ratio).
MIN_SHIFT = 1.0
MIN_GAIN = 0.02
#: A mean shift this large is not drift: the frames differ (the scene before
#: was rendered again after this one, say). Such a join is left alone.
MAX_SHIFT = 30.0


def plane_stats(video: Path, frame: int) -> list[tuple[float, float]] | None:
    """(mean, spread) of the Y, U and V planes of *video*'s frame *frame*."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or frame < 0:
        return None
    run = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(video),
         "-vf", f"select=eq(n\\,{frame}),scale={_W}:{_H},format=yuv444p",
         "-frames:v", "1", "-f", "rawvideo", "-"],
        capture_output=True, timeout=120)
    size = _W * _H
    if run.returncode != 0 or len(run.stdout) < 3 * size:
        return None
    out = []
    for p in range(3):
        plane = run.stdout[p * size:(p + 1) * size]
        mean = sum(plane) / size
        out.append((mean, math.sqrt(sum((v - mean) ** 2 for v in plane) / size)))
    return out


def correction(before: list[tuple[float, float]], first: list[tuple[float, float]]) -> dict[str, Any] | None:
    """The per-plane move that turns *first* into *before*, or None when the
    two already match or differ too much to be drift."""
    planes, shift = [], 0.0
    for (want_mean, want_sd), (mean, sd) in zip(before, first):
        gain = want_sd / sd if sd > 0.5 else 1.0
        gain = min(MAX_GAIN, max(1 / MAX_GAIN, gain))
        planes.append((mean, gain, want_mean))
        shift = max(shift, abs(want_mean - mean))
    if shift > MAX_SHIFT:
        return None
    if shift < MIN_SHIFT and all(abs(g - 1) < MIN_GAIN for _, g, _ in planes):
        return None
    return {"planes": planes, "shift": shift, "luma": before[0][0] - first[0][0]}


def measure(before_clip: Path, before_frame: int, clip: Path, frame: int) -> dict[str, Any] | None:
    before = plane_stats(before_clip, before_frame)
    first = plane_stats(clip, frame)
    if before is None or first is None:
        return None
    return correction(before, first)


def video_filter(index: int, fix: dict[str, Any], ease: float) -> str:
    """Filter text to append to a yuv420p clip chain: the corrected clip
    crossfading into the clip itself over *ease* seconds from its start.
    The clip keeps its length, timing and every frame position."""
    lut = ":".join(
        f"{name}='clip((val-{mean:.3f})*{gain:.4f}+{want:.3f}\\,0\\,255)'"
        for name, (mean, gain, want) in zip("yuv", fix["planes"]))
    a, b, c = f"cm{index}a", f"cm{index}b", f"cm{index}c"
    return (f",split[{a}][{b}];[{a}]lutyuv={lut}[{c}];"
            f"[{c}][{b}]xfade=transition=fade:duration={ease:.4f}:offset=0,format=yuv420p")
