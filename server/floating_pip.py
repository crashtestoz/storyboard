"""Show a green-screen scene's picture-in-picture box as a floating card.

A scene shot as a rectangular inset on green (a presenter in a corner) is cut
out along the edge of its green, resized, given rounded corners, a border and
a soft shadow, and set in from the edges so the overlay shows all the way
round. The box is found in each clip. A scene without one, such as a person
standing on green, keeps the ordinary key.

Shared by the composite preview and the final cut; ``js/composite-preview.js``
finds and draws the same card in the browser. Change them together.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from . import green_key

# name: (default, lowest, highest)
OPTIONS = {
    "size": (36, 10, 80),       # width, % of the frame's width
    "corners": (8, 0, 50),      # corner radius, % of the card's shorter side
    "gap": (5, 0, 20),          # space to the frame's edges, % of its height
    "border": (4, 0, 20),       # border, in pixels of a 1080-high frame
    "shadow": (80, 0, 100),     # shadow strength, %
}
BORDER_COLOUR = (0xC9, 0xD3, 0xE6)
SAMPLES = 8

Box = tuple[int, int, int, int]     # left, top, width, height


def settings(value: Any = None) -> dict[str, int] | None:
    """Checked settings with defaults filled in; None when it is off."""
    if value is None or value is False:
        return None
    if value is True:
        value = {}
    if not isinstance(value, dict) or set(value) - set(OPTIONS):
        raise ValueError("Floating box settings are " + ", ".join(OPTIONS))
    out = {}
    for name, (default, low, high) in OPTIONS.items():
        number = value.get(name, default)
        if type(number) is not int or not low <= number <= high:
            raise ValueError(f"Floating box {name} must be a whole number from {low} to {high}")
        out[name] = number
    return out


# -- finding the box ---------------------------------------------------------- #

def _box_in(kept: bytes, width: int, height: int) -> Box | None:
    """The solid rectangle of kept (1) pixels in one frame of 0s and 1s."""
    rows = [kept.count(1, y * width, (y + 1) * width) for y in range(height)]
    cols = [kept[x::width].count(1) for x in range(width)]
    if not max(rows):
        return None
    ys = [y for y, n in enumerate(rows) if n * 2 >= max(rows)]
    xs = [x for x, n in enumerate(cols) if n * 2 >= max(cols)]
    left, top, w, h = xs[0], ys[0], xs[-1] - xs[0] + 1, ys[-1] - ys[0] + 1
    area, frame = w * h, width * height
    if w * 10 < width or h * 10 < height or area > 0.8 * frame:
        return None
    inside = sum(kept.count(1, y * width + left, y * width + left + w) for y in range(top, top + h))
    # Solid inside and green outside, or it is not a box.
    if inside < 0.97 * area or sum(rows) - inside > 0.03 * (frame - area):
        return None
    return left, top, w, h


def _shared(boxes: list[Box], width: int, height: int) -> Box | None:
    """The part common to *boxes*, or None if they are different boxes."""
    lefts, tops = [b[0] for b in boxes], [b[1] for b in boxes]
    rights, bottoms = [b[0] + b[2] for b in boxes], [b[1] + b[3] for b in boxes]
    if any(max(edge) - min(edge) > 0.02 * size for edge, size in
           ((lefts, width), (rights, width), (tops, height), (bottoms, height))):
        return None
    left, top = max(lefts), max(tops)
    return left, top, min(rights) - left, min(bottoms) - top


def find_box(clip: Path, start: float, seconds: float, width: int, height: int,
             tolerance: Any = None) -> Box | None:
    """The clip's inset on a *width* x *height* frame, a hair inside its green
    edge; None when that part of the clip does not hold one still box."""
    chain = [f"[0:v]fps={SAMPLES / max(seconds, 1 / 24):.6f},"
             f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
             f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2[pip_seen]",
             *green_key.filters("pip_seen", "pip_keyed", tolerance),
             "[pip_keyed]alphaextract,format=gray,lut=y='gte(val,128)'[pip_kept]"]
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-threads", "2", "-ss", f"{start:.6f}", "-t", f"{seconds:.6f}",
         "-i", str(clip), "-filter_complex", ";".join(chain), "-map", "[pip_kept]",
         "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"], capture_output=True, timeout=90).stdout
    size = width * height
    boxes = [_box_in(raw[at:at + size], width, height) for at in range(0, len(raw) - size + 1, size)]
    if not boxes or None in boxes:
        return None
    box = _shared(boxes, width, height)
    return box and _inside_edge(box, width, height)


def _inside_edge(box: Box, width: int, height: int) -> Box:
    """Drop the blurred line where the box meets the green, not a side that
    already runs to the edge of the frame."""
    left, top, w, h = box
    trim = max(1, round(height * 0.004))
    right, bottom = left + w, top + h
    left += trim if left > 1 else 0
    top += trim if top > 1 else 0
    right -= trim if right < width - 1 else 0
    bottom -= trim if bottom < height - 1 else 0
    return left, top, right - left, bottom - top


# -- drawing the card --------------------------------------------------------- #

def _even(n: float) -> int:
    return max(2, 2 * round(n / 2))     # whole chroma samples in 4:2:0


def layout(box: Box, pip: dict[str, int], width: int, height: int) -> Box:
    """Where the card goes: in the corner of the frame its box was nearest."""
    left, top, w, h = box
    gap = height * pip["gap"] / 100
    zoom = min(width * pip["size"] / 100 / w, (width - 2 * gap) / w, (height - 2 * gap) / h)
    cw, ch = _even(w * zoom), _even(h * zoom)
    x = width - cw - gap if left + w / 2 > width / 2 else gap
    y = height - ch - gap if top + h / 2 > height / 2 else gap
    return 2 * round(x / 2), 2 * round(y / 2), cw, ch


def _distance(x: float, y: float, w: float, h: float, radius: float) -> str:
    """ffmpeg expression: how far a pixel is outside a rounded rectangle."""
    across = f"(abs(X+.5-{x + w / 2:.3f})-{w / 2 - radius:.3f})"
    down = f"(abs(Y+.5-{y + h / 2:.3f})-{h / 2 - radius:.3f})"
    return f"(hypot(max({across},0),max({down},0))+min(max({across},{down}),0)-{radius:.3f})"


def draw(card: Box, pip: dict[str, int], width: int, height: int, folder: Path, name: str) -> list[Path]:
    """Two stills: the shadow and border (whole frame), the card's rounded mask."""
    x, y, w, h = card
    radius = min(w, h) * pip["corners"] / 100
    border = height * pip["border"] / 1080
    edge = "0"
    if border:
        edge = f"clip(.5-{_distance(x - border, y - border, w + 2 * border, h + 2 * border, radius + border if radius else 0)},0,1)"
    soft = height * 0.05
    fade = f"clip(({soft:.3f}-{_distance(x, y + height * 0.015, w, h, radius)})/{2 * soft:.3f},0,1)"
    shade = f"{pip['shadow'] / 100}*ld(1)*ld(1)*(3-2*ld(1))"
    # st() keeps the two shapes; alpha is the border over the shadow.
    alpha = f"st(0,{edge})*0+st(1,{fade})*0+st(2,ld(0)+{shade}*(1-ld(0)))"
    colour = [f"{alpha}*0+{c}*ld(0)/max(ld(2),.001)" for c in BORDER_COLOUR]
    decor, mask = folder / f"{name}-decor.png", folder / f"{name}-mask.png"
    for out, source, geq in (
            (decor, f"color=black:s={width}x{height}", "format=rgba,geq=r='{}':g='{}':b='{}':a='255*({})'".format(*colour, alpha)),
            (mask, f"color=black:s={w}x{h}", f"format=gray,geq=lum='255*clip(.5-{_distance(0, 0, w, h, radius)},0,1)'")):
        made = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", source,
                               "-vf", geq, "-frames:v", "1", str(out)], capture_output=True, text=True, timeout=60)
        if made.returncode:
            raise ValueError("Could not draw the floating box: " + made.stderr[-300:])
    return [decor, mask]


