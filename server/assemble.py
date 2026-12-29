"""Concatenate the shots into one video.

The last step of a storyboard, and the one that was missing: a board could
render every shot and still leave the user with a folder of clips to join by
hand. This is the `ffmpeg` concat pass the design notes always intended, run
at the end of a full batch and available on its own from the UI.

Two decisions worth stating, because both are ways this could quietly produce
the wrong file:

*   **The dubbed clip wins, but only while it is current.** ``clip-dubbed.mp4``
    is built *from* ``clip.mp4``, so a re-render leaves it describing a video
    that no longer exists. Older than the clip means stale, and then the clip
    itself is the honest choice — a final cut missing a spoken line is a
    smaller lie than one showing the previous take.
*   **A gap is reported, never papered over.** A board with an unrendered shot
    still assembles, because seeing the cut you have is useful, but the result
    names the shots it had to leave out and the caller is expected to say so.

Everything is re-encoded rather than stream-copied. The inputs are not
uniform — a dubbed clip carries AAC audio, an undubbed one whatever the model
wrote, and a still-image model produces no audio track at all — and concat
with ``-c copy`` on mismatched streams produces a file that plays for exactly
as long as the first clip.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from array import array
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import floating_pip, green_key, overlay_fit, song_sync, title_overlay, video_filters

FINAL_NAME = "final.mp4"

# Fixed by the models the backends offer, and stated as such in the UI.
FPS = 24
SAMPLE_RATE = 48000
AUDIO_BITRATE = "320k"


@dataclass
class AssemblyResult:
    ok: bool = False
    path: Path | None = None
    # (shot label, file used) in cut order
    parts: list[tuple[str, str]] = field(default_factory=list)
    # shot labels with no usable clip, in board order
    missing: list[str] = field(default_factory=list)
    seconds: float = 0.0
    settings_fingerprint: str = ""
    error: str = ""
    log: list[str] = field(default_factory=list)
    youtube_path: Path | None = None
    youtube_error: str = ""

    @property
    def partial(self) -> bool:
        return bool(self.missing)

    def to_json(self, url: str = "") -> dict[str, Any]:
        return {
            "url": url,
            "builtAt": time.time(),
            "parts": [{"shot": label, "file": name} for label, name in self.parts],
            "missing": list(self.missing),
            "seconds": round(self.seconds, 2),
            "partial": self.partial,
            "settingsFingerprint": self.settings_fingerprint,
            **({"youtubeUrl": f"{url.rsplit('/', 1)[0]}/{self.youtube_path.name}"
                              f"?t={self.youtube_path.stat().st_mtime_ns}"} if url and self.youtube_path else {}),
            **({"youtubeError": self.youtube_error} if self.youtube_error else {}),
        }

    def final_record(self, board: dict, url: str) -> dict:
        """Freeze sharing details from the board used to build this cut."""
        from .hardware import describe_hardware
        record = self.to_json(url)
        record["sharingSummary"] = sharing_summary(board, record, describe_hardware())
        return record


def _sharing_duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds + 0.5), 60)
    if not minutes:
        return f"{seconds}s"
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s"
    return f"{minutes // 60}h {minutes % 60:02d}m"


def sharing_summary(board: dict, record: dict, hardware: dict) -> str:
    """Portable plain text for Final Video → Details. No paths or machine IDs."""
    def unique(values):
        return " / ".join(dict.fromkeys(values)) or "—"

    machine = [
        hardware.get("chip"),
        *(f"{hardware[k]}{suffix}" for k, suffix in (
            ("gpuCores", "-core GPU"), ("cpuCores", "-core CPU"), ("memoryGB", " GB RAM")
        ) if hardware.get(k)),
        f"macOS {hardware['osVersion']}" if hardware.get("osVersion") else "",
    ]
    hw = " · ".join(filter(None, machine)) or hardware.get("summary") or "unknown"
    defaults = board.get("defaults") or {}
    width, height = frame_size(defaults.get("resolution"))
    models, sizes, steps = [], [], []
    total, unknown = 0, 0
    # Both assembly paths number the labels by board position, including gaps.
    shots = board.get("shots") or []
    parts = record.get("parts") or []
    for part in parts:
        number = str(part.get("shot") or "").partition(" ")[0]
        if not number.isdecimal() or not 1 <= int(number) <= len(shots):
            unknown += 1
            continue
        shot = shots[int(number) - 1]
        done = shot.get("renderedWith") or {}
        model = done.get("model") or shot.get("model") or defaults.get("model") or "unknown"
        model = {"ref2va": "MiniMax H3 · Ref2VA", "fl2va": "MiniMax H3 · FL2VA"}.get(model, model)
        engine = done.get("engine")
        if engine:
            model += " · " + {"h3c": "h3.c, BF16", "vpipe": "vpipe, 8-bit"}.get(engine, engine)
        models.append(model + (" · Turbo LoRA" if done.get("turbo") else ""))
        size = f"{done.get('width') or width}×{done.get('height') or height}"
        sizes.append(size + (" (draft)" if shot.get("renderedAs") == "draft" else ""))
        steps.append(str(done.get("steps") or shot.get("steps") or "unknown"))
        if shot.get("runtimeSeconds"):
            total += shot["runtimeSeconds"]
        else:
            unknown += 1
    seconds = record.get("seconds") or 0
    runtime = _sharing_duration(total) if total else "unknown"
    if total and unknown:
        runtime += f" ({unknown} clip{'s' if unknown != 1 else ''} missing timing)"
    return "\n".join([
        f"Storyboard: {board.get('name') or 'Untitled'}", f"Hardware: {hw}",
        f"Model: {unique(models)}", f"Resolution: {unique(sizes)}",
        f"Clips: {len(parts)}", f"Frames: {int(seconds * FPS + 0.5)} @ {FPS}fps",
        f"Duration: {seconds:.1f}s" + (f" ({_sharing_duration(seconds)})" if seconds >= 60 else ""),
        f"Diffusion steps per clip: {unique(steps)}", f"Total render time: {runtime}",
    ])


def shot_clip(shot_dir: Path, shot: dict[str, Any] | None = None) -> Path | None:
    """The clip to put in the cut for this shot, or None if there isn't one."""
    clip = shot_dir / "clip.mp4"
    if not (clip.exists() and clip.stat().st_size > 1024):
        return None
    if shot and shot.get("renderedDialogueSource") == "native":
        return clip
    dubbed = shot_dir / "clip-dubbed.mp4"
    if (
        dubbed.exists()
        and dubbed.stat().st_size > 1024
        and dubbed.stat().st_mtime >= clip.stat().st_mtime
    ):
        if shot is not None:
            line = (shot.get("dialogue") or "").strip()
            spoken = (shot.get("dialogueSpokenText") or "").strip()
            style = (shot.get("dialogueStyle") or "").strip()
            spoken_style = (shot.get("dialogueSpokenStyle") or "").strip()
            if line and spoken and (spoken != line or spoken_style != style):
                return clip
        return dubbed
    return clip


def frame_size(res: str | None) -> tuple[int, int]:
    """Frame size from a ``"WxH"`` project setting, with the usual default.

    The cut has to be one geometry, and this is the one the board asked for —
    not whichever clip happens to be first, which in draft mode is smaller.
    """
    try:
        w, h = str(res or "").lower().split("x")
        return max(16, int(w)), max(16, int(h))
    except (ValueError, AttributeError):
        return 960, 544


@lru_cache(maxsize=None)
def aac_encoder(ffmpeg: str) -> str:
    """Apple's AAC encoder where this ffmpeg has it (macOS): closer to the
    source than ffmpeg's own, which every other system falls back to."""
    try:
        listed = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                                capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return "aac"
    return "aac_at" if " aac_at " in listed else "aac"


def final_path(project_dir: Path) -> Path:
    return project_dir / FINAL_NAME


