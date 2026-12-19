"""Upscaling a 768p board's video to 1080p, 2K or 4K.

Settings -> Frame size offers this once the frame size is the 768p canvas
(768 px on the short side, H3-Base's largest). The choice lives in
``board["assembly"]["upscale"]``::

    {"target": "off" | "1080" | "1440" | "2160", "method": "ai" | "seedvr2" | "resize",
     "rawBlend": 0-100}

Three methods, so they can be compared:

*   ``ai``: every scene's clip is upscaled 2x by Real-ESRGAN on CoreML, right
    after it renders (the Output panel's Upscaling tile), and the cut is then
    joined from those clips and scaled to the target. Re-rendering a scene
    upscales only that scene again; changing the target reuses every 2x clip.
*   ``seedvr2``: every scene's clip is upscaled straight to the target by
    SeedVR2-3B, a video model that looks at whole runs of frames at once, so
    detail holds still from frame to frame. Far slower (about 6 s a frame at
    2K) and memory-hungry, so it runs when the cut is assembled, not after
    each render, and stops at 2K: a 4K choice is made at 2K. The clip sits
    next to its source as ``<stem>-seedvr2-<short>.mp4``, with the same kind
    of sidecar. ``setup/install-seedvr2.sh`` installs it in vendor/seedvr2.
    ``rawBlend`` mixes that much (percent) of the scene's own render, resized
    with Lanczos, back into SeedVR2's clip, as ``<stem>-seedvr2-<short>-raw<N>.mp4``:
    SeedVR2-3B smooths skin and sharpens brows, lashes and lips until a face
    looks painted, and the mix calms that. A quick ffmpeg pass, so changing
    the amount needs no new upscale.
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
import math
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

TARGETS: dict[str, tuple[str, int]] = {
    "1080": ("1080p", 1080),
    "1440": ("2K", 1440),
    "2160": ("4K", 2160),
}
METHODS = {"ai": "AI upscale (Real-ESRGAN)", "seedvr2": "AI video upscale (SeedVR2)",
           "resize": "Simple resize"}
# Methods that make an upscaled copy of each scene's clip before the join.
PER_SCENE = ("ai", "seedvr2")
MIN_SHORT_EDGE = 768
#: How much of the resized raw render goes back into each SeedVR2 clip, in
#: percent, when a board hasn't chosen. GWEN Summer (2026-12-09): SeedVR2 left
#: her face "like too much matte make up"; Peter picked an even mix by eye
#: over 30% and none.
RAW_BLEND_DEFAULT = 50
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
    method = raw.get("method") if raw.get("method") in METHODS else default_method()
    if method == "seedvr2" and TARGETS[target][1] > SEEDVR2_MAX_SHORT:
        target = "1440"
    label, short = TARGETS[target]
    blend = _raw_blend(raw.get("rawBlend")) if method == "seedvr2" else 0
    return {"target": target, "short": short, "method": method, "label": label, "rawBlend": blend}


def _raw_blend(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return RAW_BLEND_DEFAULT
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError):
        return RAW_BLEND_DEFAULT


def default_method() -> str:
    """A board that hasn't picked a method gets SeedVR2 when it is installed
    (Peter prefers it by eye), otherwise Real-ESRGAN. The page stores the
    method once a target is chosen, so this never changes a saved board."""
    return "seedvr2" if seedvr2_tool()["ok"] else "ai"


def ai(board: dict[str, Any]) -> bool:
    """Real-ESRGAN: each scene is upscaled right after it renders."""
    s = settings(board)
    return bool(s and s["method"] == "ai")


def per_scene(board: dict[str, Any]) -> bool:
    """Each scene's clip needs an upscaled copy before the cut is joined."""
    s = settings(board)
    return bool(s and s["method"] in PER_SCENE)


def describe(s: dict[str, Any] | None) -> str:
    if s and s["method"] == "seedvr2":
        mix = f", {s['rawBlend']}% raw render mixed in" if s.get("rawBlend") else ""
        return f"to {s['short']}p (SeedVR2{mix})"
    return f"{SCALE}x (Real-ESRGAN)"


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


def tool_for(s: dict[str, Any] | None, ui_root: Path | None = None) -> dict[str, Any]:
    return seedvr2_tool(ui_root) if s and s["method"] == "seedvr2" else tool(ui_root)