def filters(source: str, base: str, out: str, box: Box, card: Box, first: int,
            when: str = "", form: str = "yuv420") -> list[str]:
    """Lay [source]'s box over [base] as a card. The stills from ``draw`` are
    ffmpeg inputs *first* and *first* + 1; *when* is a timeline expression."""
    left, top, w, h = box
    x, y, cw, ch = card
    timed = f":enable='{when}'" if when else ""
    tag = f"pip{first}"
    return [f"[{source}]format=gbrp,crop={w}:{h}:{left}:{top}:exact=1,scale={cw}:{ch}:flags=lanczos,setsar=1[{tag}_box]",
            f"[{first + 1}:v]format=gray[{tag}_mask]",
            f"[{tag}_box][{tag}_mask]alphamerge[{tag}_card]",
            f"[{base}][{first}:v]overlay=0:0:format={form}{timed}[{tag}_under]",
            f"[{tag}_under][{tag}_card]overlay={x}:{y}:format={form}{timed}[{out}]"]


def group(boxes: list[Box | None], width: int, height: int) -> list[tuple[Box, list[int]]]:
    """Scenes that hold the same box, so the card is steady across their cuts."""
    groups: list[tuple[Box, list[int]]] = []
    for i, box in enumerate(boxes):
        if box is None:
            continue
        for n, (known, scenes) in enumerate(groups):
            both = _shared([known, box], width, height)
            if both:
                groups[n] = (both, scenes + [i])
                break
        else:
            groups.append((box, [i]))
    return groups