def final_stale_reason(board: dict[str, Any], project_dir: Path, data_dir: Path | None = None) -> str:
    """Why the assembled cut no longer matches the shots on disk.

    Empty when it is current, or when there is nothing to compare against
    because no cut has been built. The comparison is by modification time
    against the clips the recorded cut was made from, which is the only thing
    that actually decides whether the file is out of date.
    """
    record = board.get("finalVideo") or {}
    out = final_path(project_dir)
    if not record or not out.exists():
        return "not built yet" if _any_clip(board, project_dir) else ""

    try:
        picture_filter = video_filters.resolve((board.get("assembly") or {}).get("pictureFilter"),
                                               data_dir or project_dir.parent)
    except ValueError as exc:
        return str(exc)
    if record.get("settingsFingerprint", assembly_fingerprint({})) != assembly_fingerprint(board, picture_filter):
        return "cut settings, trims or soundtrack changed"
    from .upscale import missing as upscale_missing, per_scene as upscale_per_scene
    if upscale_per_scene(board):
        lacking = upscale_missing(board, project_dir)
        if lacking:
            return f"{len(lacking)} scene(s) not AI-upscaled yet"
    return _clips_stale_reason(board, project_dir, out.stat().st_mtime, record.get("parts") or [])


def version_fingerprint(board: dict[str, Any], picture_filter: str = "") -> str:
    """The cut's fingerprint without its upscale setting, for a kept
    final-<size>-<method>.mp4: turning the upscale off, or choosing another
    size, says nothing about whether a version already kept is out of date."""
    assembly = {k: v for k, v in (board.get("assembly") or {}).items() if k != "upscale"}
    return assembly_fingerprint({**board, "assembly": assembly}, picture_filter)


def version_stale_reasons(board: dict[str, Any], project_dir: Path,
                          data_dir: Path | None = None) -> dict[str, str]:
    """Why each kept final-<size>-<method>.mp4 no longer matches the board,
    by file name; a version that is current is left out.

    Each version is checked against the record written beside it when it was
    kept (see ``upscale.keep_version``). One kept before those records
    existed is judged as the main cut when it is still the same file, and is
    otherwise reported as older than the current cut: its settings are
    unknown, and that is how fades added since went unnoticed (2026-12-20).
    """
    from . import upscale
    out: dict[str, str] = {}
    kept = upscale.versions(project_dir)
    if not kept:
        return out
    try:
        picture_filter = video_filters.resolve((board.get("assembly") or {}).get("pictureFilter"),
                                               data_dir or project_dir.parent)
    except ValueError as exc:
        return {v["file"]: str(exc) for v in kept}
    now = version_fingerprint(board, picture_filter)
    wanted = upscale.settings(board)
    final = final_path(project_dir)
    for v in kept:
        path = project_dir / v["file"]
        record = upscale.version_record(path)
        if record is None:
            same = final.is_file() and os.path.samefile(path, final)
            reason = (final_stale_reason(board, project_dir, data_dir) if same
                      else "built before the current cut, with settings that were not recorded")
        elif record.get("fingerprint") != now:
            reason = "cut settings, trims or soundtrack changed"
        elif (wanted and upscale.version_name(wanted) == v["file"]
              and record.get("rawBlend", 0) != wanted["rawBlend"]):
            reason = f"raw render mix changed from {record.get('rawBlend', 0)}% to {wanted['rawBlend']}%"
        else:
            reason = _clips_stale_reason(board, project_dir, path.stat().st_mtime, record.get("parts") or [])
        if reason:
            out[v["file"]] = reason
    return out


def _clips_stale_reason(board: dict[str, Any], project_dir: Path, built: float,
                        recorded: list[dict[str, Any]]) -> str:
    """Why a cut built at *built* from the *recorded* clips no longer matches
    the clips on disk: a re-render, a dialogue mix, or another clip choice."""
    for i, shot in enumerate(board.get("shots") or []):
        if shot.get("dubUrl") and shot.get("renderedDialogueSource") != "native" and shot.get("dubAppliedMode") != shot.get("dubMode", "mix"):
            return "dialogue mix settings need to be applied again"
        clip = shot_clip(project_dir / "shots" / f"{i + 1:02d}", shot)
        if clip is None:
            continue
        if clip.stat().st_mtime > built:
            return "a shot has been re-rendered since this was assembled"

    current = [
        clip
        for i, shot in enumerate(board.get("shots") or [])
        if (
            clip := shot_clip(project_dir / "shots" / f"{i + 1:02d}", shot)
        ) is not None
    ]
    if len(current) != len(recorded):
        return f"assembled from {len(recorded)} clip(s); {len(current)} are available now"
    for clip, part in zip(current, recorded):
        old = (part or {}).get("file") or ""
        if old and old != clip.name:
            return f"assembled with {old}; {clip.name} is available now"
    return ""


def unmixed_dialogue(board: dict[str, Any], project_dir: Path) -> dict[str, str]:
    """Shots whose spoken line exists but is not on the clip going in the cut.

    A line is normally spoken *before* the shot is rendered — that is the point
    of keeping synthesis out of the render path — and at that moment there is
    no video to mux into. A render finishing later now lays the take down (see
    ``Orchestrator._relay_speech``), but a clip rendered before that existed
    has a ``dialogue.wav`` beside it and silence in it, and the cut would go
    out without the line. If the selected clip already has audio, do not guess:
    without recognition we cannot prove the line is absent.
    """
    out: dict[str, str] = {}
    for i, shot in enumerate(board.get("shots") or []):
        line = (shot.get("dialogue") or "").strip()
        if not line:
            continue
        shot_dir = project_dir / "shots" / f"{i + 1:02d}"
        speech = shot_dir / "dialogue.wav"
        clip = shot_dir / "clip.mp4"
        if not (speech.exists() and clip.exists()):
            continue
        if shot_clip(shot_dir, shot) != clip:
            continue    # the dubbed clip is current, so the line is in the cut
        if _has_audio(clip):
            continue
        spoken = (shot.get("dialogueSpokenText") or "").strip()
        style = (shot.get("dialogueStyle") or "").strip()
        spoken_style = (shot.get("dialogueSpokenStyle") or "").strip()
        if spoken and spoken != line:
            out[shot["id"]] = "the line was edited after it was last spoken — generate it again"
        elif spoken_style != style:
            out[shot["id"]] = "the voice direction changed after it was last spoken — generate it again"
        else:
            out[shot["id"]] = (
                "spoken, but not mixed onto the clip — press “Generate” "
                "to lay it down"
            )
    return out


def _any_clip(board: dict[str, Any], project_dir: Path) -> bool:
    return any(
        shot_clip(project_dir / "shots" / f"{i + 1:02d}") is not None
        for i in range(len(board.get("shots") or []))
    )


