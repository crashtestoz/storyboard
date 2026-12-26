#!/usr/bin/env python3
"""Record scripted clicks in a demo Storyboard, in time with a presenter's words.

The presenter scenes come first and set the timing:

  1. Render the presenter on green, then assemble that project.
  2. words   read each scene's length and spoken words from the finished cut
       uv run --no-project --python 3.12 --with faster-whisper \\
         python tools/record_tutorial.py words --server http://localhost:9877 --board SLUG words.json
  3. record  play a click plan (JSON) in a demo Storyboard, timed to those words
       uv run --no-project --with playwright --with pillow \\
         python tools/record_tutorial.py record plan.json words.json screen.mp4
  4. Set screen.mp4 as the project's global overlay (green, floating box) and assemble again.

The demo must be a second Storyboard with its own data folder (default port 9878).
Port 9877 is refused: the clicks create and change projects. Needs ffmpeg.

The plan has the demo "url", the "board" to open, "targets" (short names for CSS
selectors) and one entry in "scenes" for each presenter scene:

  {"presenter": "lower-left", "steps": [
    {"zoom": 1.3, "at": 0, "take": 0.9},
    {"click": "new", "at": "new+0.1"},
    {"type": "My First Story", "rate": 14, "at": "after+0.5"}]}

Steps are zoom, move, click, type, press and scroll. "at" is seconds into the scene,
a spoken word ("card", "word#2", "word+0.2"), "end", or "after" (the last step's end).
"presenter" is the corner the floating box is in; lower-right is the default.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FPS = 24
PAGE = (1440, 816)      # the browser window, in page pixels
OUT = (1920, 1088)
CORNERS = ("lower-right", "lower-left", "upper-right", "upper-left")


# -- words -------------------------------------------------------------------- #

def read_words(server: str, board: str, out: str) -> None:
    import numpy as np
    from faster_whisper import WhisperModel

    base = f"{server.rstrip('/')}/api/boards/{urllib.parse.quote(board)}"
    timing = json.load(urllib.request.urlopen(base + "/cut-timing", timeout=30))
    data = json.load(urllib.request.urlopen(base, timeout=30))
    final = (data.get("board", data).get("finalVideo") or {}).get("url")
    if not final or any(s.get("start") is None for s in timing["scenes"]):
        raise SystemExit("Render every scene and assemble the project first")
    model, scenes = WhisperModel("small.en", device="cpu", compute_type="int8", cpu_threads=6), []
    with tempfile.TemporaryDirectory() as tmp:
        movie = Path(tmp, "final.mp4")
        with urllib.request.urlopen(server.rstrip("/") + urllib.parse.quote(final, safe="/%?=&"), timeout=120) as src:
            movie.write_bytes(src.read())
        pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(movie), "-vn", "-ac", "1", "-ar", "16000",
                              "-f", "f32le", "-"], capture_output=True, check=True).stdout
    sound = np.frombuffer(pcm, np.float32)
    if abs(len(sound) / 16000 - timing["duration"]) > 0.25:
        raise SystemExit(f"The final video is {len(sound) / 16000:.2f}s but the scenes add up to "
                         f"{timing['duration']:.2f}s: assemble it again first")
    for scene in timing["scenes"]:
        part = sound[round(scene["start"] * 16000):round(scene["end"] * 16000)]
        found, _ = model.transcribe(part, word_timestamps=True, language="en")
        words = [[w.word.strip(), round(w.start, 2), round(w.end, 2)] for s in found for w in s.words]
        frames = round(scene["end"] * FPS) - round(scene["start"] * FPS)
        scenes.append({"label": scene["label"], "frames": frames, "words": words})
        print(f"{scene['label']} ({frames} frames): " + " ".join(f"{w}[{a}]" for w, a, _ in words))
    Path(out).write_text(json.dumps(scenes, indent=1))


# -- the plan ----------------------------------------------------------------- #

def _plain(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum())


def when(at, scene: dict, number: int, last: float) -> float:
    """Seconds into the scene: 1.5, "word", "word#2", "word+0.2", "end" or "after+0.3"."""
    if isinstance(at, (int, float)):
        return float(at)
    match = re.fullmatch(r"\s*([^#+\-]+?)(?:#(\d+))?\s*([+-]\s*[\d.]+)?\s*", at)
    if not match:
        raise SystemExit(f"Scene {number}: cannot read the time {at!r}")
    name, nth, shift = match[1], int(match[2] or 1), float((match[3] or "0").replace(" ", ""))
    if name == "after":
        return last + shift
    if name == "end":
        return scene["frames"] / FPS + shift
    heard = [w[1] for w in scene["words"] if _plain(w[0]) == _plain(name)]
    if len(heard) < nth:
        raise SystemExit(f"Scene {number}: {at!r} was not heard. Heard: " + " ".join(w[0] for w in scene["words"]))
    return heard[nth - 1] + shift


def presenter(corner: str, pip: dict) -> tuple[float, float, float, float]:
    """About where the floating box will be, in output pixels. Its real height
    follows the clip; 0.82 of the width suits an inset 378 x 311."""
    w = OUT[0] * pip.get("size", 36) / 100
    h, gap = w * 0.823, OUT[1] * pip.get("gap", 5) / 100
    x = OUT[0] - w - gap if corner.endswith("right") else gap
    y = OUT[1] - h - gap if corner.startswith("lower") else gap
    return x, y, x + w, y + h


def _ease(u: float) -> float:
    return 0.0 if u <= 0 else 1.0 if u >= 1 else u * u * (3 - 2 * u)


class Track:
    """Values that glide from wherever they are to each new target."""

    def __init__(self, value):
        self.start, self.stop, self.old, self.new = 0.0, 0.0, tuple(value), tuple(value)

    def go(self, now: float, stop: float, value) -> None:
        self.old, self.new, self.start, self.stop = self(now), tuple(value), now, max(stop, now + 1 / FPS)

    def __call__(self, now: float):
        u = 1.0 if self.stop <= self.start else _ease((now - self.start) / (self.stop - self.start))
        return tuple(a + (b - a) * u for a, b in zip(self.old, self.new))


# -- drawing ------------------------------------------------------------------ #

def _arrow():
    from PIL import Image, ImageDraw
    k = 8
    im = Image.new("RGBA", (40 * k, 52 * k), (0, 0, 0, 0))
    points = [(x * k, y * k) for x, y in [(3, 2), (3, 38), (11.5, 30), (17.5, 44), (24, 41), (18, 27.5), (30, 27.5)]]
    draw = ImageDraw.Draw(im)
    draw.polygon(points, fill="black")
    draw.line(points + points[:2], fill="white", width=int(2.6 * k), joint="curve")
    return im.resize((40, 52), Image.LANCZOS)


def window(view):
    """The part of the page on show: left, top, width, height."""
    zoom, x, y = view
    w, h = PAGE[0] / zoom, PAGE[1] / zoom
    return min(max(x, 0), PAGE[0] - w), min(max(y, 0), PAGE[1] - h), w, h


def compose(shot: bytes, view, mouse, rings, arrow) -> bytes:
    from PIL import Image, ImageDraw
    im = Image.open(io.BytesIO(shot)).convert("RGB")
    left, top, w, h = window(view)
    im = im.resize(OUT, Image.LANCZOS, box=(left * 2, top * 2, (left + w) * 2, (top + h) * 2))
    x, y = (mouse[0] - left) * OUT[0] / w, (mouse[1] - top) * OUT[1] / h
    for u in rings:
        if 0 <= u < 1:
            ring, r = Image.new("RGBA", (160, 160), (0, 0, 0, 0)), 16 + 48 * u
            ImageDraw.Draw(ring).ellipse((80 - r,) * 2 + (80 + r,) * 2, outline=(90, 170, 255, int(255 * (1 - u))), width=6)
            im.paste(ring, (round(x) - 80, round(y) - 80), ring)
    im.paste(arrow, (round(x) - 3, round(y) - 2), arrow)
    return im.tobytes()


# -- recording ---------------------------------------------------------------- #

def record(plan_file: str, words_file: str, out: str) -> None:
    from playwright.sync_api import sync_playwright

    plan, timing = json.loads(Path(plan_file).read_text()), json.loads(Path(words_file).read_text())
    url = plan.get("url", "http://localhost:9878")
    if urllib.parse.urlsplit(url).port in (9877, None):
        raise SystemExit("Record in a demo Storyboard on another port, not the real one")
    if len(plan["scenes"]) != len(timing):
        raise SystemExit(f"The plan has {len(plan['scenes'])} scenes and the cut has {len(timing)}")
    names, arrow = plan.get("targets", {}), _arrow()
    encoder = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{OUT[0]}x{OUT[1]}",
         "-r", str(FPS), "-i", "-", "-vf", "scale=out_color_matrix=bt709:out_range=tv", "-c:v", "libx264",
         "-crf", "14", "-preset", "fast", "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
         "-color_trc", "bt709", "-movflags", "+faststart", out], stdin=subprocess.PIPE)

    with sync_playwright() as play, ThreadPoolExecutor(4) as pool:
        launch = {"executable_path": plan["browser"]} if plan.get("browser") else {}
        page = play.chromium.launch(**launch).new_page(
            viewport={"width": PAGE[0], "height": PAGE[1]}, device_scale_factor=2)
        key = "storyboardToVideo.lastOpenedSlug"
        page.add_init_script(f"if(!localStorage.getItem('{key}'))localStorage.setItem('{key}',{json.dumps(plan['board'])})")
        page.goto(url)
        page.wait_for_selector(".shot-card")
        # The render engine label: a demo computer without an engine shows it in red.
        page.add_style_tag(content="#backendBadge {visibility: hidden !important}")
        page.wait_for_timeout(2500)
        frames: deque = deque()
        mouse, view = Track(plan.get("mouse", (700, 430))), Track((1, 0, 0))

        def place(target, step):
            """A target's centre (or its "spot"), found when the step begins."""
            if isinstance(target, list):
                return tuple(target)
            box = page.locator(names.get(target, target)).nth(step.get("nth", 1) - 1).bounding_box(timeout=1500)
            across, down = step.get("spot", (.5, .5))
            return box["x"] + box["width"] * across, box["y"] + box["height"] * down

        def scroll(step, now, stop):
            """Glide a panel until the target is near its top, or back to 0."""
            goal = page.evaluate(
                """([panel, target, text]) => {const p = document.querySelector(panel); if (!target && !text) return [p.scrollTop, 0];
                let n = target ? document.querySelector(target) : [...p.querySelectorAll('*')].filter(e =>
                  e.textContent.trim().toLowerCase().startsWith(text.toLowerCase()) && e.getBoundingClientRect().height).pop();
                return [p.scrollTop, p.scrollTop + n.getBoundingClientRect().top - p.getBoundingClientRect().top - 110]}""",
                [step["scroll"], names.get(step.get("to"), step.get("to")), step.get("text")])
            glide = Track(goal[:1])
            glide.go(now, stop, goal[1:])
            return lambda t: page.evaluate("([p, y]) => {document.querySelector(p).scrollTop = y}", [step["scroll"], glide(t)[0]])

        for number, (scene, clip) in enumerate(zip(plan["scenes"], timing), 1):
            corner = scene.get("presenter", "lower-right")
            if corner not in CORNERS:
                raise SystemExit(f"Scene {number}: presenter must be one of {', '.join(CORNERS)}")
            hidden = presenter(corner, plan.get("pip", {}))
            length, last, todo, clicks, glides = clip["frames"] / FPS, 0.0, [], [], []
            mouse.start -= 99; mouse.stop -= 99; view.start -= 99; view.stop -= 99
            for step in scene.get("steps", []):
                at = when(step.get("at", "after+0.2"), clip, number, last)
                if "zoom" in step:
                    todo.append((at, lambda t, s=step: view.go(t, t + s.get("take", .8), (s["zoom"], *s.get("from", (0, 0))))))
                    continue        # runs alongside the other steps
                if "scroll" in step:
                    take = step.get("take", .45)
                    todo.append((at, lambda t, s=step, d=take: glides.append((t + d, scroll(s, t, t + d)))))
                    last = at + take
                elif "type" in step:
                    rate = step.get("rate", 20)
                    for i, letter in enumerate(step["type"]):
                        todo.append((at + i / rate, lambda t, c=letter: page.keyboard.insert_text(c)))
                    last = at + len(step["type"]) / rate
                elif "press" in step:
                    todo.append((at, lambda t, k=step["press"]: page.keyboard.press(k)))
                    last = at
                else:
                    target = step.get("click", step.get("move"))
                    begin = max(at - step.get("take", .5), last + .05 if last else 0, 0)
                    at = max(at, begin + .2)
                    todo.append((begin, lambda t, g=target, s=step, a=at: mouse.go(t, a - .04, place(g, s))))
                    if "click" in step:
                        def press(t, s=step):
                            x, y = mouse(t)
                            left, top, w, h = window(view(t))
                            sx, sy = (x - left) * OUT[0] / w, (y - top) * OUT[1] / h
                            if hidden[0] < sx < hidden[2] and hidden[1] < sy < hidden[3]:
                                raise SystemExit(f"Scene {number}: the click on {s['click']!r} is behind the presenter ({corner}). "
                                                 "Zoom, or move the presenter to another corner for this scene")
                            if not (0 <= sx <= OUT[0] and 0 <= sy <= OUT[1]):
                                raise SystemExit(f"Scene {number}: the click on {s['click']!r} is outside the zoomed picture")
                            clicks.append(t)
                            page.mouse.click(x, y)
                        todo.append((at, press))
                    last = at
            todo.sort(key=lambda item: item[0])
            if todo and todo[-1][0] > length - .1:
                raise SystemExit(f"Scene {number}: the last step is at {todo[-1][0]:.2f}s but the scene is {length:.2f}s. "
                                 "Shorten the typing or split the scene")
            for frame in range(clip["frames"]):
                now = frame / FPS
                while todo and todo[0][0] <= now:
                    todo.pop(0)[1](now)
                for stop, glide in list(glides):
                    glide(now)
                    if now >= stop:
                        glides.remove((stop, glide))
                page.mouse.move(*mouse(now))
                shot = page.screenshot(type="jpeg", quality=95)
                frames.append(pool.submit(compose, shot, view(now), mouse(now), [(now - c) / .4 for c in clicks], arrow))
                while frames and (len(frames) > 12 or frames[0].done()):
                    encoder.stdin.write(frames.popleft().result())
            print(f"scene {number}: {clip['frames']} frames, last step ends {last:.2f}s of {length:.2f}s", flush=True)
        while frames:
            encoder.stdin.write(frames.popleft().result())
    encoder.stdin.close()
    if encoder.wait():
        raise SystemExit("ffmpeg could not write the recording")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    words = sub.add_parser("words")
    words.add_argument("--server", default="http://localhost:9877")
    words.add_argument("--board", required=True)
    words.add_argument("out")
    rec = sub.add_parser("record")
    for name in ("plan", "words", "out"):
        rec.add_argument(name)
    args = parser.parse_args()
    if args.command == "words":
        read_words(args.server, args.board, args.out)
    else:
        record(args.plan, args.words, args.out)


if __name__ == "__main__":
    sys.exit(main())
