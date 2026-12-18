"""Hearing the words of the soundtrack, for the Storyboard AD.

The AD lays scenes along a song and gives each singing scene its line, but it
could not hear which words are sung where. It went by a timing file or by
times the user pasted, and nothing showed when a scene's line and the words
under it had drifted apart: on GWEN - Saved, shortening three chorus scenes
put every later scene about 8 seconds ahead of the song, and nothing said so.

``analyse`` writes down the sung words with their times using Whisper
(``tools/song_words.py``, run in vendor/.venv where faster-whisper lives),
cached in the project by the song's content. ``report`` sets those words
against the board: for each scene, its line and the words actually sung in
its stretch, and where a line is sung when it is not in its own scene.

Whisper on a whole mix is good, not exact: it can mishear a word, it often
misses short echoes from a backing choir, and it sometimes glues a word's
start onto the end of the word before (a two-second "I've"). The report says
so, and the AD is told to read it that way.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import song_sync
from .listen import CACHE_DIR, _clock, _digest

APP_ROOT = Path(__file__).resolve().parents[1]
DRIVER = Path(__file__).resolve().parent / "tools" / "song_words.py"
#: Part of the cache name: raise it when the driver's output changes.
VERSION = 1
TIMEOUT = 15 * 60
#: Below this share of a line's words heard in its own scene, the scene is
#: reported as not matching. Whisper misses or mishears a word or two in most
#: lines, so this is deliberately lenient.
MATCH_SHARE = 0.5
#: Words this far either side of a scene still count for it: Whisper's word
#: times can be a few tenths of a second off.
SLACK = 0.4


def tool(ui_root: Path | None = None) -> dict[str, Any]:
    """Whether Whisper is installed where the words can be heard."""
    python = (ui_root or APP_ROOT) / "vendor" / ".venv" / "bin" / "python"
    info = {"ok": False, "python": str(python), "message": ""}
    lib = python.parent.parent / "lib"
    if not python.is_file() or not any(lib.glob("python*/site-packages/faster_whisper")):
        info["message"] = "Whisper (faster-whisper) is not installed in vendor/.venv"
    else:
        info["ok"] = True
        info["message"] = "faster-whisper"
    return info


def cached_words(board: dict, project_dir: Path) -> list[tuple[float, str]]:
    """Read only a transcript matching the stored audio hash. Never start Whisper here."""
    ref = (board.get("assembly") or {}).get("backgroundAudio") or {}
    digest = str(ref.get("contentHash") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return []
    path = project_dir / CACHE_DIR / f"words-{digest[:16]}-v{VERSION}.json"
    try:
        if not path.resolve().is_relative_to(project_dir.resolve()):
            return []
        doc = json.loads(path.read_text())
        if not isinstance(doc, dict) or not isinstance(doc.get("words"), list):
            return []
        return [(w["start"], w["w"][:80]) for w in doc["words"]
                if isinstance(w, dict) and type(w.get("start")) in (int, float)
                and isinstance(w.get("w"), str)]
    except (OSError, ValueError, RuntimeError):
        return []


def analyse(song: Path, project_dir: Path, ui_root: Path | None = None) -> dict[str, Any]:
    """The sung words with their times: ``{model, seconds, words: [{w, start, end}]}``.

    Read from the project's cache when this exact file was heard before,
    otherwise transcribed now (about a minute for a three-minute song).
    Raises RuntimeError with a sentence the AD can pass on."""
    cache = Path(project_dir) / CACHE_DIR / f"words-{_digest(song)}-v{VERSION}.json"
    if cache.is_file():
        try:
            return json.loads(cache.read_text())
        except (OSError, json.JSONDecodeError):
            pass    # a damaged cache file: transcribe again
    info = tool(ui_root)
    if not info["ok"]:
        raise RuntimeError(info["message"])
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sb-words-") as tmp:
        out = Path(tmp) / "words.json"
        try:
            run = subprocess.run([info["python"], str(DRIVER), str(song), str(out)],
                                 capture_output=True, text=True, timeout=TIMEOUT, env=dict(os.environ))
        except subprocess.TimeoutExpired:
            raise RuntimeError("Hearing the words of the song took too long and was stopped.") from None
        if run.returncode != 0 or not out.is_file():
            lines = [l for l in (run.stderr or run.stdout or "").strip().splitlines() if l.strip()]
            raise RuntimeError("The words of the song could not be heard: "
                               + (lines[-1] if lines else "Whisper stopped without a result"))
        doc = json.loads(out.read_text())
    doc["file"] = song.name
    tmp_cache = cache.with_suffix(".tmp")
    tmp_cache.write_text(json.dumps(doc, separators=(",", ":")))
    tmp_cache.replace(cache)
    return doc


def _norm(word: str) -> str:
    return re.sub(r"[^a-z0-9]", "", word.lower())


def _tokens(text: str) -> list[str]:
    return [t for t in (_norm(w) for w in re.split(r"\s+", text or "")) if t]


def _role(shot: dict[str, Any], board: dict[str, Any]) -> tuple[str, str]:
    """Who performs this scene's stretch and the words they are given:
    ("sings", line), ("choir", words), ("cast", line) for a line that is not
    sung to the song, or ("", "") for a scene with no words."""
    line = " ".join(str(shot.get("dialogue") or "").split())
    if line:
        return ("sings" if song_sync.window(shot, board) else "cast"), line
    by = song_sync.vocal_by(shot)
    if by:
        return "choir", " ".join(str(shot.get("songVocalWords") or "").split())
    return "", ""


def _share_heard(line: list[str], heard: list[str]) -> float:
    """How much of *line* is among *heard*, in order (0..1)."""
    if not line:
        return 1.0
    blocks = difflib.SequenceMatcher(None, line, heard, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks) / len(line)


def _where_sung(line: list[str], words: list[dict[str, Any]], near: float) -> tuple[float, float] | None:
    """Where in the song *line* is heard, as (start, end), or None. A chorus
    repeats its lines, so of the places it is heard best, the one nearest *near*."""
    if len(line) < 2:
        return None    # one word ("Saved!") is everywhere in a chorus
    toks = [_norm(w["w"]) for w in words]
    n = len(line)
    found = []
    for i in range(len(toks)):
        if toks[i] != line[0] and (toks[i] != line[1] or (i and toks[i - 1] == line[0])):
            continue    # a line is found from its first word, or its second if Whisper missed the first
        window = toks[i:i + n + 1]
        matcher = difflib.SequenceMatcher(None, line, window, autojunk=False)
        hits = [i + b.b + k for b in matcher.get_matching_blocks() for k in range(b.size)]
        if hits and len(hits) / n >= 0.75 and hits[0] == i:
            found.append((len(hits), words[hits[0]]["start"], words[hits[-1]]["end"]))
    if not found:
        return None
    # The most complete match ("Can I get a reboot?" is not the "Can I get a
    # high five?" before it), then of equals the nearest.
    _, start, end = min(found, key=lambda f: (-f[0], abs(f[1] - near)))
    return start, end


def report(analysis: dict[str, Any], board: dict[str, Any]) -> str:
    """The sung-words report for one AD turn."""
    words = [w for w in analysis.get("words") or [] if isinstance(w, dict) and str(w.get("w") or "").strip()]
    seconds = float(analysis.get("seconds") or 0)
    shots = board.get("shots") or []
    lines = [
        f"SUNG WORDS REPORT — {analysis.get('file') or 'the soundtrack'}, {_clock(seconds)} long, "
        f"{len(words)} words heard ({analysis.get('model') or 'Whisper'}).",
        "Heard from the audio with Whisper, no lyric sheet given. Times are m:ss.s from the start of the "
        "song, the same clock as a scene's cutStart. Whisper can mishear a word, often misses a backing "
        "choir's short echoes, and sometimes stretches a word back to the end of the word before (a "
        "two-second \"I've\"): where a word looks far too long, its true start is near its end.",
    ]
    if not words:
        lines.append("No sung words were heard in this soundtrack.")
        return "\n".join(lines)

    cut = 0.0
    problems: list[str] = []
    lines.append("")
    lines.append("SCENES (number, stretch of the song, who performs it, its words → the words sung there):")
    for i, shot in enumerate(shots, 1):
        start = song_sync.cut_start(shot.get("id") or "", board) or 0.0
        kept = song_sync.kept_frames(shot, board) / song_sync.FPS
        end = start + kept
        cut = max(cut, end)
        mid = lambda w: (w["start"] + w["end"]) / 2
        inside = [w for w in words if start <= mid(w) < end]
        near = [w for w in words if start - SLACK <= mid(w) < end + SLACK]
        heard = " ".join(f"{w['w']}@{_clock(w['start'])}" for w in inside) or "(no words)"
        role, text = _role(shot, board)
        who = {"sings": f'sings "{text}"', "choir": f'choir sings "{text}"',
               "cast": f'says "{text}" (not sung to the song)'}.get(role, "no words")
        verdict = ""
        if role == "sings":
            share = _share_heard(_tokens(text), [_norm(w["w"]) for w in near])
            if share < MATCH_SHARE:
                found = _where_sung(_tokens(text), words, start)
                verdict = (" — DOES NOT MATCH: its line is sung at "
                           f"{_clock(found[0])}–{_clock(found[1])}" if found else
                           " — DOES NOT MATCH: its line was not heard anywhere in the song")
                problems.append(f"scene {i}")
            elif share < 1:
                verdict = f" — {round(share * 100)}% of its line heard here (Whisper misses some words)"
            first = next((w for w in inside), None)
            clip_start = start - song_sync.trim_start(shot)
            if first and first["start"] - clip_start > 1.5 and not shot.get("dialogueAt"):
                verdict += (f" — the singing starts {first['start'] - clip_start:.1f}s into the scene; "
                            "consider dialogueAt")
        elif role == "choir" and not inside:
            verdict = " — no words heard here (choir echoes are often not transcribed; not proof of a problem)"
        lines.append(f"Scene {i} {_clock(start)}–{_clock(end)}: {who} → {heard}{verdict}")

    after = [w for w in words if (w["start"] + w["end"]) / 2 >= cut]
    lines.append("")
    lines.append(f"The scenes run to {_clock(cut)}; the song is {_clock(seconds)} long"
                 + (f", so {_clock(seconds - cut)} of it has no scene." if seconds - cut > 0.5 else
                    f", so the scenes run {_clock(cut - seconds)} past its end." if cut - seconds > 0.5 else "."))
    if after:
        lines.append("Sung after the last scene ends: "
                     + " ".join(f"{w['w']}@{_clock(w['start'])}" for w in after[:60]))
    lines.append("Scenes whose line is not sung in their stretch: "
                 + (", ".join(problems) if problems else "none") + ".")
    return "\n".join(lines)