def assembly_fingerprint(board: dict, picture_filter: str = "") -> str:
    settings = board.get("assembly") or {}
    trims = [[s.get("id"), s.get("trimIn", 0), s.get("trimOut", 0)]
             for s in board.get("shots", []) if s.get("trimIn") or s.get("trimOut")]
    payload: list[Any] = [settings, trims]
    if picture_filter:
        payload.append({"pictureFilter": picture_filter})
    if settings.get('lockSourceTiming') or settings.get('sourceAudioExact'):
        from .video_recreation import enabled
        payload.append({'videoRecreation':enabled(board)})
    # Appended only when a shot is muted, so older cuts keep their fingerprint.
    muted = [s.get("id") for s in board.get("shots", []) if s.get("muteAudio")]
    if muted:
        payload.append({"muted": muted})
    # Per-shot fades and crossfades, appended only when a shot uses one, so
    # cuts without any keep their fingerprint.
    fades = [[s.get("id"), s.get("fadeInSeconds", 0), s.get("fadeOutSeconds", 0),
              s.get("crossfadeSeconds", 0)]
             for s in board.get("shots", [])
             if s.get("fadeInSeconds") or s.get("fadeOutSeconds") or s.get("crossfadeSeconds")]
    if fades:
        payload.append({"fades": fades})
    picture_only = [s.get("id") for s in board.get("shots", [])
                    if s.get("pictureOnlyFade") is True
                    and (s.get("fadeInSeconds") or s.get("fadeOutSeconds"))]
    if picture_only:
        payload.append({"pictureOnlyFades": picture_only})
    # A crossfade used to pull its shot earlier and shorten the cut; a cut
    # joined that way is out of date now that it leaves the timing alone.
    if any(f[3] for f in fades):
        payload.append({"crossfade": "over-the-incoming-shot-with-available-tail"})
    # Sound effects laid over the cut, appended only when a shot has one, so
    # cuts without any keep their fingerprint.
    effects = [[s.get("id"), [[e.get("path"), e.get("at", 0), e.get("volume", 1)]
                              for e in s["soundEffects"] if isinstance(e, dict)]]
               for s in board.get("shots", []) if s.get("soundEffects")]
    if effects:
        payload.append({"soundEffects": effects})
    # Chained scenes colour-matched at the join (colour_match.py), appended
    # only when a board has one, so other cuts keep their fingerprint.
    chained = chained_to_previous(board)
    if chained:
        payload.append({"colourMatch": chained})
    # Green-screen cuts made before the key matched its preview are out of date.
    overlay = settings.get("globalOverlay")
    # So are overlay cuts from when the overlay was stretched to the frame.
    if overlay:
        payload.append({"overlayFit": "whole"})
    if isinstance(overlay, dict) and overlay.get("mode") == "green":
        payload.append({"greenKey": "green-excess"})
    # Only boards that have opened the Soundtrack settings carry the key, so
    # every cut assembled before it existed keeps its fingerprint.
    if "soundtrack" in board:
        payload.append([board.get("soundtrack"),
                        (board.get("soundtrackRender") or {}).get("key")])
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def chained_to_previous(board: dict) -> list[str]:
    """Ids of the scenes whose start frame chains from the scene just before
    them, the joins the cut colour-matches (see colour_match.py)."""
    shots = board.get("shots") or []
    out = []
    for before, shot in zip(shots, shots[1:]):
        ref = shot.get("startRef")
        if isinstance(ref, dict) and ref.get("kind") == "chain" and ref.get("from") == before.get("id"):
            out.append(shot.get("id"))
    return out


def colour_matched_clips(board: dict, project_dir: Path) -> list[str]:
    """The clips of those scenes, when the scene before has a clip too."""
    chained = set(chained_to_previous(board))
    out = []
    clips = [shot_clip(project_dir / "shots" / f"{i:02d}", shot)
             for i, shot in enumerate(board.get("shots") or [], 1)]
    for i, shot in enumerate(board.get("shots") or []):
        if i and shot.get("id") in chained and clips[i] and clips[i - 1]:
            out.append(str(clips[i]))
    return out


def board_parts(board: dict, project_dir: Path) -> list[tuple[str, Path | None]]:
    """(label, clip or None) for every shot, in cut order."""
    parts = []
    for i, shot in enumerate(board.get("shots") or []):
        label = shot.get("title") or f"shot {i + 1}"
        parts.append((f"{i + 1:02d} {label}",
                      shot_clip(project_dir / "shots" / f"{i + 1:02d}", shot)))
    return parts


def clip_trims(board: dict, project_dir: Path) -> dict[str, list[float]]:
    trims = {}
    for i, shot in enumerate(board.get("shots", []), 1):
        clip = shot_clip(project_dir / "shots" / f"{i:02d}", shot)
        if clip:
            trims[str(clip)] = [shot.get("trimIn", 0), shot.get("trimOut", 0)]
    return trims


def clip_fades(board: dict, project_dir: Path) -> dict[str, list[float]]:
    """Each clip's [fade in from black, fade out to black, crossfade from the
    previous clip], in seconds — all set per shot, in its Trim panel."""
    fades = {}
    for i, shot in enumerate(board.get("shots", []), 1):
        clip = shot_clip(project_dir / "shots" / f"{i:02d}", shot)
        if clip:
            fades[str(clip)] = [shot.get("fadeInSeconds", 0), shot.get("fadeOutSeconds", 0),
                                shot.get("crossfadeSeconds", 0)]
    return fades


def muted_clips(board: dict, project_dir: Path) -> list[str]:
    """Clips whose own audio is left out of the cut — a title card or any shot
    where H3's generated sound is unwanted. The soundtrack still plays under it."""
    muted = []
    for i, shot in enumerate(board.get("shots", []), 1):
        if not shot.get("muteAudio"):
            continue
        clip = shot_clip(project_dir / "shots" / f"{i:02d}", shot)
        if clip:
            muted.append(str(clip))
    return muted


def native_speech_clips(board: dict, project_dir: Path) -> list[str]:
    """Clips where H3 spoke the scene's line itself. Only these are checked for
    stray sounds (see stray_sounds)."""
    spoken = []
    for i, shot in enumerate(board.get("shots", []), 1):
        if not str(shot.get("dialogue") or "").strip() or shot.get("renderedDialogueSource") != "native":
            continue
        clip = shot_clip(project_dir / "shots" / f"{i:02d}", shot)
        if clip:
            spoken.append(str(clip))
    return spoken


# A stray sound is within BURST_LIMIT of the clip's start or end, with at least
# BURST_GAP of digital silence between it and the line. Room tone never drops
# that low. At the end it is also still sounding when the clip stops: a last
# word or breath that dies away belongs to the line.
BURST_LIMIT = 0.36
BURST_GAP = 0.08
BURST_SILENCE_DB = -65.0
BURST_CUT_OFF_DB = -45.0


