"""Render one scene-local overlay preview for clients without a canvas."""
from __future__ import annotations

import base64
import math
import re
import subprocess
import tempfile
from pathlib import Path

from . import assemble, floating_pip, green_key, overlay_fit


def render(clip: Path, plate: Path, trim_in: float, args: dict) -> dict:
    frame = args.get("frame", 0)
    if type(frame) is not int or frame < 0:
        raise ValueError("frame must be a non-negative integer")
    seconds = frame / assemble.FPS
    if seconds >= assemble._video_seconds(clip):
        raise ValueError("frame is outside the rendered scene")
    size = assemble._ffprobe("-select_streams", "v:0", "-show_entries", "stream=width,height",
                             "-of", "csv=p=0:s=x", str(clip))
    if not re.fullmatch(r"[1-9]\d*x[1-9]\d*", size):
        raise ValueError("Could not read the rendered scene dimensions")
    width, height = map(int, size.split("x"))
    timing = ""
    if plate.suffix.lower() in {".mp4", ".mov", ".m4v", ".webm", ".mkv"}:
        length = round(assemble.overlay_seconds(plate) * assemble.FPS)
        if length < 1:
            raise ValueError("Could not read overlay video duration")
        # Whole frames, as the cut counts them: trims are stored to 4 decimals.
        ahead = max(0, frame - round(trim_in * assemble.FPS)) % length
        # Laid on the 24 fps grid like the final cut rather than seeked, so a
        # slow or uneven overlay (a screen recording) holds its frame between
        # updates. Never decodes further than the scene is long.
        timing = (f"setpts=PTS-STARTPTS,fps={assemble.FPS},"
                  f"tpad=stop_mode=clone:stop=-1,trim=start_frame={ahead},setpts=PTS-STARTPTS,")
    elif plate.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
        raise ValueError("Choose an image or video overlay")

    filters = [f"[1:v]{timing}{overlay_fit.filters(width, height)},format=rgb24[plate]"]
    mode, card = args.get("mode", "green"), None
    if mode == "inset":
        rect = args.get("inset")
        if not isinstance(rect, list) or len(rect) != 4 or not all(
                type(n) in (int, float) and math.isfinite(n) and 0 <= n <= 1 for n in rect):
            raise ValueError("inset must be [x, y, width, height] in fractions of the scene")
        x, y, w, h = rect
        left, top = round(x * width), round(y * height)
        w, h = round((x + w) * width) - left, round((y + h) * height) - top
        if w < 1 or h < 1 or left + w > width or top + h > height:
            raise ValueError("inset must fit inside the scene and contain at least one pixel")
        filters += [f"[0:v]format=rgb24,crop={w}:{h}:{left}:{top}:exact=1[fg]",
                    f"[plate][fg]overlay={left}:{top}:format=rgb[out]"]
    elif mode == "green":
        pip = floating_pip.settings(args.get("pip"))
        box = pip and floating_pip.find_box(clip, 0, assemble._video_seconds(clip), width, height,
                                            args.get("tolerance"))
        if box:
            card = floating_pip.layout(box, pip, width, height)
            filters += floating_pip.filters("0:v", "plate", "out", box, card, 2, form="gbrp")
        else:
            filters += [*green_key.filters("0:v", "fg", args.get("tolerance")),
                        "[plate][fg]overlay=format=rgb[out]"]
    else:
        raise ValueError("mode must be green or inset")
    with tempfile.TemporaryDirectory() as folder:
        stills = floating_pip.draw(card, pip, width, height, Path(folder), "pip") if card else []
        command = ["ffmpeg", "-nostdin", "-v", "error", "-filter_complex_threads", "1",
                   "-ss", str(seconds), "-i", str(clip), "-i", str(plate)]
        for still in stills:
            command += ["-i", str(still)]
        command += ["-filter_complex", ";".join(filters), "-map", "[out]",
                    "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1"]
        result = subprocess.run(command, capture_output=True, timeout=90)
    if result.returncode or not result.stdout:
        raise ValueError("Could not decode composite frame: " + result.stderr.decode(errors="replace")[-500:])
    return {"type": "image", "mimeType": "image/png",
            "data": base64.b64encode(result.stdout).decode("ascii")}
