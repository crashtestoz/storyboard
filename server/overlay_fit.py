"""Fit an overlay to the frame without stretching it.

Shared by the composite preview and the final cut; ``js/composite-preview.js``
draws the same fit in the browser. Change them together.
"""
from __future__ import annotations

# Boards are 1344x768 or 960x544, not exactly 16:9. An overlay this close to
# the frame's shape fills it, losing a sliver, rather than gaining thin bars.
SNAP = 0.02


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