def stray_sounds(clip: Path) -> tuple[float, float | None]:
    """Where the stray sounds in a clip H3 spoke stop and start again, in
    seconds: (end of the opening one or 0, start of the closing one or None).

    H3 often opens a scene with a fraction of a second of voice-like noise,
    then complete silence, then the line; and often starts another sound just
    as the clip runs out. Speech that starts straight away, and clips with any
    background sound, have no such silence and are left alone; an opening one
    over background sound is opening_voice.clean's to find.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return 0.0, None
    rate, step = 16000, 160   # 10 ms at a time
    try:
        raw = subprocess.run(
            [ffmpeg, "-v", "error", "-i", str(clip), "-vn",
             "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
            capture_output=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return 0.0, None
    samples = array("h", raw[:len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    blocks = len(samples) // step
    near, gap = round(BURST_LIMIT * rate / step), round(BURST_GAP * rate / step)
    if blocks < 2 * (near + gap):
        return 0.0, None

    def power(block: int) -> float:
        return sum(v * v for v in samples[block * step:(block + 1) * step]) / step

    def level(db: float) -> float:
        return (32768 * 10 ** (db / 20)) ** 2

    def first_silence(order: list[int]) -> int | None:
        """How many blocks come before the first long enough silence."""
        quiet = [power(block) < level(BURST_SILENCE_DB) for block in order]
        return next((at for at in range(near + 1) if all(quiet[at:at + gap])), None)

    opening = first_silence(list(range(near + gap))) or 0
    closing = first_silence(list(range(blocks - 1, blocks - 1 - near - gap, -1))) or 0
    if closing and max(power(blocks - 1 - k) for k in range(min(3, closing))) < level(BURST_CUT_OFF_DB):
        closing = 0
    return opening * step / rate, (blocks - closing) * step / rate if closing else None


MAX_EFFECT_VOLUME = 4.0


def sound_effects(board: dict, project_dir: Path, data_dir: Path) -> list[dict[str, Any]]:
    """Every shot's sound effects, for mixing over the cut.

    A shot's ``soundEffects`` is a list of ``{path, url, label, at, volume}``:
    an audio file (uploaded like a reference, relative to the data folder),
    where it starts in seconds from the first frame of the shot's clip (so it
    stays on the action it belongs to when trims or other shots change), and
    its gain (1 = as recorded). Returned as ``{clip, path, at, volume, label}``
    for shots that have a clip; a file that is missing or outside the data
    folder is an error, not a silent gap.
    """
    out = []
    root = data_dir.resolve()
    for i, shot in enumerate(board.get("shots", []), 1):
        effects = [e for e in (shot.get("soundEffects") or []) if isinstance(e, dict) and e.get("path")]
        if not effects:
            continue
        clip = shot_clip(project_dir / "shots" / f"{i:02d}", shot)
        if clip is None:
            continue
        for e in effects:
            path = (data_dir / str(e["path"])).resolve()
            label = e.get("label") or Path(str(e["path"])).name
            if not path.is_relative_to(root) or not path.is_file():
                raise ValueError(f"Scene {i}: sound effect {label} is missing or outside the projects folder")
            at = _seconds(e.get("at", 0), f"Scene {i} sound effect time")
            volume = _seconds(e.get("volume", 1), f"Scene {i} sound effect volume")
            if volume > MAX_EFFECT_VOLUME:
                raise ValueError(f"Scene {i}: sound effect volume must be between 0 and {MAX_EFFECT_VOLUME:g}")
            out.append({"clip": str(clip), "path": str(path), "at": at, "volume": volume,
                        "label": f"scene {i} {label}"})
    return out


def board_options(board: dict, project_dir: Path, data_dir: Path) -> dict:
    from .soundtrack.board import settings as soundtrack_settings, usable_render

    options = dict(board.get("assembly") or {})
    from .video_recreation import enabled
    if not enabled(board):
        options.pop('lockSourceTiming',None)
        options.pop('sourceAudioExact',None)
    options["pictureFilterChain"] = video_filters.resolve(options.get("pictureFilter"), data_dir)
    options["fingerprint"] = assembly_fingerprint(board, options["pictureFilterChain"])
    options["versionFingerprint"] = version_fingerprint(board, options["pictureFilterChain"])
    from .upscale import settings as upscale_settings
    options.pop("upscale", None)
    up = upscale_settings(board)
    if up:
        # 1080p / 2K / 4K export from a 768p board; supersedes upscale1080.
        options["exportShort"] = up["short"]
        options["upscaleVersion"] = up
    options.pop("globalOverlayPath", None)
    overlay = options.get("globalOverlay")
    if overlay:
        if not isinstance(overlay, dict) or overlay.get("mode", "full") not in ("green", "full"):
            raise ValueError("Choose full frame or green screen for the global overlay")
        green_key.tolerance(overlay.get("tolerance"))
        floating_pip.settings(overlay.get("pip"))
        path = (data_dir / str(overlay.get("path") or "")).resolve()
        if not path.is_relative_to(data_dir.resolve()) or not path.is_file():
            raise ValueError("Global overlay video is missing from the projects folder")
        if path.suffix.lower() not in {".mp4", ".mov", ".m4v", ".webm", ".mkv"}:
            raise ValueError("Choose a video file for the global overlay")
        options["globalOverlayPath"] = str(path)
    options["trims"] = clip_trims(board, project_dir)
    options["fades"] = clip_fades(board, project_dir)
    options["pictureOnlyFades"] = [
        str(clip) for i, shot in enumerate(board.get("shots") or [], 1)
        if shot.get("pictureOnlyFade") is True
        and (clip := shot_clip(project_dir / "shots" / f"{i:02d}", shot)) is not None
    ]
    options["muted"] = muted_clips(board, project_dir)
    options["nativeSpeech"] = native_speech_clips(board, project_dir)
    options["openingCache"] = str(project_dir / "work" / "listen")
    matched = colour_matched_clips(board, project_dir)
    if matched:
        options["colourMatch"] = matched
    effects = sound_effects(board, project_dir, data_dir)
    if effects:
        options["soundEffects"] = effects
    if options.get('lockSourceTiming'):
        from .recreation_workflow import source_timeline
        timeline=source_timeline(board)
        options['sourceDurations']={}
        for row,shot in zip(timeline['scenes'],board['shots']):
            kept=shot['frames']/24-float(shot.get('trimIn') or 0)-float(shot.get('trimOut') or 0)
            if (abs(kept-row['frames']/24)>1e-6 or abs(float(shot.get('trimIn') or 0))>1e-6
                    or any(shot.get(k) for k in ('fadeInSeconds','fadeOutSeconds','crossfadeSeconds'))):
                raise ValueError(f'Scene {row["number"]}: source timing is locked; restore the imported trims and hard cuts before assembling')
            clip=shot_clip(project_dir/'shots'/f'{row["number"]:02}',shot)
            if clip:options['sourceDurations'][str(clip)]=row['frames']/24
    ref = options.pop("backgroundAudio", None)
    music = soundtrack_settings(board)
    if music["enabled"] and music["source"] == "upload" and ref:
        path = (data_dir / ref["path"]).resolve()
        if not path.is_relative_to(data_dir.resolve()) or not path.is_file():
            raise ValueError("Soundtrack audio is missing or outside the projects folder")
        options["backgroundPath"] = str(path)
    elif music["enabled"] and music["source"] == "generate":
        path = usable_render(board, project_dir, data_dir)
        if path:
            options["backgroundPath"] = str(path)
    if options.get("backgroundPath") and music["duck"]:
        options["duck"] = {
            "db": music["duckDb"], "attack": music["duckAttack"],
            "release": music["duckRelease"], "keys": duck_keys(board, project_dir),
        }
    return options


def duck_keys(board: dict, project_dir: Path) -> dict[str, dict[str, Any]]:
    """Where each clip's dialogue is, for ducking the soundtrack under it.

    By the time a clip reaches the cut its line is already mixed into its
    audio together with H3's sound effects, so that audio cannot tell the
    two apart. The recorded take can: a dubbed clip's ``dialogue.wav`` starts
    at the clip's first frame (see ``dubbing.mux_speech``), so its speech is
    exactly where the line is. A native-dialogue clip has no separate take —
    H3 spoke the line itself — so its whole length is treated as dialogue:
    ducking too much music is recoverable, losing a line is not.
    """
    keys: dict[str, dict[str, Any]] = {}
    for i, shot in enumerate(board.get("shots") or [], 1):
        if not (shot.get("dialogue") or "").strip() or shot.get("muteAudio"):
            continue
        shot_dir = project_dir / "shots" / f"{i:02d}"
        clip = shot_clip(shot_dir, shot)
        if clip is None:
            continue
        if shot.get("renderedDialogueSource") == "native":
            keys[str(clip)] = {"whole": True}
        elif clip.name == "clip-dubbed.mp4" and (shot_dir / "dialogue.wav").is_file():
            keys[str(clip)] = {"speech": str(shot_dir / "dialogue.wav")}
    return keys


FADE_MAX = 3.0
CROSSFADE_MAX = 2.0


def clip_fade_settings(clips: list[Path], options: dict) -> list[tuple[float, float, float]]:
    """(fade in, fade out, crossfade in) per clip, checked.

    The first clip has nothing before it to crossfade from, so its crossfade
    is always 0 whatever the shot says.
    """
    out = []
    for n, clip in enumerate(clips):
        fade_in, fade_out, cross = (options.get("fades") or {}).get(str(clip), [0, 0, 0])
        fade_in, fade_out = _seconds(fade_in, "Fade in"), _seconds(fade_out, "Fade out")
        cross = _seconds(cross, "Crossfade")
        if fade_in > FADE_MAX or fade_out > FADE_MAX:
            raise ValueError(f"{clip.parent.name}: fade in and fade out must be between 0 and {FADE_MAX:g} seconds")
        if cross > CROSSFADE_MAX:
            raise ValueError(f"{clip.parent.name}: crossfade must be between 0 and {CROSSFADE_MAX:g} seconds")
        out.append((fade_in, fade_out, cross if n else 0.0))
    return out


def cut_timings(clips: list[Path], options: dict) -> tuple[list[tuple[float, float]], float]:
    """(trim start, kept duration) per clip and the cut's total length.

    The one place the cut's length is worked out, so the soundtrack generated
    ahead of assembly is exactly as long as the video it goes under.
    """
    fades = clip_fade_settings(clips, options)
    timings = []
    for n, clip in enumerate(clips):
        start, tail = (options.get("trims") or {}).get(str(clip), [0, 0])
        start, tail = _seconds(start, "Trim start"), _seconds(tail, "Trim end")
        # Whole frames of the cut, measured on the video stream. The
        # container's duration runs a few ms past the last frame when the
        # audio is longer, and trims are stored to 4 decimals (0.0833 for two
        # frames), so a cut worked out in seconds kept one frame too many of
        # about every other clip: the picture fell 13 frames behind the song
        # over a 3-minute music video while the soundtrack stayed put.
        first, kept = song_sync.trim_frames(_video_seconds(clip), start, tail)
        start, duration = first / FPS, kept / FPS
        if str(clip) in (options.get('sourceDurations') or {}):
            exact=round(float(options['sourceDurations'][str(clip)]) * FPS) / FPS
            if duration+.001 < exact:
                raise ValueError(f'{clip.parent.name}: rendered clip is shorter than its original source range')
            duration=exact
        # A crossfade plays over the start of its own clip (see ``assemble``),
        # so the clip has to outlast it.
        if duration <= 0 or (fades[n][2] and duration <= fades[n][2]):
            raise ValueError(f"{clip.parent.name}: trims leave too little video for this transition")
        timings.append((start, duration))
    # No crossfade term: a crossfade never moves a clip or shortens the cut.
    total = sum(d for _, d in timings)
    return timings, total


def clip_offsets(timings: list[tuple[float, float]]) -> list[float]:
    """Where each clip starts in the cut: the clips end to end. A crossfade
    plays over the start of its clip, so it moves nothing."""
    offsets, at = [], 0.0
    for _, duration in timings:
        offsets.append(at)
        at += duration
    return offsets


def edge_fades(duration: float, fade_in: float, fade_out: float) -> tuple[float, float]:
    """Both fades on one clip share its length: each is held to half of it
    when both are set, so they never overlap; a lone one may take all of it."""
    if fade_in and fade_out:
        return min(fade_in, duration / 2), min(fade_out, duration / 2)
    return min(fade_in, duration), min(fade_out, duration)


def fade_gain_expression(offsets: list[float], timings: list[tuple[float, float]],
                         edges: list[tuple[float, float]]) -> str:
    """Gain over the whole cut that follows each shot's fades, for the
    soundtrack: it dips and returns with the picture. "1" when nothing fades."""
    terms = []
    for at, (_, duration), (fade_in, fade_out) in zip(offsets, timings, edges):
        if fade_in:
            terms.append(f"if(between(t,{at:.4f},{at + fade_in:.4f}),(t-{at:.4f})/{fade_in:.4f},1)")
        if fade_out:
            end = at + duration
            terms.append(f"if(between(t,{end - fade_out:.4f},{end:.4f}),({end:.4f}-t)/{fade_out:.4f},1)")
    return "*".join(terms) if terms else "1"


def speech_intervals(speech: Path, start: float, duration: float) -> list[tuple[float, float]]:
    """Spans of *speech* that are voiced, in the clip's trimmed time."""
    ffmpeg = shutil.which("ffmpeg")
    length = _duration(speech)
    if not ffmpeg or length <= 0:
        return [(0.0, duration)]    # cannot see inside it: assume it all speaks
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostats", "-i", str(speech),
             "-af", "silencedetect=noise=-35dB:d=0.3", "-f", "null", "-"],
            capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        return [(0.0, duration)]
    silences, opened = [], None
    for line in (proc.stderr or "").splitlines():
        if "silence_start:" in line:
            opened = float(line.split("silence_start:")[1].split()[0])
        elif "silence_end:" in line and opened is not None:
            silences.append((opened, float(line.split("silence_end:")[1].split()[0])))
            opened = None
    if opened is not None:
        silences.append((opened, length))
    voiced, at = [], 0.0
    for s, e in silences:
        if s > at:
            voiced.append((at, s))
        at = max(at, e)
    if at < length:
        voiced.append((at, length))
    out = []
    for s, e in voiced:
        s, e = max(0.0, s - start), min(duration, e - start)
        if e > s:
            out.append((s, e))
    return out


