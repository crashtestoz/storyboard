"""A line of text burned into the final cut, and the cut's export size.

Made for YouTube Shorts: a channel tag such as "Hey it's Gwen" on every frame
of ``final.mp4``, in the style of the hand-made Gwen Shorts (Avenir Next Heavy,
one highlighted word in gold, a soft dark shadow over a soft dark gradient).

Two board settings, both under ``board["assembly"]`` so a change marks the cut
out of date through ``assemble.assembly_fingerprint``:

*   ``textOverlay``: ``{"enabled", "text", "highlight", "position"}``.
    ``highlight`` is the part of ``text`` drawn in gold (the last match wins,
    so "Gwen" in "Hey it's Gwen" is the name, not a word inside another one).
    ``position`` is ``"bottom"`` (above the strip YouTube covers with the
    title, channel and subscribe button) or ``"top"``.
*   ``upscale1080``: export the cut at 1080 on its short side. A 9:16 or 16:9
    render within 2 % of the exact ratio is scaled to cover 1080x1920 or
    1920x1080 and the few spare pixels cropped, so YouTube adds no bars.

Neither ffmpeg build this app runs on can draw text (no drawtext, no libass)
and the server has no imaging library, so the text is drawn by macOS itself:
AppKit through ``osascript -l JavaScript``, which every Mac has. The overlay
is one transparent PNG the size of the output frame, laid over the joined cut
after all fades and crossfades, so it never changes the cut's timing.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

FONT = "AvenirNext-Heavy"
WHITE = (255, 255, 255)
GOLD = (255, 205, 110)
POSITIONS = ("bottom", "top")
MAX_TEXT = 80

# Text centre as a fraction of the frame height, measured from the top. The
# bottom spot matches the Gwen Shorts (y 1400 of 1920).
CENTRE = {"bottom": 0.729, "top": 0.12}
# Cap height relative to frame height: 100 px Avenir Next Heavy at 1920.
SIZE = 100 / 1920
# The text may use at most this much of the width: in a Short the like,
# comment and share buttons sit on the right.
MAX_WIDTH = 0.70

_JXA = r"""
ObjC.import('Foundation'); ObjC.import('AppKit');
function run(argv) {
  const spec = JSON.parse(argv[0]);
  const W = spec.width, H = spec.height;
  const rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, W, H, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
  $.NSGraphicsContext.saveGraphicsState;
  $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep));
  // AppKit's origin is bottom-left; spec.centre is measured from the top.
  const black = (a) => $.NSColor.colorWithSRGBRedGreenBlueAlpha(0, 0, 0, a);
  const band = spec.gradient;
  if (band) {
    const g = $.NSGradient.alloc.initWithStartingColorEndingColor(black(0), black(band.alpha));
    // angle 90 runs bottom -> top, 270 top -> bottom: dark at the frame edge.
    g.drawInRectAngle($.NSMakeRect(0, band.y, W, band.h), band.fromTop ? 90 : 270);
  }
  let font = $.NSFont.fontWithNameSize(spec.font, spec.size);
  if (!font || font.isNil()) font = $.NSFont.boldSystemFontOfSize(spec.size);
  const measure = (f) => spec.runs.map((r) => {
    const d = $.NSMutableDictionary.alloc.init;
    d.setObjectForKey(f, $.NSFontAttributeName);
    const s = $.NSString.alloc.initWithUTF8String(r.text);
    return { s, d, r, size: s.sizeWithAttributes(d) };
  });
  let runs = measure(font);
  let total = runs.reduce((a, x) => a + x.size.width, 0);
  if (total > spec.maxWidth) {
    font = $.NSFont.fontWithNameSize(font.fontName, spec.size * spec.maxWidth / total);
    runs = measure(font);
    total = runs.reduce((a, x) => a + x.size.width, 0);
  }
  const shadow = $.NSShadow.alloc.init;
  shadow.shadowBlurRadius = font.pointSize * 0.16;
  shadow.shadowOffset = $.NSMakeSize(0, 0);
  shadow.shadowColor = black(0.85);
  let x = (W - total) / 2;
  for (const run of runs) {
    run.d.setObjectForKey($.NSColor.colorWithSRGBRedGreenBlueAlpha(run.r.color[0] / 255, run.r.color[1] / 255, run.r.color[2] / 255, 1), $.NSForegroundColorAttributeName);
    run.d.setObjectForKey(shadow, $.NSShadowAttributeName);
    run.s.drawAtPointWithAttributes($.NSMakePoint(x, H - spec.centre - run.size.height / 2), run.d);
    x += run.size.width;
  }
  $.NSGraphicsContext.currentContext.flushGraphics;
  $.NSGraphicsContext.restoreGraphicsState;
  const ok = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $()).writeToFileAtomically($(spec.out), true);
  return JSON.stringify({ ok: !!ok, width: total, font: font.fontName.js, size: font.pointSize });
}
"""


def settings(assembly: dict[str, Any] | None) -> dict[str, Any] | None:
    """The overlay to draw, checked, or None when there is none."""
    raw = (assembly or {}).get("textOverlay")
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return None
    text = " ".join(str(raw.get("text") or "").split())
    if not text:
        return None
    if len(text) > MAX_TEXT:
        raise ValueError(f"Title overlay: keep the text under {MAX_TEXT} characters")
    position = raw.get("position") or "bottom"
    if position not in POSITIONS:
        raise ValueError("Title overlay: position must be top or bottom")
    highlight = " ".join(str(raw.get("highlight") or "").split())
    return {"text": text, "highlight": highlight, "position": position}


def runs(text: str, highlight: str) -> list[dict[str, Any]]:
    """*text* split into white and gold runs; the last *highlight* is gold."""
    at = text.rfind(highlight) if highlight else -1
    if at < 0:
        return [{"text": text, "color": list(WHITE)}]
    parts = [(text[:at], WHITE), (highlight, GOLD), (text[at + len(highlight):], WHITE)]
    return [{"text": t, "color": list(c)} for t, c in parts if t]


STANDARD_LONG = {1080: 1920, 1440: 2560, 2160: 3840}


def output_size(width: int, height: int, upscale: bool, short: int = 1080) -> tuple[int, int]:
    """The exported frame size for a cut joined at *width* x *height*:
    *short* px on the short side (1080, 1440 for 2K, 2160 for 4K), snapped to
    the exact 16:9, 9:16 or square frame when within 2 % of it."""
    if not upscale:
        return width, height
    long = STANDARD_LONG.get(short, round(short * 16 / 9 / 2) * 2)
    for w, h in ((short, long), (long, short), (short, short)):
        if abs((width / height) / (w / h) - 1) <= 0.02:
            return w, h
    if width <= height:
        return short, round(height * short / width / 2) * 2
    return round(width * short / height / 2) * 2, short


def draw(overlay: dict[str, Any], out: Path, width: int, height: int) -> str:
    """Draw the overlay PNG at the output size. Returns an error, or ""."""
    osascript = shutil.which("osascript")
    if not osascript:
        return "the title overlay is drawn by macOS, and osascript is not available here"
    bottom = overlay["position"] == "bottom"
    size = height * SIZE
    centre = height * CENTRE[overlay["position"]]
    # Dark behind the text, easing off away from it (from 57 % of the height
    # down, or from the top edge to 25 %): the Gwen Shorts' gradient.
    band = ({"y": 0, "h": height * 0.43, "alpha": 0.62, "fromTop": False} if bottom
            else {"y": height * 0.75, "h": height * 0.25, "alpha": 0.55, "fromTop": True})
    spec = {
        "width": width, "height": height, "font": FONT, "size": size,
        "centre": centre, "maxWidth": width * MAX_WIDTH, "gradient": band,
        "runs": runs(overlay["text"], overlay["highlight"]), "out": str(out),
    }
    try:
        proc = subprocess.run([osascript, "-l", "JavaScript", "-e", _JXA, json.dumps(spec)],
                              capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return "drawing the title overlay timed out"
    if proc.returncode != 0 or not out.is_file():
        return "could not draw the title overlay: " + ((proc.stderr or proc.stdout).strip()[-300:] or f"exit {proc.returncode}")
    return ""


def video_filter(source: str, out_label: str, joined: tuple[int, int], size: tuple[int, int],
                 overlay_input: int | None) -> str:
    """Filters taking the joined cut *source* to *out_label*: scaled to *size*
    (covering, then centre-cropped) and with the overlay PNG input on top."""
    (jw, jh), (w, h) = joined, size
    chain = f"[{source}]"
    if (w, h) != (jw, jh):
        chain += (f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,"
                  f"crop={w}:{h},setsar=1")
    else:
        chain += "null"
    if overlay_input is None:
        return chain + f",format=yuv420p[{out_label}]"
    return (chain + "[scaled];"
            f"[{overlay_input}:v]format=rgba[title];"
            f"[scaled][title]overlay=0:0:shortest=1:format=auto,format=yuv420p[{out_label}]")