# --------------------------------------------------------------------------
# 2x clips
# --------------------------------------------------------------------------

def _seedvr2(s: dict[str, Any] | None) -> bool:
    return bool(s and s["method"] == "seedvr2")


def upscaled_path(clip: Path, s: dict[str, Any] | None = None) -> Path:
    if _seedvr2(s):
        return clip.with_name(f"{clip.stem}-seedvr2-{s['short']}.mp4")  # type: ignore[index]
    return clip.with_name(f"{clip.stem}-x{SCALE}.mp4")


def _stamp(clip: Path, s: dict[str, Any] | None = None) -> dict[str, Any]:
    st = clip.stat()
    if _seedvr2(s):
        return {"source": clip.name, "size": st.st_size, "mtimeNs": st.st_mtime_ns,
                "model": SEEDVR2_MODEL, "short": s["short"]}  # type: ignore[index]
    # "prefilter" marks 2x clips made after the 16-px deblock was added
    # (tools/esrgan_stream.py), so older, blockier ones are redone.
    return {"source": clip.name, "size": st.st_size, "mtimeNs": st.st_mtime_ns, "model": MODEL,
            "prefilter": "deblock16-weak"}


def current(clip: Path, s: dict[str, Any] | None = None) -> Path | None:
    """*clip*'s upscaled version (2x, or SeedVR2's for *s*) if it is up to
    date, else None."""
    out = upscaled_path(clip, s)
    side = out.with_suffix(".json")
    if not (out.is_file() and side.is_file()):
        return None
    try:
        if json.loads(side.read_text()) != _stamp(clip, s):
            return None
    except (OSError, ValueError):
        return None
    return out


def blend_path(clip: Path, s: dict[str, Any]) -> Path:
    up = upscaled_path(clip, s)
    return up.with_name(f"{up.stem}-raw{s['rawBlend']}.mp4")


def _blend_stamp(clip: Path, up: Path, s: dict[str, Any]) -> dict[str, Any]:
    st = up.stat()
    return {**_stamp(clip, s), "upscaled": up.name, "upscaledSize": st.st_size,
            "upscaledMtimeNs": st.st_mtime_ns, "rawBlend": s["rawBlend"]}


def blend_current(clip: Path, s: dict[str, Any]) -> Path | None:
    """*clip*'s SeedVR2 clip with ``s["rawBlend"]`` percent of the raw render
    mixed in, if both it and the SeedVR2 clip under it are up to date."""
    up = current(clip, s)
    if up is None:
        return None
    out = blend_path(clip, s)
    side = out.with_suffix(".json")
    if not (out.is_file() and side.is_file()):
        return None
    try:
        if json.loads(side.read_text()) != _blend_stamp(clip, up, s):
            return None
    except (OSError, ValueError):
        return None
    return out


def _wants_blend(s: dict[str, Any] | None) -> bool:
    return bool(_seedvr2(s) and s.get("rawBlend"))  # type: ignore[union-attr]


def blend_missing(board: dict[str, Any], project_dir: Path) -> list[tuple[int, Path]]:
    """(scene number, clip) for every upscaled scene still without its mix of
    the raw render; empty unless this board asks for one."""
    from .assemble import shot_clip
    s = settings(board)
    if not _wants_blend(s):
        return []
    out = []
    for i, shot in enumerate(board.get("shots") or [], 1):
        clip = shot_clip(project_dir / "shots" / f"{i:02d}", shot)
        if clip is not None and current(clip, s) is not None and blend_current(clip, s) is None:
            out.append((i, clip))
    return out


