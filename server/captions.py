"""SubRip (.srt) caption files the Storyboard AD writes for a music video (``write_captions``).

The AD supplies cues (a start time and the words, optionally an end); this
module does the arithmetic and the format, which a language model gets wrong:
times in any of the usual spellings, cues sorted, an end for every cue,
no overlaps, nothing past the song's end. The rules are the ones the GWEN
YouTube captions were made with (gwen-swipe-and-scroll/work/make_youtube_captions.py):
a line's caption starts on its first word and, without an end of its own,
stays up until just before the next one, at most ``MAX_LINE_SECONDS``;
bracketed cues such as "[Instrumental break]" mark the long stretches
without a vocal.
"""

from __future__ import annotations

import math
import re
from typing import Any

MAX_CUES = 400
MAX_LINE_SECONDS = 5.5
GAP_BEFORE_NEXT = 0.25
MIN_SECONDS = 0.3
_CLOCK = re.compile(r"\[?(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:[.,]\d+)?)\]?")


def parse_time(value: Any) -> float | None:
    """Seconds from 95.5, "95.5", "1:35.5", "01:35,500", "0:01:35.5" or "[01:35.50]"."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if 0 <= value and math.isfinite(value) else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        seconds = float(text)
        return seconds if 0 <= seconds and math.isfinite(seconds) else None
    except ValueError:
        pass
    m = _CLOCK.fullmatch(text)
    if not m:
        return None
    hours, minutes, seconds = m.group(1), int(m.group(2)), float(m.group(3).replace(",", "."))
    if seconds >= 60 or (hours and minutes >= 60):
        return None
    return int(hours or 0) * 3600 + minutes * 60 + seconds


def timestamp(seconds: float) -> str:
    ms = round(seconds * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _clock(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def build(cues: Any, song_end: Any = None) -> tuple[str | None, str, list[str]]:
    """(SRT text, one-line summary, notes) from the AD's cues; text is None,
    with the reason in notes, when there is nothing usable."""
    notes: list[str] = []
    end_of_song = parse_time(song_end)
    rows = []
    for cue in (cues if isinstance(cues, list) else [])[:MAX_CUES]:
        if not isinstance(cue, dict):
            continue
        start = parse_time(cue.get("start"))
        text = cue.get("text")
        if start is None or not isinstance(text, str) or not text.strip():
            continue
        lines = [" ".join(l.split()) for l in text.strip().splitlines() if l.strip()][:2]
        rows.append([start, parse_time(cue.get("end")), "\n".join(lines)])
    skipped = (len(cues) if isinstance(cues, list) else 0) - len(rows)
    if skipped > 0:
        notes.append(f"{skipped} caption(s) without a readable start time or words were left out.")
    if end_of_song is not None:
        late = [r for r in rows if r[0] >= end_of_song]
        if late:
            notes.append(f"{len(late)} caption(s) starting after the song ends were left out.")
        rows = [r for r in rows if r[0] < end_of_song]
    if not rows:
        return None, "", notes + ["No captions could be written: every cue needs a start time and words."]
    rows.sort(key=lambda r: r[0])
    out = []
    for i, (start, end, text) in enumerate(rows):
        nxt = rows[i + 1][0] if i + 1 < len(rows) else None
        if end is None or end <= start:
            if text.startswith("["):     # an instrumental stretch lasts until the next cue
                end = (nxt - GAP_BEFORE_NEXT if nxt is not None
                       else end_of_song if end_of_song is not None else start + MAX_LINE_SECONDS)
            else:
                end = start + MAX_LINE_SECONDS
                if nxt is not None:
                    end = min(end, nxt - GAP_BEFORE_NEXT)
            end = max(end, start + MIN_SECONDS)
        if nxt is not None:
            end = min(end, nxt)
        if end_of_song is not None:
            end = min(end, end_of_song)
        if round(end * 1000) <= round(start * 1000):
            notes.append(f"A caption at {_clock(start)} had no display time and was left out; check its timing.")
            continue
        out.append((start, end, text))
    if not out:
        return None, "", notes
    srt = "\n".join(f"{n}\n{timestamp(a)} --> {timestamp(b)}\n{t}\n" for n, (a, b, t) in enumerate(out, 1))
    sung = sum(1 for _, _, t in out if not t.startswith("["))
    summary = (f"{len(out)} captions ({sung} sung), {timestamp(out[0][0])[3:8]} to {timestamp(out[-1][1])[3:8]}")
    return srt, summary, notes
