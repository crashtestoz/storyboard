"""Write down the words sung in a song, each with its time.

Run by server/song_words.py with the Python in vendor/.venv (faster-whisper),
never by Storyboard's own Python:

    song_words.py <song file> <out.json>

Writes {"model", "seconds", "words": [{"w", "start", "end"}]}. No lyric sheet
is given to the model on purpose: with one, Whisper "hears" the lyrics over
an instrumental stretch too, and a scene laid out on that sings to nothing.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

MODEL = "small"


def main(song: str, out: str) -> int:
    warnings.filterwarnings("ignore")
    from faster_whisper import WhisperModel

    print(f"[INFO] loading Whisper {MODEL}", flush=True)
    model = WhisperModel(MODEL, device="cpu", compute_type="int8")
    print("[INFO] listening for the words", flush=True)
    segments, info = model.transcribe(song, language="en", vad_filter=False, word_timestamps=True)
    words = [{"w": w.word.strip(), "start": round(w.start, 2), "end": round(w.end, 2)}
             for s in segments for w in (s.words or []) if w.word.strip()]
    doc = {"model": f"faster-whisper {MODEL}", "seconds": round(float(info.duration), 3), "words": words}
    Path(out).write_text(json.dumps(doc, separators=(",", ":")))
    print(f"[INFO] done: {len(words)} words", flush=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        sys.exit(64)
    sys.exit(main(sys.argv[1], sys.argv[2]))