def duck_expression(intervals: list[tuple[float, float]], db: float,
                    attack: float, release: float) -> str:
    """An ffmpeg ``volume`` expression that dips by *db* over each interval.

    The dialogue's timing is known before the mix, so the dip can start
    *attack* seconds ahead of the first word instead of reacting to it the
    way a sidechain compressor must, and recovers over *release* after the
    last. Spans closer together than a dip and a recovery are merged, so the
    music does not pump between sentences. Each span contributes a 0..1
    trapezoid; merged spans never overlap, so their sum stays within 0..1.
    """
    attack, release = max(attack, 0.01), max(release, 0.01)
    merged: list[list[float]] = []
    for s, e in sorted(intervals):
        if merged and s - merged[-1][1] < attack + release:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    if not merged or db <= 0:
        return "1"
    depth = 1 - 10 ** (-db / 20)
    ramps = "+".join(
        f"max(0,min(1,min((t-{s - attack:.3f})/{attack:.3f},({e + release:.3f}-t)/{release:.3f})))"
        for s, e in merged
    )
    return f"1-{depth:.4f}*({ramps})"


def _colour_fixes(clips, timings, fades, inputs, options, fps, res) -> dict[int, str]:
    """Filter text per clip index for the chained scenes to colour-match
    (colour_match.py), measured on the files the cut reads. A join with a
    fade to or from black is left alone: there is no colour to match."""
    from . import colour_match
    wanted = set(options.get("colourMatch") or [])
    out: dict[int, str] = {}
    for i in range(1, len(clips)):
        clip = clips[i][1]
        if str(clip) not in wanted or fades[i][0] or fades[i - 1][1]:
            continue
        (before_start, before_kept), (start, kept) = timings[i - 1], timings[i]
        before = Path(inputs.get(str(clips[i - 1][1]), str(clips[i - 1][1])))
        here = Path(inputs.get(str(clip), str(clip)))
        fix = colour_match.measure(before, round((before_start + before_kept) * fps) - 1,
                                   here, round(start * fps))
        if fix is None:
            continue
        ease = min(colour_match.EASE, kept / 2)
        out[i] = colour_match.video_filter(i, fix, ease)
        res.log.append(f"[INFO] {clips[i][0]}: colour matched to the scene before at the join "
                       f"(brightness {fix['luma']:+.1f}), easing back over {ease:.1f}s")
    return out


def _seconds(value, label):
    value = float(value or 0)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be a finite non-negative number")
    return value


def _until(ends: float, fps: int) -> str:
    """The overlay filter, showing the overlay until *ends*. Timed rather than left
    to the end of its stream: rounding could end that one frame early, which left
    the last frame of the cut on bare green."""
    return f"overlay=eof_action=repeat:enable='lt(t,{ends - 0.5 / fps:.6f})'"


def _floating_boxes(clips, timings, inputs: dict, overlay: dict, pip: dict, plate: str, width: int, height: int,
                    fps: int, first: int, out: Path, res: AssemblyResult) -> tuple[list[str], list[Path]]:
    """Filters from [v] and [replacement] to [composite] that show each scene's
    green-screen box as a floating card (see floating_pip.py), and the stills
    they read as ffmpeg inputs from *first* on."""
    # Once the overlay ends the scene shows as it was filmed, card and all.
    ends = overlay_seconds(Path(plate))
    offsets = clip_offsets(timings)
    green = overlay.get("tolerance")

    def find(i: int):
        if offsets[i] >= ends:
            return None
        (_, clip), (start, duration) = clips[i], timings[i]
        return floating_pip.find_box(Path(inputs.get(str(clip), clip)), start, duration, width, height, green)

    with ThreadPoolExecutor(4) as pool:
        boxes = list(pool.map(find, range(len(clips))))

    def when(scenes: list[int], until: float = math.inf) -> str:
        # Half a frame early, so a rounded timestamp stays on its own side.
        return "+".join(f"gte(t,{offsets[i] - 0.5 / fps:.6f})*"
                        f"lt(t,{min(offsets[i] + timings[i][1], until) - 0.5 / fps:.6f})" for i in scenes)

    for i, box in enumerate(boxes):
        if box and offsets[i] + timings[i][1] > ends + 1.5 / fps:
            res.log.append(f"[WARN] {clips[i][0]}: the overlay ends at {ends:.2f}s, before this scene does, "
                           "so its green shows after that")
    groups = floating_pip.group(boxes, width, height)
    plain = [i for i, box in enumerate(boxes) if box is None]
    for i in plain:
        if offsets[i] < ends:
            res.log.append(f"[INFO] {clips[i][0]}: no box on green found, so it keeps the ordinary green-screen key")
    taps = ["original", *(["keysource"] if plain else []), *(f"pip_from{n}" for n in range(len(groups)))]
    chain = [f"[v]split={len(taps)}" + "".join(f"[{t}]" for t in taps),
             f"[original][replacement]{_until(ends, fps)}[pip_base]"]
    base = "pip_base"
    if plain:
        chain += [*green_key.filters("keysource", "foreground", green),
                  f"[{base}][foreground]overlay=enable='{when(plain)}'[pip_plain]"]
        base = "pip_plain"
    stills: list[Path] = []
    out.parent.mkdir(parents=True, exist_ok=True)
    for n, (box, scenes) in enumerate(groups):
        card = floating_pip.layout(box, pip, width, height)
        chain += floating_pip.filters(f"pip_from{n}", base, f"pip_done{n}", box, card, first + len(stills),
                                      when(scenes, ends))
        stills += floating_pip.draw(card, pip, width, height, out.parent, f"{out.stem}.pip{n}")
        base = f"pip_done{n}"
    return [*chain, f"[{base}]null[composite]"], stills