def blend_clip(clip: Path, s: dict[str, Any]) -> tuple[bool, str]:
    """Write *clip*'s SeedVR2 clip with ``s["rawBlend"]`` percent of *clip*
    itself, resized to match with Lanczos, mixed in. Sound is SeedVR2's copy
    (the clip's own). Other mixes of the same clip are removed."""
    up = current(clip, s)
    if up is None:
        return False, f"{clip.name} has no SeedVR2 version yet"
    width, height, _, _ = _probe_video(up)
    share = s["rawBlend"] / 100
    out = blend_path(clip, s)
    tmp = out.with_name(out.stem + ".mixing.mp4")
    stamp = _blend_stamp(clip, up, s)
    graph = (f"[1:v]scale={width}:{height}:flags=lanczos,format=yuv420p[raw];"
             f"[0:v]format=yuv420p[up];[up][raw]blend=all_expr='A*{1 - share:.4f}+B*{share:.4f}'[v]")
    run = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(up), "-i", str(clip), "-filter_complex", graph,
         "-map", "[v]", "-map", "0:a?", "-c:a", "copy",
         "-c:v", "libx264", "-preset", "medium", "-crf", "14", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(tmp)], capture_output=True, text=True)
    if run.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1024:
        tmp.unlink(missing_ok=True)
        return False, "mixing the raw render failed: " + (run.stderr.strip()[-300:] or f"exit {run.returncode}")
    tmp.replace(out)
    out.with_suffix(".json").write_text(json.dumps(stamp))
    for old in up.parent.glob(f"{up.stem}-raw*.mp4"):
        if old != out and re.fullmatch(rf"{re.escape(up.stem)}-raw\d+\.mp4", old.name):
            old.unlink(missing_ok=True)
            old.with_suffix(".json").unlink(missing_ok=True)
    return True, f"mixed {s['rawBlend']}% of {clip.name} into {up.name}"


def missing(board: dict[str, Any], project_dir: Path) -> list[tuple[int, Path]]:
    """(scene number, clip) for every rendered clip without a current
    upscaled version for this board's method."""
    from .assemble import shot_clip
    s = settings(board)
    out = []
    for i, shot in enumerate(board.get("shots") or [], 1):
        clip = shot_clip(project_dir / "shots" / f"{i:02d}", shot)
        if clip is not None and current(clip, s) is None:
            out.append((i, clip))
    return out


