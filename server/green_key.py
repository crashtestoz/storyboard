"""The green-screen key shared by the composite preview and the final cut.

A pixel is keyed by how far its green exceeds its other two channels, so
ordinary chroma green (#00B140) and uneven lighting key as well as pure green.
``js/composite-preview.js`` applies the same formula and default in the
browser; change them together.
"""
from __future__ import annotations

from typing import Any

DEFAULT_TOLERANCE = 125
# Above this, greys and skin would start to turn see-through.
MAX_TOLERANCE = 189


def tolerance(value: Any = None) -> int:
    if value is None:
        return DEFAULT_TOLERANCE
    if type(value) is not int or not 0 <= value <= MAX_TOLERANCE:
        raise ValueError(f"Green tolerance must be a whole number from 0 to {MAX_TOLERANCE}")
    return value


def filters(source: str, out: str, value: Any = None) -> list[str]:
    """ffmpeg filters that turn [source] into [out] with its green transparent.

    alpha = clip((205 - tolerance - (green - max(red, blue))) / 16, 0, 1).
    Built from plane filters because geq is about 40 times slower.
    """
    threshold = 205 - tolerance(value)
    return [f"[{source}]format=gbrp,split[gk_colour][gk_planes]",
            # extractplanes always outputs in r, g, b order, however they are listed.
            "[gk_planes]extractplanes=r+g+b[gk_r][gk_g][gk_b]",
            "[gk_r][gk_b]blend=all_mode=lighten[gk_max]",
            "[gk_g][gk_max]blend=all_mode=subtract,"
            f"lut=y='255*clip(({threshold}-val)/16,0,1)'[gk_alpha]",
            f"[gk_colour][gk_alpha]alphamerge[{out}]"]