def assemble(
    parts: list[tuple[str, Path | None]],
    out: Path,
    width: int,
    height: int,
    fps: int = FPS,
    options: dict | None = None,
    *, on_youtube: Callable[[], None] | None = None,
) -> AssemblyResult:
    """Join *parts* — (label, clip or None) in cut order — into *out*."""
    options = options or {}
    res = AssemblyResult(settings_fingerprint=options.get("fingerprint", assembly_fingerprint({})))
    res.missing = [label for label, clip in parts if clip is None]
    if options.get('lockSourceTiming') and res.missing:
        res.error='Source timing is locked: render all scenes before assembling so the continuous soundtrack cannot shift over missing footage'
        return res
    clips = [(label, clip) for label, clip in parts if clip is not None]

    if not clips:
        res.error = (
            "nothing to assemble — no shot has a rendered clip yet"
            if parts
            else "this storyboard has no shots"
        )
        return res

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        res.error = "ffmpeg is not on PATH, so the shots cannot be joined"
        return res

    try:
        gain = _seconds(options.get("backgroundVolume", 0.15), "Background volume")
        if gain > 2:
            raise ValueError("Background volume must be between 0 and 2")
        fades = clip_fade_settings([clip for _, clip in clips], options)
        timings, _ = cut_timings([clip for _, clip in clips], options)
        title = title_overlay.settings(options)
    except (ValueError, TypeError) as exc:
        res.error = str(exc)
        return res

    argv = [ffmpeg, "-hide_banner", "-v", "error", "-y", "-filter_complex_threads", "1"]
    # An AI-upscaled board reads each clip's upscaled version (see upscale.py);
    # everything else here stays keyed by the clip's own path.
    inputs = options.get("inputs") or {}
    for _, clip in clips:
        # Hundreds of short imported scenes otherwise each allocate a full
        # decoder thread pool before concat consumes the first one.
        argv += ["-threads", "1", "-i", inputs.get(str(clip), str(clip))]
    background = options.get("backgroundPath")
    exact_audio=bool(background and options.get('sourceAudioExact'))
    if exact_audio and (len(options.get('muted') or []) != len(clips) or options.get('duck') or gain != 1 or any(any(f) for f in fades)):
        res.error='Original soundtrack mode requires all scene audio muted, full soundtrack volume, no ducking and no fades'
        return res
    if background:
        argv += (["-i", background] if exact_audio else ["-stream_loop", "-1", "-i", background])
    # Join at the overlay's own size, so a screen recording is not shrunk to the
    # size the scenes were rendered at.
    if options.get("globalOverlayPath") and (options.get("globalOverlay") or {}).get("fullSize"):
        try:
            grown = overlay_fit.full_size(Path(options["globalOverlayPath"]), width, height)
        except ValueError as exc:
            res.error = str(exc)
            return res
        if grown != (width, height):
            width, height = grown
            res.log.append(f"[INFO] assembled at {width}x{height} to match the overlay video")
    # Export size and the title overlay are applied to the joined cut, after
    # every fade and crossfade, so neither touches the cut's timing.
    if options.get("exportShort"):
        export = title_overlay.output_size(width, height, True, int(options["exportShort"]))
    else:
        export = title_overlay.output_size(width, height, bool(options.get("upscale1080")))
    title_png = out.with_name(out.stem + ".title.png")
    pip_stills: list[Path] = []
    title_input = None
    if title:
        out.parent.mkdir(parents=True, exist_ok=True)
        error = title_overlay.draw(title, title_png, *export)
        if error:
            res.error = error
            return res
        title_input = len(clips) + (1 if background else 0)
        argv += ["-loop", "1", "-framerate", str(fps), "-i", str(title_png)]
    # Each shot sets its own crossfade from the one before it (0 = a hard cut)
    # and its own fades from and to black. A fade is part of the clip itself, so
    # it happens before the clips are joined; a crossfade then blends two clips
    # that may each be fading at that edge.
    #
    # A crossfade plays over the first seconds of the shot it belongs to, and
    # every shot starts exactly where it would after a hard cut. The shot
    # before runs on underneath using only the actual footage left after
    # its cut point. Limit the dissolve to that tail to avoid freezing the
    # outgoing picture while keeping every scene on its original beat.
    crossfades = [0.0]
    for i in range(1, len(clips)):
        requested = fades[i][2]
        frames = 0
        if requested:
            previous_clip = clips[i - 1][1]
            source = Path(inputs.get(str(previous_clip), previous_clip))
            start, duration = timings[i - 1]
            tail = round(_video_seconds(source) * fps) - round((start + duration) * fps)
            frames = min(round(requested * fps), tail)
        cross = frames / fps if frames >= 2 else 0.0
        if requested and cross < requested - 0.5 / fps:
            change = f"shortened to {cross:.2f}s" if cross else "replaced by a straight cut"
            res.log.append(f"[INFO] {clips[i][0]}: crossfade {change} to fit the previous shot's moving footage")
        crossfades.append(cross)
    crossfading = any(crossfades)
    runs_on = [crossfades[i + 1] if i + 1 < len(clips) else 0.0 for i in range(len(clips))]
    edges = [edge_fades(d, f[0], f[1]) for (_, d), f in zip(timings, fades)]
    picture_only = set(options.get("pictureOnlyFades") or [])
    audio_edges = [(0.0, 0.0) if str(clip) in picture_only else edge
                   for (_, clip), edge in zip(clips, edges)]
    muted = set(options.get("muted") or [])
    native_speech = set(options.get("nativeSpeech") or [])
    strays = {str(clip): stray_sounds(clip) for _, clip in clips
              if str(clip) in native_speech and str(clip) not in muted and _has_audio(clip)}
    cleaned: dict[str, tuple[Path, float]] = {}
    unsilenced = [Path(clip) for clip, (opening, _) in strays.items() if not opening]
    if unsilenced and options.get("openingCache"):
        from . import opening_voice
        cleaned, problem = opening_voice.clean(unsilenced, Path(options["openingCache"]))
        if problem:
            res.log.append(f"[WARN] openings with background sound were not all checked for a stray voice: {problem}")
    colour = _colour_fixes(clips, timings, fades, inputs, options, fps, res)
    filters = []
    for i, ((_, clip), (start, duration)) in enumerate(zip(clips, timings)):
        fade_in, fade_out = edges[i]
        video_fades = ""
        if fade_in:
            video_fades += f",fade=t=in:st=0:d={fade_in}:color=black"
        if fade_out:
            video_fades += f",fade=t=out:st={duration - fade_out}:d={fade_out}:color=black"
        # Cut half a frame before each boundary, so a frame whose timestamp
        # lands a rounding error either side of it is kept or dropped as the
        # frame grid says, never both ways at once.
        half = 0.5 / fps
        # The stream this clip gives the join: its part of the cut, plus the
        # length of the next clip's crossfade when there is one. The frame
        # count is exact, so the clip after it starts on its own frame.
        extra = runs_on[i]
        length = duration + extra
        filters.append(
            f"[{i}:v]trim=start={max(0.0, start - half):.6f}:end={start + length - half:.6f},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
            f"fps={fps},format=yuv420p{colour.get(i, '')}{video_fades},settb=AVTB[v{i}]"
        )
        if str(clip) not in muted and _has_audio(clip):
            source = f"{i}:a"
            if str(clip) in cleaned:
                source = f"clean{i}"      # its input is added after all the others, below
                if cleaned[str(clip)][1] > start:
                    res.log.append(f"[INFO] {clips[i][0]}: removed a stray voice from its first "
                                   f"{cleaned[str(clip)][1] - start:.2f} s, keeping the background")
            audio = f"[{source}]atrim=start={start}:duration={length},asetpts=PTS-STARTPTS"
        else:
            audio = f"anullsrc=r={SAMPLE_RATE}:cl=stereo,atrim=duration={length}"
        audio += f",aresample={SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo"
        audio += f",apad,atrim=duration={length},asetpts=PTS-STARTPTS"
        if str(clip) in strays:
            opening, closing = strays[str(clip)]
            # A fade silences everything before it when it comes in late, and
            # everything after it when it goes out early.
            if opening > start:
                audio += f",afade=t=in:st={opening - start:.6f}:d=0.02"
                res.log.append(f"[INFO] {clips[i][0]}: silenced a stray sound in its first {opening - start:.2f} s")
            if closing is not None and start < closing < start + length:
                audio += f",afade=t=out:st={max(0.0, closing - start - 0.01):.6f}:d=0.01"
                res.log.append(f"[INFO] {clips[i][0]}: silenced a stray sound in its last {start + length - closing:.2f} s")
        audio_fade_in, audio_fade_out = audio_edges[i]
        if audio_fade_in:
            audio += f",afade=t=in:d={audio_fade_in}"
        if audio_fade_out:
            audio += f",afade=t=out:st={duration - audio_fade_out}:d={audio_fade_out}"
        filters.append(audio + f"[a{i}]")
    total = sum(d for _, d in timings)
    if crossfading:
        accumulated = timings[0][1]     # where clip i starts: the clips before it, end to end
        video, audio = "v0", "a0"
        for i in range(1, len(clips)):
            cross = crossfades[i]
            if cross:
                # The joined stream so far runs `cross` past this point (the
                # clip before running on), which is what both filters blend
                # away. Half a frame early, so the blend starts on this clip's
                # first frame whichever way its timestamp rounds.
                filters.append(f"[{video}][v{i}]xfade=transition=fade:duration={cross}"
                               f":offset={max(0.0, accumulated - 0.5 / fps):.6f}[vx{i}]")
                filters.append(f"[{audio}][a{i}]acrossfade=d={cross}:c1=tri:c2=tri[ax{i}]")
            else:
                # a hard cut between two crossfaded neighbours
                filters.append(f"[{video}][v{i}]concat=n=2:v=1:a=0,fps={fps},format=yuv420p,settb=AVTB[vx{i}]")
                filters.append(f"[{audio}][a{i}]concat=n=2:v=0:a=1[ax{i}]")
            accumulated += timings[i][1]
            video, audio = f"vx{i}", f"ax{i}"
        filters += [f"[{video}]null[v]", f"[{audio}]anull[baseaudio]"]
        total = accumulated
    else:
        pairs = "".join(f"[v{i}][a{i}]" for i in range(len(clips)))
        filters.append(pairs + f"concat=n={len(clips)}:v=1:a=1[v][baseaudio]")
    if exact_audio:
        if _duration(Path(background))+1/SAMPLE_RATE < total:
            res.error='The original soundtrack is shorter than the complete source timeline'
            return res
        filters.append('[baseaudio]anullsink')
        filters.append(f'[{len(clips)}:a]aresample={SAMPLE_RATE},asetpts=PTS-STARTPTS,atrim=duration={total}[a]')
    elif background:
        duck = ""
        offsets = clip_offsets(timings)
        if options.get("duck"):
            spec = options["duck"]
            spans = []
            for (_, clip), (start, duration), at in zip(clips, timings, offsets):
                key = (spec.get("keys") or {}).get(str(clip))
                if not key:
                    continue
                local = ([(0.0, duration)] if key.get("whole")
                         else speech_intervals(Path(key["speech"]), start, duration))
                spans += [(at + s, at + e) for s, e in local]
            expression = duck_expression(spans, float(spec.get("db") or 0),
                                         float(spec.get("attack") or 0),
                                         float(spec.get("release") or 0))
            if expression != "1":
                duck = f",volume='{expression}':eval=frame"
                res.log.append(f"[INFO] soundtrack ducked {spec.get('db')} dB under "
                               f"{len(spans)} dialogue span(s)")
        follow = fade_gain_expression(offsets, timings, audio_edges)
        if follow != "1":
            duck += f",volume='{follow}':eval=frame"
        filters.append(f"[{len(clips)}:a]aresample={SAMPLE_RATE},asetpts=PTS-STARTPTS,"
                       f"atrim=duration={total},volume={gain}{duck},afade=t=in:d=0.1,"
                       f"afade=t=out:st={max(0, total-0.1)}:d=0.1[bed]")
        filters.append("[baseaudio][bed]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:latency=1[a]")
    else:
        filters.append("[baseaudio]anull[a]")
    video_out, audio_out = "[v]", "[a]"
    # Sound effects go over everything (scene audio and soundtrack), each
    # starting where its moment lands in the cut: the clip's place in the cut
    # plus the effect's time into the clip, less the clip's trimmed-off head.
    effects = options.get("soundEffects") or []
    if effects:
        index = {str(clip): i for i, (_, clip) in enumerate(clips)}
        offsets = clip_offsets(timings)
        next_input = len(clips) + (1 if background else 0) + (1 if title_input is not None else 0)
        labels = []
        for e in effects:
            i = index.get(e["clip"])
            if i is None:
                continue
            start, duration = timings[i]
            if not (start <= e["at"] < start + duration):
                res.log.append(f"[WARN] {e['label']} at {e['at']:.2f}s falls outside the part of "
                               "its clip that is in the cut; left out")
                continue
            when = offsets[i] + e["at"] - start
            argv += ["-i", e["path"]]
            label = f"fx{len(labels)}"
            filters.append(f"[{next_input}:a]aresample={SAMPLE_RATE},"
                           f"aformat=sample_fmts=fltp:channel_layouts=stereo,volume={e['volume']},"
                           f"adelay=delays={round(when * 1000)}:all=1[{label}]")
            labels.append(label)
            next_input += 1
            res.log.append(f"[INFO] sound effect {e['label']} at {when:.2f}s in the cut")
        if labels:
            filters.append("[a]anull[premix]")
            filters.append("[premix]" + "".join(f"[{l}]" for l in labels)
                           + f"amix=inputs={len(labels) + 1}:duration=first:normalize=0,"
                           "alimiter=limit=0.95:latency=1[afx]")
            audio_out = "[afx]"
    if overlay_path := options.get("globalOverlayPath"):
        overlay_index = next_input if effects else len(clips) + int(bool(background)) + int(title_input is not None)
        argv += ["-i", overlay_path]
        filters.append(f"[{overlay_index}:v]setpts=PTS-STARTPTS,fps={fps},"
                       f"{overlay_fit.filters(width, height)}[replacement]")
        shown = _until(overlay_seconds(Path(overlay_path)), fps)
        pip = floating_pip.settings(options["globalOverlay"].get("pip"))
        if options["globalOverlay"].get("mode") == "green" and pip:
            try:
                more, pip_stills = _floating_boxes(clips, timings, inputs, options["globalOverlay"], pip,
                                                   overlay_path, width, height, fps, overlay_index + 1, out, res)
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                res.error = str(exc)
                title_png.unlink(missing_ok=True)
                return res
            for still in pip_stills:
                argv += ["-i", str(still)]
            filters.extend(more)
        elif options["globalOverlay"].get("mode") == "green":
            # Put the replacement behind the keyed foreground. Passing the original
            # through the base layer restores the shot when the replacement ends.
            filters.extend(["[v]split[original][keysource]",
                            *green_key.filters("keysource", "foreground",
                                               options["globalOverlay"].get("tolerance")),
                            f"[original][replacement]{shown}[backdrop]",
                            "[backdrop][foreground]overlay=shortest=1[composite]"])
        else:
            filters.append(f"[v][replacement]{shown}[composite]")
        video_out = "[composite]"
    if title_input is not None or export != (width, height):
        filters.append(title_overlay.video_filter(video_out[1:-1], "vout", (width, height), export, title_input))
        video_out = "[vout]"
    # Apply texture on export pixels, after the per-scene upscales and final resize.
    if picture_filter := options.get("pictureFilterChain"):
        filters.append(f"{video_out}{picture_filter},format=yuv420p[vfiltered]")
        video_out = "[vfiltered]"
    for i, (_, clip) in enumerate(clips):
        if str(clip) in cleaned:
            filters.append(f"[{argv.count('-i')}:a]anull[clean{i}]")
            argv += ["-i", str(cleaned[str(clip)][0])]
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary = out.with_name(out.stem + ".assembling.mp4")
    # Apple's encoder pads its last packet; end the sound with the picture.
    end = round(total * SAMPLE_RATE)
    argv += ["-filter_complex", ";".join(filters), "-map", video_out, "-map", audio_out,
             "-bsf:a", f"noise=drop=gte(pts\\,{end}),setts=duration=min(DURATION\\,{end}-PTS)",
             "-t", str(total), "-c:v", "libx264", "-preset", "medium", "-crf", "18",
             "-pix_fmt", "yuv420p", "-c:a", aac_encoder(ffmpeg), "-b:a", AUDIO_BITRATE,
             "-movflags", "+faststart", str(temporary)]

    started = time.time()
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True,
            timeout=180 + 120 * len(clips),
        )
    except subprocess.TimeoutExpired:
        res.error = "ffmpeg timed out joining the clips"
        return res
    finally:
        title_png.unlink(missing_ok=True)
        for still in pip_stills:
            still.unlink(missing_ok=True)

    if proc.returncode != 0 or not temporary.exists() or temporary.stat().st_size < 1024:
        res.log = (proc.stderr or "").strip().splitlines()[-8:]
        res.error = f"ffmpeg failed (exit {proc.returncode})"
        return res

    temporary.replace(out)
    if options.get("upscaleVersion"):
        from .upscale import keep_version
        kept = keep_version(out, options["upscaleVersion"], {
            "fingerprint": options.get("versionFingerprint", ""),
            "parts": [{"shot": label, "file": clip.name} for label, clip in clips],
        })
        if kept:
            res.log.append(f"[INFO] also kept as {kept.name}, to compare upscale methods")
    res.ok = True
    res.path = out
    res.parts = [(label, clip.name) for label, clip in clips]
    res.seconds = _duration(out)
    res.log = [
        f"[INFO] joined {len(clips)} clip(s) into {out.name} "
        f"({out.stat().st_size // 1024} KB, {res.seconds:.1f}s) "
        f"in {time.time() - started:.1f}s"
    ] + res.log
    if export != (width, height):
        res.log.append(f"[INFO] exported at {export[0]}x{export[1]} (rendered at {width}x{height})")
    if title:
        res.log.append(f"[INFO] title overlay: {title['text']!r} at the {title['position']}")
    if res.missing:
        res.log.append(
            "[WARN] left out, not rendered: " + ", ".join(res.missing)
        )
    if options.get("youtubeCopy") is True:
        if res.partial:
            res.youtube_error = "YouTube copy skipped because some scenes are missing."
        else:
            if on_youtube:
                on_youtube()
            try:
                res.youtube_path = _write_youtube_copy(ffmpeg, out, export, total, fps)
                res.log.append(f"[INFO] created {res.youtube_path.name}")
            except subprocess.TimeoutExpired:
                res.youtube_error = "Creating the YouTube copy timed out."
            except (OSError, RuntimeError) as exc:
                res.youtube_error = f"Could not create the YouTube copy: {exc}"
        if res.youtube_error:
            res.log.append(f"[WARN] {res.youtube_error}")
    return res