def upscale_clip(clip: Path, ui_root: Path | None = None,
                 on_progress: Callable[[int, int], None] | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 log: Callable[[str], None] | None = None,
                 s: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Write *clip*'s upscaled version: 2x by Real-ESRGAN, or SeedVR2's when
    *s* (from settings()) asks for it. Returns (ok, message)."""
    if _seedvr2(s):
        return seedvr2_clip(clip, int(s["short"]), ui_root, on_progress, cancelled, log)  # type: ignore[index]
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
    joined at twice the frame size (then scaled to the target on export);
    with SeedVR2 each is read from its copy at the target's short side.
    *inputs* maps a clip's path to the file ffmpeg reads instead; trims,
    fades, muting and ducking stay keyed by the clip's own path. *problem*
    names the scenes still without a 2x version; nothing is joined then.
    """
    if not per_scene(board):
        return {}, width, height, ""
    s = settings(board)
    inputs, lacking, unmixed = {}, [], []
    for label, clip in parts:
        if clip is None:
            continue
        number = label.split(" ", 1)[0].lstrip("0") or label
        up = current(clip, s)
        if up is None:
            lacking.append(number)
        elif _wants_blend(s):
            mixed = blend_current(clip, s)
            if mixed is None:
                unmixed.append(number)
            else:
                inputs[str(clip)] = str(mixed)
        else:
            inputs[str(clip)] = str(up)
    if lacking:
        return {}, width, height, (
            f"{len(lacking)} scene(s) not upscaled yet (scene {', '.join(lacking[:8])}"
            + ("…" if len(lacking) > 8 else "") + ")")
    if unmixed:
        return {}, width, height, (
            f"{len(unmixed)} scene(s) without the raw render mixed in yet (scene {', '.join(unmixed[:8])}"
            + ("…" if len(unmixed) > 8 else "") + ")")
    if _seedvr2(s):
        return (inputs, *seedvr2_size(width, height, int(s["short"])), "")  # type: ignore[index]
    return inputs, width * SCALE, height * SCALE, ""


def keep_version(final: Path, s: dict[str, Any] | None,
                 record: dict[str, Any] | None = None) -> Path | None:
    """Keep this cut as final-<size>-<method>.mp4 beside final.mp4, for
    comparing the methods. A hard link where possible: final.mp4 is replaced,
    not rewritten, by the next assembly, so the link keeps this version.

    *record* (the cut's fingerprint without the upscale setting, and the clips
    it was joined from) goes beside it as final-<size>-<method>.json, so the
    Final panel can say when the board has moved on since this version was
    kept (see ``assemble.version_stale_reasons``)."""
    if not s or not final.is_file():
        return None
    version = final.with_name(version_name(s))
    side = version.with_suffix(".json")
    side.unlink(missing_ok=True)
    version.unlink(missing_ok=True)
    try:
        os.link(final, version)
    except OSError:
        shutil.copy2(final, version)
    if record is not None:
        side.write_text(json.dumps({**record, "rawBlend": s.get("rawBlend", 0)}, indent=1))
    return version


def version_record(version: Path) -> dict[str, Any] | None:
    """What *version* was kept from (see ``keep_version``), or None for one
    kept before these records were written."""
    try:
        record = json.loads(version.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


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
        mix = f", {s['rawBlend']}% raw render mixed in" if _wants_blend(s) else ""
        out["exportSize"] = f"{ew}×{eh} ({s['label']}, {METHODS[s['method']].lower()}{mix})"
    base = final_url.split("?", 1)[0].rsplit("/", 1)[0]
    kept = versions(project_dir)
    if kept:
        out["versions"] = [{**v, "url": f"{base}/{v['file']}?t={int(v['builtAt'])}"} for v in kept]
    return out


# --------------------------------------------------------------------------
# SeedVR2
# --------------------------------------------------------------------------
#
# numz/ComfyUI-SeedVR2_VideoUpscaler's command-line runner, on PyTorch MPS.
# Settings as tested on Swipe and Scroll (2026-12-06) and chosen by eye over
# a plain resize: 3B fp16, tiled VAE (untiled fails on MPS), the whole clip
# in one batch when memory allows, else equal batches overlapping by 3
# frames. Peak memory at 2520x1440, measured: 52 GiB for 33 frames,
# 80 GiB for 73, 109 GiB for 125; about 39 GiB plus 0.56 GiB a frame.

SEEDVR2_HOME = APP_ROOT / "vendor" / "seedvr2"
SEEDVR2_DIT = "seedvr2_ema_3b_fp16.safetensors"
SEEDVR2_VAE = "ema_vae_fp16.safetensors"
SEEDVR2_MODEL = "seedvr2-3b-fp16"
SEEDVR2_MAX_SHORT = 1440
SEEDVR2_MAX_BATCH = 125
SEEDVR2_MIN_BATCH = 21
SEEDVR2_OVERLAP = 3
# Headroom left for macOS and other apps; 4 GiB was too little (2026-12-06:
# a 73-frame batch beside a 26 GB ACE-Step process swapped 34 GB, 6x slower).
SEEDVR2_SPARE_GIB = 12.0
# Share of the run each phase takes (VAE encode, DiT, VAE decode, post).
_PHASE_WEIGHT = {1: 0.30, 2: 0.15, 3: 0.52, 4: 0.03}


def seedvr2_tool(ui_root: Path | None = None) -> dict[str, Any]:
    """Whether SeedVR2 is installed and can run."""
    home = (ui_root or APP_ROOT) / "vendor" / "seedvr2"
    python = home / ".venv" / "bin" / "python"
    runner = home / "repo" / "inference_cli.py"
    models = home / "models" / "SEEDVR2"
    info = {"ok": False, "python": str(python), "runner": str(runner), "models": str(models), "message": ""}
    fix = "run setup/add.sh seedvr2, then restart Storyboard"
    if not (python.is_file() and runner.is_file()):
        info["message"] = f"SeedVR2 is not installed: {fix}"
    elif not all((models / f).is_file() for f in (SEEDVR2_DIT, SEEDVR2_VAE)):
        info["message"] = f"SeedVR2's model is missing: {fix}"
    elif not shutil.which("ffmpeg"):
        info["message"] = "ffmpeg is not on PATH"
    else:
        info["ok"] = True
        info["message"] = "SeedVR2-3B on PyTorch MPS"
    return info


def seedvr2_size(width: int, height: int, short: int) -> tuple[int, int]:
    """SeedVR2's frame for a *width* x *height* clip at *short* px on its
    short side (each edge rounded to even): 1344x768 at 1440 is 2520x1440."""
    f = short / min(width, height)
    return round(width * f / 2) * 2, round(height * f / 2) * 2


def seedvr2_peak_gib(batch: int, short: int = 1440) -> float:
    return 39.0 + 0.56 * batch * (short / 1440) ** 2


def _up4(n: int) -> int:
    """The smallest batch size SeedVR2 accepts (4k+1) holding *n* frames."""
    return (max(n, 1) + 2) // 4 * 4 + 1


def _down4(n: int) -> int:
    return max(n - 1, 0) // 4 * 4 + 1


def seedvr2_max_batch(free_gib: float, short: int = 1440) -> int:
    """The largest batch that fits in *free_gib* of memory (4k+1, capped)."""
    room = (free_gib - SEEDVR2_SPARE_GIB - 39.0) / (0.56 * (short / 1440) ** 2)
    return min(SEEDVR2_MAX_BATCH, _down4(int(room))) if room >= 1 else 0


def seedvr2_batches(frames: int, max_batch: int, overlap: int = SEEDVR2_OVERLAP) -> tuple[int, int]:
    """(batch size, overlap) for a *frames*-long clip: one batch if it fits,
    else the fewest equal batches that do, overlapping by *overlap* frames."""
    max_batch = _down4(max_batch)
    if frames <= max_batch:
        return _up4(frames), 0
    k = 2
    while True:
        size = _up4(math.ceil((frames + (k - 1) * overlap) / k))
        if size <= max_batch:
            return size, overlap
        k += 1


def free_memory_gib() -> float:
    """Memory SeedVR2 can take without swapping: everything except wired
    memory, other processes' anonymous memory and the compressor. File
    cache is dropped cheaply; idle apps' inactive memory is not (it has to
    be swapped out), so free + inactive, which SeedVR2's own "MPS memory
    free" line reports, overstates it."""
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return 0.0
    page = int((re.search(r"page size of (\d+)", out) or [0, 16384])[1])
    def count(label: str) -> int:
        m = re.search(rf"{label}:\s+(\d+)", out)
        return int(m.group(1)) if m else 0
    try:
        total = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                                   text=True, timeout=10).stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0.0
    held = count("Pages wired down") + count("Anonymous pages") + count("Pages occupied by compressor")
    return max(0, total - held * page) / 2 ** 30


def _probe_video(clip: Path) -> tuple[int, int, str, int]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                          "-show_entries", "stream=width,height,r_frame_rate,nb_read_packets",
                          "-of", "json", str(clip)], capture_output=True, text=True, check=True).stdout
    v = json.loads(out)["streams"][0]
    return int(v["width"]), int(v["height"]), str(v["r_frame_rate"]), int(v["nb_read_packets"])


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PHASE = re.compile(r"Phase (\d): ")
_BATCH = re.compile(r"(Encoding|Upscaling|Decoding|Post-processing) batch (\d+)/(\d+)")
_KEEP = re.compile(r"Phase \d|batch \d+/\d+|Input:|Batch size|rror|Traceback|Exception|out of memory|Killed", re.I)


