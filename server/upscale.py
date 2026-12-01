"""Upscaling a 768p board's video to 1080p, 2K or 4K.

Settings -> Frame size offers this once the frame size is the 768p canvas
(768 px on the short side, H3-Base's largest). The choice lives in
``board["assembly"]["upscale"]``::

    {"target": "off" | "1080" | "1440" | "2160", "method": "ai" | "resize"}

Two methods, so they can be compared:

*   ``ai``: every scene's clip is upscaled 2x by Real-ESRGAN on CoreML, right
    after it renders (the Output panel's Upscaling tile), and the cut is then
    joined from those clips and scaled to the target. Re-rendering a scene
    upscales only that scene again; changing the target reuses every 2x clip.
*   ``resize``: no per-scene work; the joined cut is scaled to the target with
    Lanczos, as the older "Export the final cut at 1080p" switch did.

Either way the title overlay is drawn at the target size, so it stays sharp,
and the finished cut is also kept as ``final-<1080p|2K|4K>-<ai|resize>.mp4``
next to ``final.mp4`` so the two methods can be watched side by side.

A 2x clip sits next to its source as ``<stem>-x2.mp4`` with a ``.json``
sidecar recording the source's size and modification time; it is current only
while those still match, so a re-rendered or re-dubbed clip is upscaled again.

The upscaler is part of Storyboard: ``tools/esrgan_stream.py``, run with its
own Python in ``vendor/upscaler/.venv`` and the CoreML model in
``vendor/upscaler/weights``, both installed by ``./setup.sh`` (or
``setup/add.sh upscaler`` on an existing install).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

TARGETS: dict[str, tuple[str, int]] = {
    "1080": ("1080p", 1080),
    "1440": ("2K", 1440),
    "2160": ("4K", 2160),
}
METHODS = {"ai": "AI upscale (Real-ESRGAN)", "resize": "Simple resize"}
MIN_SHORT_EDGE = 768
SCALE = 2
MODEL = "x2plus"
MODEL_PACKAGE = "RealESRGAN_x2plus_522_fp16.mlpackage"
DRIVER = Path(__file__).resolve().parent / "tools" / "esrgan_stream.py"
APP_ROOT = Path(__file__).resolve().parents[1]


def _short_edge(board: dict[str, Any]) -> int:
    from .assemble import frame_size
    w, h = frame_size((board.get("defaults") or {}).get("resolution"))
    return min(w, h)


def settings(board: dict[str, Any]) -> dict[str, Any] | None:
    """The upscale this board asks for, or None (off, or not a 768p board)."""
    raw = (board.get("assembly") or {}).get("upscale")
    if not isinstance(raw, dict):
        return None
    target = str(raw.get("target") or "off")
    if target not in TARGETS or _short_edge(board) < MIN_SHORT_EDGE:
        return None
    method = raw.get("method") if raw.get("method") in METHODS else "ai"
    label, short = TARGETS[target]
    return {"target": target, "short": short, "method": method, "label": label}


def ai(board: dict[str, Any]) -> bool:
    s = settings(board)
    return bool(s and s["method"] == "ai")


def version_name(s: dict[str, Any]) -> str:
    return f"final-{s['label']}-{s['method']}.mp4"


# --------------------------------------------------------------------------
# the upscaler on this machine
# --------------------------------------------------------------------------

def tool(ui_root: Path | None = None) -> dict[str, Any]:
    """Whether the upscaler is installed and can run."""
    home = (ui_root or APP_ROOT) / "vendor" / "upscaler"
    python = home / ".venv" / "bin" / "python"
    weights = home / "weights"
    info = {"ok": False, "python": str(python), "weights": str(weights), "message": ""}
    fix = "run setup/add.sh upscaler, then restart Storyboard"
    if not python.is_file():
        info["message"] = f"The AI upscaler is not installed: {fix}"
    elif not (weights / MODEL_PACKAGE).exists():
        info["message"] = f"The AI upscaler's model is missing: {fix}"
    elif not shutil.which("ffmpeg"):
        info["message"] = "ffmpeg is not on PATH"
    else:
        info["ok"] = True
        info["message"] = "Real-ESRGAN x2plus on CoreML"
    return info


# --------------------------------------------------------------------------
# 2x clips
# --------------------------------------------------------------------------

def upscaled_path(clip: Path) -> Path:
    return clip.with_name(f"{clip.stem}-x{SCALE}.mp4")


def _stamp(clip: Path) -> dict[str, Any]:
    st = clip.stat()
    # "prefilter" marks 2x clips made after the 16-px deblock was added
    # (tools/esrgan_stream.py), so older, blockier ones are redone.
    return {"source": clip.name, "size": st.st_size, "mtimeNs": st.st_mtime_ns, "model": MODEL,
            "prefilter": "deblock16-weak"}


def current(clip: Path) -> Path | None:
    """*clip*'s 2x version if it is up to date, else None."""
    out = upscaled_path(clip)
    side = out.with_suffix(".json")
    if not (out.is_file() and side.is_file()):
        return None
    try:
        if json.loads(side.read_text()) != _stamp(clip):
            return None
    except (OSError, ValueError):
        return None
    return out