def _write_youtube_copy(ffmpeg: str, master: Path, size: tuple[int, int],
                        seconds: float, fps: int) -> Path:
    """Encode the assembled picture and copy its AAC into an upload MP4."""
    longest_side = max(size)
    # The 1080p cap is the one verified with the grain-heavy GWEN AI Jazz upload.
    maxrate = "60M"
    for limit, bitrate in ((1920, "24M"), (2560, "36M")):
        if longest_side <= limit:
            maxrate = bitrate
            break
    destination = master.with_name(f"{master.stem}-youtube.mp4")
    with tempfile.TemporaryDirectory(prefix=".youtube-", dir=master.parent) as directory:
        pending = Path(directory) / destination.name
        proc = subprocess.run([
            ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-i", str(master),
            "-map", "0:v:0", "-map", "0:a:0", "-map_metadata", "-1", "-map_chapters", "-1",
            "-c:v", "libx264", "-preset", "fast", "-tune", "grain", "-crf", "18",
            "-maxrate", maxrate, "-bufsize", maxrate, "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-bf", "2", "-g", str(fps * 2), "-c:a", "copy",
            # Without an edit list the encoder's silent run-in would play and
            # make the sound late (44 ms for Apple's), so its packets go.
            "-bsf:a", "noise=drop=lte(pts+1024\\,0)",
            "-movflags", "+faststart+negative_cts_offsets", "-use_editlist", "0", str(pending),
        ], capture_output=True, text=True, timeout=180 + 5 * seconds)
        if proc.returncode:
            lines = proc.stderr.strip().splitlines()
            raise RuntimeError(lines[-1] if lines else f"FFmpeg exited with code {proc.returncode}")
        if not pending.is_file() or abs(_video_seconds(pending) - seconds) > 0.5 / fps:
            raise RuntimeError("The upload copy did not contain the full cut.")
        pending.replace(destination)
    return destination