def seedvr2_clip(clip: Path, short: int, ui_root: Path | None = None,
                 on_progress: Callable[[int, int], None] | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 log: Callable[[str], None] | None = None,
                 free_gib: float | None = None, batch_cap: int | None = None) -> tuple[bool, str]:
    """Write *clip*'s SeedVR2 version at *short* px on its short side, with
    the clip's own sound copied across. Returns (ok, message).

    The batch is sized to the memory free now (*free_gib* overrides the
    reading; *batch_cap* caps the batch, for tests)."""
    info = seedvr2_tool(ui_root)
    if not info["ok"]:
        return False, info["message"]
    s = {"method": "seedvr2", "short": short}
    try:
        _w, _h, fps, frames = _probe_video(clip)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as exc:
        return False, f"could not read {clip.name}: {exc}"
    free = free_memory_gib() if free_gib is None else free_gib
    max_batch = seedvr2_max_batch(free, short)
    if max_batch < SEEDVR2_MIN_BATCH:
        need = seedvr2_peak_gib(SEEDVR2_MIN_BATCH, short) + SEEDVR2_SPARE_GIB
        return False, (f"not enough free memory for SeedVR2: {free:.0f} GB free, it needs about "
                       f"{need:.0f} GB. Quit other large apps (image or video models) and assemble again.")
    batch, overlap = seedvr2_batches(frames, min(max_batch, batch_cap or max_batch))
    out = upscaled_path(clip, s)
    tmp = out.with_name(out.stem + ".upscaling.mp4")
    work = Path(tempfile.mkdtemp(prefix=".seedvr2-", dir=clip.parent))
    started = time.time()
    if log:
        log(f"SeedVR2: {frames} frames, batch {batch}" + (f" with {overlap}-frame overlap" if overlap else "")
            + f" (about {seedvr2_peak_gib(batch, short):.0f} GB at peak, {free:.0f} GB free)")
    argv = [info["python"], info["runner"], str(clip),
            "--output", str(work / "frames"), "--output_format", "png",
            "--model_dir", info["models"], "--dit_model", SEEDVR2_DIT,
            "--resolution", str(short), "--batch_size", str(batch), "--uniform_batch_size",
            "--temporal_overlap", str(overlap), "--seed", "42",
            "--vae_encode_tiled", "--vae_decode_tiled"]
    env = {**os.environ, "PYTORCH_ENABLE_MPS_FALLBACK": "1", "PYTHONUNBUFFERED": "1", "HF_HUB_OFFLINE": "1"}
    tail: list[str] = []
    stopped = False
    try:
        proc = subprocess.Popen(argv, cwd=str(Path(info["runner"]).parents[1]),
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1, errors="replace")
        lines: queue.Queue = queue.Queue()

        def pump() -> None:
            for raw in proc.stdout:  # type: ignore[union-attr]
                lines.put(raw)
            lines.put(None)

        threading.Thread(target=pump, daemon=True).start()
        phase, done_before = 0, 0.0
        while True:
            if cancelled and cancelled():
                stopped = True
                proc.terminate()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            try:
                raw = lines.get(timeout=1.0)
            except queue.Empty:
                continue
            if raw is None:
                break
            line = _ANSI.sub("", raw).strip()
            if not line:
                continue
            m = _PHASE.search(line)
            if m:
                new = int(m.group(1))
                done_before = sum(w for p, w in _PHASE_WEIGHT.items() if p < new)
                phase = new
            m = _BATCH.search(line)
            if m and phase in _PHASE_WEIGHT and on_progress:
                i, k = int(m.group(2)), int(m.group(3))
                frac = done_before + _PHASE_WEIGHT[phase] * (i - 1) / max(k, 1)
                on_progress(min(frames - 1, round(frac * frames)), frames)
            if _KEEP.search(line):
                tail = (tail + [line])[-8:]
                if log:
                    log(line)
        proc.wait(timeout=60)
        if stopped:
            return False, "stopped"
        pngs = sorted((work / "frames").rglob("*.png"))
        if proc.returncode != 0 or not pngs:
            return False, "SeedVR2 failed: " + (" | ".join(tail[-3:]) or f"exit {proc.returncode}")
        if len(pngs) != frames:
            return False, f"SeedVR2 returned {len(pngs)} frames for a {frames}-frame clip"
        seq = work / "seq"
        seq.mkdir()
        for n, p in enumerate(pngs):
            p.rename(seq / f"{n:06d}.png")
        enc = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-framerate", fps, "-i", str(seq / "%06d.png"),
             "-i", str(clip), "-map", "0:v:0", "-map", "1:a?", "-c:a", "copy",
             "-c:v", "libx264", "-preset", "medium", "-crf", "14", "-pix_fmt", "yuv420p",
             "-movflags", "+faststart", str(tmp)], capture_output=True, text=True)
        if enc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1024:
            tmp.unlink(missing_ok=True)
            return False, "encoding SeedVR2's frames failed: " + (enc.stderr.strip().splitlines() or ["?"])[-1]
        tmp.replace(out)
        out.with_suffix(".json").write_text(json.dumps(_stamp(clip, s)))
        if on_progress:
            on_progress(frames, frames)
        return True, f"upscaled {clip.name} to {out.name} by SeedVR2 in {time.time() - started:.0f}s"
    except Exception:  # noqa: BLE001 - the child must not outlive a failure
        try:
            proc.kill()  # type: ignore[possibly-undefined]
        except Exception:  # noqa: BLE001
            pass
        tmp.unlink(missing_ok=True)
        raise
    finally:
        try:
            proc.stdout.close()  # type: ignore[possibly-undefined,union-attr]
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(work, ignore_errors=True)
