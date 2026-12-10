"""Hearing the soundtrack: where each instrument plays, for the Storyboard AD.

The AD reads the board and looks at stills, but it cannot hear the song. It
was guessing where a trumpet answers or the bass plays alone from the lyric
sheet and the song's description, and an instrument close-up placed on a
guess sits on the wrong bar.

``analyse`` splits the song into separate tracks with Demucs (run by
``tools/listen_song.py`` in its own Python, ``vendor/listener/.venv``) and
keeps each track's level every tenth of a second, cached in the project by
the song's content. ``report`` turns that into text for one AD turn: when
there is singing, where each sound asked about plays, is loudest and is
clear of the vocal, and how much of each scene it covers.

What it can and cannot tell apart is fixed by the tracks Demucs has: vocals,
drums, bass, guitar, piano, and ``other`` for everything else together. So a
trumpet is timed by the ``other`` track and is not told from a saxophone; the
report says which track answered for each sound, and the AD is told to take
the instrument's name from the song's own description.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import song_sync

APP_ROOT = Path(__file__).resolve().parents[1]
DRIVER = Path(__file__).resolve().parent / "tools" / "listen_song.py"
#: Part of the cache name: raise it when the driver's output changes.
VERSION = 1
CACHE_DIR = "work/listen"
TIMEOUT = 15 * 60

STEMS = ("vocals", "drums", "bass", "guitar", "piano", "other")
STEM_NAMES = {"vocals": "the vocal track", "drums": "the drums track", "bass": "the bass track",
              "guitar": "the guitar track", "piano": "the piano track",
              "other": "the track of every other instrument together"}
#: Words in a sound's name -> the track that answers for it, first match wins
#: ("bass drum" is a drum, so drums come before bass).
STEM_WORDS = (
    ("drums", ("drum", "brush", "snare", "hi-hat", "hi hat", "hihat", "cymbal", "kick", "percussion",
               "tambourine", "shaker", "conga", "bongo", "clap", "rim")),
    ("vocals", ("vocal", "voice", "sing", "choir", "chorus", "lyric", "scat", "hum")),
    ("bass", ("bass",)),
    ("guitar", ("guitar", "banjo", "ukulele", "mandolin")),
    ("piano", ("piano", "keys", "keyboard", "rhodes")),
)
#: A track holding less than this share of the song's energy is bleed from
#: the others, not an instrument (the jazz song with no real piano: 0.0%).
SILENT_SHARE = 0.003
MAX_SOUNDS = 8
MAX_RANGES = 40


# --------------------------------------------------------------------------
# the listener on this machine, and the song it listens to
# --------------------------------------------------------------------------

def tool(ui_root: Path | None = None) -> dict[str, Any]:
    """Whether the listener is installed and can run."""
    home = (ui_root or APP_ROOT) / "vendor" / "listener"
    python = home / ".venv" / "bin" / "python"
    info = {"ok": False, "python": str(python), "models": str(home / "models"), "message": ""}
    if not python.is_file():
        info["message"] = "The song listener is not installed: run setup/add.sh listener, then restart Storyboard"
    elif not shutil.which("ffmpeg"):
        info["message"] = "ffmpeg is not on PATH"
    else:
        info["ok"] = True
        info["message"] = "Demucs (six instrument tracks)"
    return info


def song_file(board: dict[str, Any], data_dir: Path | None, project_dir: Path | None) -> Path | None:
    """The file the final cut plays as its soundtrack: the user's own upload,
    else the music generated for the board. None when there is neither."""
    ref = (board.get("assembly") or {}).get("backgroundAudio") or {}
    if data_dir is not None and ref.get("path"):
        path = Path(data_dir) / ref["path"]
        if path.is_file():
            return path
    s = board.get("soundtrack") if isinstance(board.get("soundtrack"), dict) else {}
    if project_dir is not None and s.get("enabled") and s.get("source") != "upload":
        path = Path(project_dir) / "soundtrack.wav"
        if path.is_file():
            return path
    return None


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()[:16]


def analyse(song: Path, project_dir: Path, ui_root: Path | None = None) -> dict[str, Any]:
    """Each track's level over the song: ``{seconds, hop, mix, stems}``.

    Read from the project's cache when this exact file was heard before,
    otherwise measured now (well under a minute for a three-minute song).
    Raises RuntimeError with a sentence the AD can pass on."""
    cache = Path(project_dir) / CACHE_DIR / f"{_digest(song)}-v{VERSION}.json"
    if cache.is_file():
        try:
            return json.loads(cache.read_text())
        except (OSError, json.JSONDecodeError):
            pass    # a damaged cache file: measure again
    info = tool(ui_root)
    if not info["ok"]:
        raise RuntimeError(info["message"])
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sb-listen-") as tmp:
        out = Path(tmp) / "levels.json"
        try:
            run = subprocess.run(
                [info["python"], str(DRIVER), str(song), str(out)],
                capture_output=True, text=True, timeout=TIMEOUT,
                env={**os.environ, "TORCH_HOME": info["models"]})
        except subprocess.TimeoutExpired:
            raise RuntimeError("Listening to the song took too long and was stopped.") from None
        if run.returncode != 0 or not out.is_file():
            lines = [l for l in (run.stderr or run.stdout or "").strip().splitlines() if l.strip()]
            raise RuntimeError("The song could not be analysed: "
                               + (lines[-1].replace("[ERROR] ", "") if lines else "the listener stopped without a result"))
        doc = json.loads(out.read_text())
    doc["file"] = song.name
    tmp_cache = cache.with_suffix(".tmp")
    tmp_cache.write_text(json.dumps(doc, separators=(",", ":")))
    tmp_cache.replace(cache)
    return doc


# --------------------------------------------------------------------------
# reading the levels
# --------------------------------------------------------------------------

def stem_for(sound: str) -> str:
    """The track that answers for a sound the user named."""
    name = " ".join(str(sound).lower().split())
    for stem, words in STEM_WORDS:
        if any(w in name for w in words):
            return stem
    return "other"


def _loud(levels: list[float]) -> float:
    """The level a track reaches when it is playing out: its 95th percentile."""
    ordered = sorted(levels)
    return ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))] if ordered else 0.0


def _runs(flags: list[bool], hop: float, min_seconds: float, max_gap: float) -> list[tuple[float, float]]:
    """Stretches of True in *flags* as (start, end) seconds: gaps up to
    *max_gap* are bridged, then anything shorter than *min_seconds* is dropped."""
    runs: list[list[int]] = []
    start = None
    for i, on in enumerate(list(flags) + [False]):
        if on and start is None:
            start = i
        elif not on and start is not None:
            runs.append([start, i])
            start = None
    merged: list[list[int]] = []
    for run in runs:
        if merged and (run[0] - merged[-1][1]) * hop <= max_gap + 1e-9:
            merged[-1][1] = run[1]
        else:
            merged.append(run)
    return [(round(a * hop, 1), round(b * hop, 1)) for a, b in merged if (b - a) * hop >= min_seconds - 1e-9]


def _flags(runs: list[tuple[float, float]], hop: float, n: int) -> list[bool]:
    out = [False] * n
    for a, b in runs:
        for i in range(max(0, round(a / hop)), min(n, round(b / hop))):
            out[i] = True
    return out


def tracks(analysis: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per track: its share of the song's energy, and where it plays and is
    loud, as (start, end) second ranges and as per-frame flags."""
    hop = float(analysis.get("hop") or 0.1)
    stems = {s: [float(v) for v in analysis["stems"].get(s) or []] for s in STEMS}
    n = min((len(v) for v in stems.values() if v), default=0)
    song = _loud([float(v) for v in analysis.get("mix") or []][:n])
    energy = {s: sum(v * v for v in stems[s][:n]) for s in STEMS}
    total = sum(energy.values()) or 1.0
    out: dict[str, dict[str, Any]] = {}
    for s in STEMS:
        levels = stems[s][:n]
        loud = _loud(levels)
        share = energy[s] / total
        heard = share >= SILENT_SHARE and loud > 0
        # Playing: within 18 dB of the track's own loud level, and not just
        # the residue every track carries of the whole mix.
        floor = max(0.12 * loud, 0.015 * song)
        # A breath does not end a sung line, and the space between a walking
        # bass's notes or a comping piano's chords is not the player stopping.
        plays = _runs([heard and v >= floor for v in levels], hop, 0.5, 0.7 if s == "vocals" else 1.0)
        strong = _runs([heard and v >= max(0.5 * loud, floor) for v in levels], hop, 0.6, 0.6)
        out[s] = {"share": share, "heard": heard, "plays": plays, "strong": strong,
                  "playsAt": _flags(plays, hop, n), "strongAt": _flags(strong, hop, n)}
    return out