# ---------------------------------------------------------------------------
# probing
# ---------------------------------------------------------------------------

def _ffprobe(*args: str) -> str:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return ""
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", *args],
            capture_output=True, text=True, timeout=20,
        )
        return (out.stdout or "").strip()
    except Exception:  # noqa: BLE001 - probing must never break a render
        return ""


def _has_audio(path: Path) -> bool:
    """True when the file carries at least one audio stream.

    Assumed absent when ffprobe is unavailable: adding silence to a clip that
    already has sound would lose it, whereas the reverse only costs a probe.
    """
    return bool(
        _ffprobe(
            "-select_streams", "a",
            "-show_entries", "stream=index",
            "-of", "csv=p=0",
            str(path),
        )
    )


def overlay_seconds(plate: Path) -> float:
    """How long an overlay's picture runs. Not its frame count over its rate:
    screen recordings leave out frames while nothing moves."""
    try:
        return float(_ffprobe("-select_streams", "v:0", "-show_entries", "stream=duration",
                              "-of", "csv=p=0", str(plate)).strip().strip(","))
    except ValueError:      # .webm and .mkv only say it for the whole file
        return _duration(plate)


def _video_seconds(path: Path) -> float:
    """How long *path*'s picture runs: its frame count over its frame rate,
    falling back to the container's duration when the stream does not say."""
    try:
        out = _ffprobe("-select_streams", "v:0", "-show_entries", "stream=nb_frames,r_frame_rate",
                       "-of", "default=noprint_wrappers=1", str(path))
        info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        frames = int(info.get("nb_frames") or 0)
        num, _, den = (info.get("r_frame_rate") or "").partition("/")
        rate = float(num) / float(den or 1) if num else 0.0
        if frames > 0 and rate > 0:
            return frames / rate
    except (ValueError, ZeroDivisionError):
        pass
    return _duration(path)


def _duration(path: Path) -> float:
    try:
        return float(
            _ffprobe(
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            )
            or 0
        )
    except ValueError:
        return 0.0