def missing(board: dict[str, Any], project_dir: Path) -> list[tuple[int, Path]]:
    """(scene number, clip) for every rendered clip without a current 2x."""
    from .assemble import shot_clip
    out = []
    for i, shot in enumerate(board.get("shots") or [], 1):
        clip = shot_clip(project_dir / "shots" / f"{i:02d}", shot)
        if clip is not None and current(clip) is None:
            out.append((i, clip))
    return out


def upscale_clip(clip: Path, ui_root: Path | None = None,
                 on_progress: Callable[[int, int], None] | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 log: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """Write *clip*'s 2x version. Returns (ok, message)."""
    info = tool(ui_root)
    if not info["ok"]:
        return False, info["message"]
    out = upscaled_path(clip)
    tmp = out.with_name(out.stem + ".upscaling.mp4")
    stamp = _stamp(clip)
    started = time.time()
    proc = subprocess.Popen(
        [info["python"], str(DRIVER), str(clip), str(tmp), "--weights", info["weights"], "--model", MODEL],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    tail: list[str] = []
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.strip()
            if cancelled and cancelled():
                proc.terminate()
                break
            if line.startswith("frame "):
                done, _, total = line[6:].partition("/")
                if on_progress and done.isdigit():
                    on_progress(int(done), int(total) if total.isdigit() else 0)
                continue
            if line:
                tail = (tail + [line])[-8:]
                if log:
                    log(line)
        proc.wait(timeout=60)
    except Exception:  # noqa: BLE001 - the child must not outlive a failure
        proc.kill()
        tmp.unlink(missing_ok=True)
        raise
    finally:
        proc.stdout.close()  # type: ignore[union-attr]
    if cancelled and cancelled():
        tmp.unlink(missing_ok=True)
        return False, "stopped"
    if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1024:
        tmp.unlink(missing_ok=True)
        return False, "Real-ESRGAN failed: " + (" | ".join(tail[-3:]) or f"exit {proc.returncode}")
    tmp.replace(out)
    out.with_suffix(".json").write_text(json.dumps(stamp))
    return True, f"upscaled {clip.name} to {out.name} in {time.time() - started:.0f}s"


# --------------------------------------------------------------------------
# assembly
# --------------------------------------------------------------------------

def assembly_inputs(board: dict[str, Any], parts: list[tuple[str, Path | None]],
                    width: int, height: int) -> tuple[dict[str, str], int, int, str]:
    """How to join this board's cut: (inputs, width, height, problem).

    With the AI method each clip is read from its 2x version and the cut is
    joined at twice the frame size (then scaled to the target on export).
    *inputs* maps a clip's path to the file ffmpeg reads instead; trims,
    fades, muting and ducking stay keyed by the clip's own path. *problem*
    names the scenes still without a 2x version; nothing is joined then.
    """
    if not ai(board):
        return {}, width, height, ""
    inputs, lacking = {}, []
    for label, clip in parts:
        if clip is None:
            continue
        up = current(clip)
        if up is None:
            lacking.append(label.split(" ", 1)[0].lstrip("0") or label)
        else:
            inputs[str(clip)] = str(up)
    if lacking:
        return {}, width, height, (
            f"{len(lacking)} scene(s) not upscaled yet (scene {', '.join(lacking[:8])}"
            + ("…" if len(lacking) > 8 else "") + ")")
    return inputs, width * SCALE, height * SCALE, ""


def keep_version(final: Path, s: dict[str, Any] | None) -> Path | None:
    """Keep this cut as final-<size>-<method>.mp4 beside final.mp4, for
    comparing the methods. A hard link where possible: final.mp4 is replaced,
    not rewritten, by the next assembly, so the link keeps this version."""
    if not s or not final.is_file():
        return None
    version = final.with_name(version_name(s))
    version.unlink(missing_ok=True)
    try:
        os.link(final, version)
    except OSError:
        shutil.copy2(final, version)
    return version


def versions(project_dir: Path) -> list[dict[str, Any]]:
    """The kept final-<size>-<method>.mp4 files, newest first."""
    found = []
    for target, (label, _) in TARGETS.items():
        for method in METHODS:
            p = project_dir / version_name({"label": label, "method": method})
            if p.is_file():
                found.append({"file": p.name, "label": label, "method": method,
                              "methodLabel": METHODS[method], "builtAt": p.stat().st_mtime})
    return sorted(found, key=lambda v: v["builtAt"], reverse=True)


def final_extras(board: dict[str, Any], project_dir: Path, final_url: str) -> dict[str, Any]:
    """What the Final video panel shows about upscaling: the export size and
    the kept final-<size>-<method>.mp4 files (with URLs beside final_url)."""
    from .assemble import frame_size
    from .title_overlay import output_size
    out: dict[str, Any] = {}
    s = settings(board)
    if s:
        w, h = frame_size((board.get("defaults") or {}).get("resolution"))
        ew, eh = output_size(w, h, True, s["short"])
        out["exportSize"] = f"{ew}×{eh} ({s['label']}, {METHODS[s['method']].lower()})"
    base = final_url.split("?", 1)[0].rsplit("/", 1)[0]
    kept = versions(project_dir)
    if kept:
        out["versions"] = [{**v, "url": f"{base}/{v['file']}?t={int(v['builtAt'])}"} for v in kept]
    return out
