"""Singing to the soundtrack: a scene with a sung line performs to its own
stretch of an uploaded song instead of a voice H3 invents.

Left to itself H3 times a line however it likes, so in a music video the
lips drift against the real vocal: measured on one eight-second chorus, the
first line landed 0.6 s early and the second 0.3 s late, which no single
shift of the clip can fix. H3's Ref2VA prompt guide has a trained answer,
the ``audio reuse`` task: an ``<Audio N>`` marked ``fully_copy`` becomes the
clip's own audio track and the subject performs to it.

This module only answers *which* part of the song a shot covers. The prompt
(``backends/h3_prompt.py``), the reference list
(``backends/vpipe_backend._ref2va_references``) and the render fingerprint
(``store.render_fingerprint``) all ask it, so they cannot disagree.

On when the board's soundtrack is an uploaded file with ``lipSync`` set
(Settings -> Soundtrack). A shot takes part when it has a line that the video
model voices itself and its own audio is muted in the final cut. A recorded
(dubbed) line is laid over the clip afterwards and is not a performance of
the song; and a scene whose audio is kept is one where the words are meant to
be heard as H3 says them -- a spoken greeting over the intro, say -- rather
than mimed to a vocal that is not there. A singing scene has to be muted
anyway: its clip carries its stretch of the song, and the soundtrack plays
the whole song over the cut.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

FPS = 24
SEGMENT_NAME = "song-segment.wav"
MIN_SECONDS = 2.0
# H3 refuses reference audio longer than this, and its longest clip (362
# frames) runs 15.083 s: such a scene gets the first 15 s of its stretch.
MAX_SECONDS = 15.0


def _seconds(value: Any) -> float:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return number if number == number and number > 0 else 0.0


def enabled(board: dict[str, Any]) -> bool:
    """Is this board's soundtrack an uploaded song that scenes sing to?"""
    s = board.get("soundtrack")
    if not isinstance(s, dict) or not s.get("enabled") or not s.get("lipSync"):
        return False
    if s.get("source") != "upload":
        return False
    return bool(((board.get("assembly") or {}).get("backgroundAudio") or {}).get("path"))


def vocal_by(shot: dict[str, Any]) -> str:
    """Who sings this scene's stretch of the song when nobody in the cast
    does (``songVocalBy``, e.g. "the women dancers"), or "". Only for a
    scene without its own line."""
    if (shot.get("dialogue") or "").strip():
        return ""
    return " ".join(str(shot.get("songVocalBy") or "").split())


# The server selects one backend at startup. Standalone H3 tools use h3.c.
_h3_rule = None


def set_h3_rule(rule):
    global _h3_rule
    _h3_rule = rule


def render_frames(shot: dict, board: dict) -> int:
    """Generated length before editing. Never write padding into the board."""
    frames = int(shot.get("frames") or 0)
    model = shot.get("model") or (board.get("defaults") or {}).get("model")
    if model in ("wan-i2v", "ltx-2.5", "krea2-still"):
        return frames
    from .backends.h3c_backend import H3C_FRAME_RULE
    return (_h3_rule or H3C_FRAME_RULE).snap(frames)


def trim_frames(seconds: float, head: float, tail: float) -> tuple[int, int]:
    """First retained frame and frame count, shared with final assembly."""
    first = round(head * FPS)
    return first, round((seconds - first / FPS - tail) * FPS)


def trim_start(shot: dict) -> float:
    """Clip-relative time of the first frame included in the cut."""
    return round(_seconds(shot.get("trimIn")) * FPS) / FPS


def kept_frames(shot: dict, board: dict) -> int:
    from .video_recreation import enabled as recreation_enabled
    source = shot.get("sourceVideo") or {}
    if ((board.get("assembly") or {}).get("lockSourceTiming") and recreation_enabled(board)
            and source.get("fps") == FPS and isinstance(source.get("startFrame"), int)
            and isinstance(source.get("endFrame"), int)):
        return max(0, source["endFrame"] - source["startFrame"])
    frames = render_frames(shot, board)
    if shot.get("locked") and shot.get("outputs"):
        frames = int((shot.get("renderedWith") or {}).get("frames") or frames)
    _, kept = trim_frames(frames / FPS, _seconds(shot.get("trimIn")), _seconds(shot.get("trimOut")))
    return max(0, kept)


def cut_start(shot_id: str, board: dict[str, Any]) -> float | None:
    """Where the shot with *shot_id* begins in the assembled cut, in seconds.

    The same arithmetic as the final cut: the clips end to end, each keeping
    its frames less its trims. A crossfade plays over the start of its own
    shot and moves nothing (``assemble.clip_offsets``), so setting one never
    changes which stretch of the song a scene sings.
    """
    at = 0
    for shot in board.get("shots") or []:
        if shot.get("id") == shot_id:
            return at / FPS
        at += kept_frames(shot, board)
    return None


def window(shot: dict[str, Any], board: dict[str, Any]) -> dict[str, Any] | None:
    """The stretch of the song this shot performs: ``{path, start, seconds,
    hash}``, or None when the shot does not sing to the soundtrack.

    ``start`` is where the clip's first frame falls in the song, so the part
    a trim-in later removes is still sung in time; it is negative when that
    frame falls before the song starts.
    """
    if not enabled(board):
        return None
    line = (shot.get("dialogue") or "").strip()
    # A scene with no line can still play to its stretch of the song
    # (``songInstrumental``): an instrumental lead-in, say. Without the real
    # music H3 invents its own, and the singer mouths along to a vocal that
    # is not there; with it, the clip moves to the actual music and the
    # prompt says nobody sings.
    # A scene whose stretch is sung by someone outside the cast (a chorus of
    # dancers, ``songVocalBy``) plays to it the same way: the cast keep their
    # lips closed and the people named sing along.
    instrumental = not line and bool(shot.get("songInstrumental") or vocal_by(shot))
    if not instrumental and (not line or shot.get("dialogueSource", "auto") == "recording"):
        return None
    if not shot.get("muteAudio"):
        return None
    frames = render_frames(shot, board)
    at = cut_start(shot.get("id") or "", board)
    if at is None or frames <= 0:
        return None
    ref = (board.get("assembly") or {}).get("backgroundAudio") or {}
    return {
        "path": ref["path"],
        "start": round(at - trim_start(shot), 4),
        "seconds": round(min(frames / FPS, MAX_SECONDS), 4),
        "hash": ref.get("contentHash") or "",
    }


def extract(song: dict[str, Any], data_dir: Path, out: Path) -> Path | None:
    """Write the shot's stretch of the song to *out* and return it, or None
    when the song file is missing or ffmpeg cannot cut it."""
    source = Path(data_dir) / song["path"]
    if not source.is_file():
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    start, seconds = float(song["start"]), float(song["seconds"])
    argv = ["ffmpeg", "-v", "error", "-y"]
    if start > 0:
        argv += ["-ss", f"{start:.4f}"]
    argv += ["-i", str(source)]
    filters = []
    if start < 0:
        # The clip opens before the song does: lead in with silence.
        filters.append(f"adelay={round(-start * 1000)}:all=1")
    # H3 checks the reference length even for clips shorter than two seconds.
    # Trim at the scene boundary first so padding never borrows the next lyric.
    reference_seconds = max(seconds, MIN_SECONDS)
    filters.extend((f"atrim=duration={seconds:.4f}", f"apad=whole_dur={reference_seconds:.4f}"))
    argv += ["-af", ",".join(filters), "-t", f"{reference_seconds:.4f}", "-ar", "48000", "-ac", "2", str(out)]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return out if done.returncode == 0 and out.is_file() else None
