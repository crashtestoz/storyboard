"""Fit an overlay to the frame without stretching it.

Shared by the composite preview and the final cut; ``js/composite-preview.js``
draws the same fit in the browser. Change them together.
"""
from __future__ import annotations

import json
import subprocess
from math import gcd
from pathlib import Path

# Boards are 1344x768 or 960x544, not exactly 16:9. An overlay this close to
# the frame's shape fills it, losing a sliver, rather than gaining thin bars.
SNAP = 0.02

# The longest side the final cut grows to for a larger overlay: 4K.
LONGEST = 3840


def full_size(plate: Path, width: int, height: int) -> tuple[int, int]:
    """The frame, enlarged until *plate* is about its own size on it, so small
    text in a screen recording stays sharp. Never smaller than it was.

    The frame keeps its exact shape: a rounded one would leave the scenes a
    thin black edge, which hides where a presenter's green-screen box ends."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", str(plate)],
            capture_output=True, text=True, timeout=30).stdout
        stream = json.loads(out)["streams"][0]
        wide, high = int(stream["width"]), int(stream["height"])
        across, _, down = str(stream.get("sample_aspect_ratio") or "1:1").partition(":")
        if int(across) > 0 and int(down or 0) > 0:
            wide = wide * int(across) / int(down)
        turned = next((side["rotation"] for side in stream.get("side_data_list") or [] if "rotation" in side), 0)
        if round(float(turned)) % 180:
            wide, high = high, wide
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as exc:
        raise ValueError("Could not read the overlay video's size") from exc
    shared = gcd(width, height)
    w, h = width // shared, height // shared
    # Even steps, so both sides suit 4:2:0.
    steps = 2 * round(max(wide / w, high / h) / 2)
    steps = min(steps, LONGEST // max(w, h) // 2 * 2)
    return (w * steps, h * steps) if steps > shared else (width, height)


def filters(width: int, height: int) -> str:
    """ffmpeg filters: the whole overlay, centred, with black bars if needed."""
    shown = "iw*sar"        # width as displayed, for non-square pixels
    near = f"lt(abs({shown}*{height}/(ih*{width})-1),{SNAP})"
    across, down = f"{width}/({shown})", f"{height}/ih"
    zoom = f"if({near},max({across},{down}),min({across},{down}))"
    # Even sizes: pad rounds odd ones down in 4:2:0 and then refuses the input.
    return (f"scale=w='max(2,2*round({shown}*{zoom}/2))':h='max(2,2*round(ih*{zoom}/2))',setsar=1,"
            f"pad=w='max(iw,{width})':h='max(ih,{height})':x='(ow-iw)/2':y='(oh-ih)/2':color=black,"
            f"crop={width}:{height}")