# --------------------------------------------------------------------------
# the report
# --------------------------------------------------------------------------

def _clock(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def _list(runs: list[tuple[float, float]]) -> str:
    if not runs:
        return "nowhere"
    shown = ", ".join(f"{_clock(a)}–{_clock(b)}" for a, b in runs[:MAX_RANGES])
    return shown + (f", and {len(runs) - MAX_RANGES} more" if len(runs) > MAX_RANGES else "")


def _percent(flags: list[bool], hop: float, start: float, end: float) -> int:
    a, b = max(0, round(start / hop)), min(len(flags), round(end / hop))
    return round(100 * sum(flags[a:b]) / (b - a)) if b > a else 0


def scenes_of(board: dict[str, Any]) -> list[dict[str, Any]]:
    """Each scene's stretch of the cut, which is its stretch of the song: the
    soundtrack starts with the first scene."""
    out = []
    for i, shot in enumerate(board.get("shots") or [], 1):
        start = song_sync.cut_start(shot.get("id") or "", board) or 0.0
        kept = max(0.0, int(shot.get("frames") or 0) / song_sync.FPS
                   - float(shot.get("trimIn") or 0) - float(shot.get("trimOut") or 0))
        out.append({"number": i, "start": start, "end": start + kept,
                    "title": " ".join(str(shot.get("title") or "").split())[:60]})
    return out


def report(analysis: dict[str, Any], sounds: list[str] | None = None,
           scenes: list[dict[str, Any]] | None = None) -> str:
    """The listening report for one AD turn. *sounds* are the names the AD
    asked for (none: every track); *scenes* come from ``scenes_of``."""
    hop = float(analysis.get("hop") or 0.1)
    seconds = float(analysis.get("seconds") or 0)
    t = tracks(analysis)
    n = len(t["vocals"]["playsAt"])
    singing = t["vocals"]["playsAt"]
    asked = [" ".join(str(s).split())[:40] for s in (sounds or []) if isinstance(s, str) and s.strip()][:MAX_SOUNDS]
    wanted: list[tuple[str, str]] = [(name, stem_for(name)) for name in asked] or [
        ("other instruments" if s == "other" else s, s) for s in STEMS if s != "vocals"]

    lines = [
        f"SOUNDTRACK LISTENING REPORT — {analysis.get('file') or 'the soundtrack'}, {_clock(seconds)} long.",
        "Measured from the audio itself, by splitting the song into separate tracks: vocals, drums, bass, "
        "guitar, piano, and one track for every other instrument together (horns, strings, organ, synths). "
        "Times are m:ss.s from the start of the song, the same clock as a scene's cutStart.",
        "Share of the song's sound: " + ", ".join(
            f"{s} {t[s]['share'] * 100:.0f}%" + ("" if t[s]["heard"] else " (not heard)")
            for s in sorted(STEMS, key=lambda s: -t[s]["share"])) + ".",
        f"SINGING: {_list(t['vocals']['plays'])}.",
        "NO SINGING (instrumental): "
        + _list(_runs([not v for v in singing], hop, 0.5, 0.0)) + ".",
        "",
        "EACH SOUND:",
    ]
    for name, stem in wanted:
        d = t[stem]
        via = (f"timed by {STEM_NAMES[stem]}" + (
            ", which cannot tell it from the other instruments in that track; take the instrument's "
            "name from the song's own description" if stem == "other" else ""))
        if not d["heard"]:
            line = f"- {name} ({via}): almost none in this song ({d['share'] * 100:.1f}% of its sound)."
            if stem == "piano" and t["guitar"]["heard"]:
                line += (" The separator often files piano comping under guitar, and the guitar track does "
                         f"play: {_list(t['guitar']['plays'])}.")
            elif stem == "guitar" and t["piano"]["heard"]:
                line += f" A guitar is sometimes filed under piano, and the piano track does play: {_list(t['piano']['plays'])}."
            lines.append(line)
            continue
        clear = _runs([p and not v for p, v in zip(d["playsAt"], singing)], hop, 0.5, 0.3)
        covered = round(100 * sum(d["playsAt"]) / n) if n else 0
        # An instrument that hardly stops is described by where it rests.
        where = (f"Plays nearly throughout ({covered}% of the song); rests: "
                 f"{_list(_runs([not v for v in d['playsAt']], hop, 1.0, 0.0))}" if covered >= 70
                 else f"Plays {covered}% of the song: {_list(d['plays'])}")
        lines.append(f"- {name} ({via}). {where}. "
                     f"Loudest: {_list(d['strong'])}. "
                     + ("" if stem == "vocals" else f"Playing with no singing over it: {_list(clear)}."))
    if scenes:
        lines += ["", "EACH SCENE'S STRETCH OF THE SONG — how much of the scene has singing, then for each "
                      "sound the share of the scene it plays in / is at its loudest in:"]
        for sc in scenes:
            if sc["start"] >= seconds:
                lines.append(f"- scene {sc['number']} ({_clock(sc['start'])}–{_clock(sc['end'])}) "
                             f"\"{sc['title']}\": after the song has ended")
                continue
            parts = [f"singing {_percent(singing, hop, sc['start'], sc['end'])}%"]
            for name, stem in wanted:
                if stem == "vocals" or not t[stem]["heard"]:
                    continue
                parts.append(f"{name} {_percent(t[stem]['playsAt'], hop, sc['start'], sc['end'])}%"
                             f"/{_percent(t[stem]['strongAt'], hop, sc['start'], sc['end'])}%")
            lines.append(f"- scene {sc['number']} ({_clock(sc['start'])}–{_clock(sc['end'])}) "
                         f"\"{sc['title']}\": " + ", ".join(parts))
    return "\n".join(lines)
