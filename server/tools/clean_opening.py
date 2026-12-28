"""Take the scrap of voice H3 leaves before a line out of a clip's opening.

Run by server/opening_voice.py with the Python in vendor/listener/.venv
(Demucs and PyTorch), never by Storyboard's own Python:

    clean_opening.py <jobs.json> <results.json>

Jobs are ``[{"clip", "out"}]``. Each clip's first seconds are split into voice
and everything else. When the voice opens with a scrap (see ``scrap_end``),
the clip's whole sound is written to ``out`` with only that much of the voice
taken away, so its rain or music plays on underneath. Results are, in the
same order, ``{"end": seconds}`` (0: nothing to remove, no file written) or
``{"error": text}``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import warnings

MODEL = "htdemucs_6s"
RATE = 44100
STEP = 0.01               # seconds per level
OPENING = 3.0             # how much of the clip is listened to
STARTS_BY = 0.15          # a scrap is there from the start of the clip,
ENDS_BY = 0.7             # is over this soon,
GAP = 0.3                 # and has at least this long without a voice after it
VOICE_DB = -35.0
DROP_DB = 13.0            # "without a voice": this far below the scrap's peak,
QUIET_DB = (-45.0, -28.0) # but between these; an echo of the scrap may remain
GONE_DB = -60.0
FADE = 0.03


def scrap_end(levels: list[float]) -> float:
    """Where the opening scrap of voice is over, in seconds, or 0 for none.
    *levels* is the voice in dB, every STEP. A line that simply starts early
    runs on past ENDS_BY without such a gap, and is left alone."""
    near, gap = round(ENDS_BY / STEP), round(GAP / STEP)
    if max(levels[:round(STARTS_BY / STEP)], default=-120.0) < VOICE_DB:
        return 0.0
    quiet = min(QUIET_DB[1], max(QUIET_DB[0], max(levels[:near]) - DROP_DB))
    for at in range(1, near + 1):
        after = levels[at:at + gap]
        if len(after) == gap and max(after) < quiet:
            # Take the echo along: to where the voice is gone, or at its lowest.
            gone = next((n for n, level in enumerate(after) if level < GONE_DB), after.index(min(after)))
            return round((at + gone) * STEP, 2)
    return 0.0


def main(jobs_path: str, results_path: str) -> int:
    warnings.filterwarnings("ignore")
    import numpy as np
    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    model = get_model(MODEL).eval()
    voice = model.sources.index("vocals")

    def clean(clip: str, out: str) -> float:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", clip, "-vn", "-af", "aresample=async=1:first_pts=0",
             "-ac", "2", "-ar", str(RATE), "-f", "f32le", "-"], capture_output=True, check=True).stdout
        sound = np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).T.copy()
        opening = torch.from_numpy(sound[:, :round(OPENING * RATE)])
        ref = opening.mean(0)
        scale = float(ref.std()) or 1.0
        with torch.no_grad():
            stems = apply_model(model, ((opening - ref.mean()) / scale)[None], device="cpu",
                                split=True, overlap=0.25, progress=False)[0]
        spoken = (stems[voice] * scale).numpy()
        hop = round(STEP * RATE)
        blocks = spoken.shape[1] // hop
        power = (spoken[:, :blocks * hop].reshape(2, blocks, hop) ** 2).mean(axis=(0, 2))
        end = scrap_end([float(v) for v in 10 * np.log10(power + 1e-12)])
        if not end:
            return 0.0
        stop, fade = round(end * RATE), round(FADE * RATE)
        keep = np.concatenate([np.ones(stop), np.linspace(1, 0, fade)]).astype(np.float32)
        sound[:, :len(keep)] -= spoken[:, :len(keep)] * keep
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", "-",
                        "-c:a", "pcm_s16le", "-f", "wav", out], input=sound.T.tobytes(), check=True)
        return end

    results = []
    for job in json.load(open(jobs_path)):
        try:
            results.append({"end": clean(job["clip"], job["out"])})
        except Exception as exc:  # noqa: BLE001 — one bad clip must not lose the others
            results.append({"error": str(exc)[:200]})
    with open(results_path, "w") as f:
        json.dump(results, f)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        sys.exit(64)
    sys.exit(main(sys.argv[1], sys.argv[2]))
