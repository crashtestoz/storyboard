"""Split a song into its instruments and measure how loud each is over time.

Run by server/listen.py with the Python in vendor/listener/.venv (Demucs and
PyTorch; setup/install-listener.sh), never by Storyboard's own Python:

    listen_song.py <song file> <out.json>

Demucs' six-source model gives vocals, drums, bass, guitar, piano and "other"
(every instrument it has no track for: horns, strings, organ, synths). This
writes each track's level every HOP seconds and nothing else; what the levels
mean (where a sound plays, which scene sits on it) is worked out in
server/listen.py, which needs no numpy and is tested without this model.

Runs on the CPU: the model has a convolution PyTorch's Metal backend refuses
("Output channels > 65536 not supported"). A three-minute song takes about
45 seconds, once; the result is cached next to the project.
"""

from __future__ import annotations

import json
import subprocess
import sys
import warnings
from pathlib import Path

MODEL = "htdemucs_6s"
RATE = 44100
HOP = 0.1
# Half an hour of stereo float audio is 1.2 GB in memory before the model
# even starts; no song is that long, and a mistaken file should fail fast.
MAX_SECONDS = 30 * 60


def main(song: str, out: str) -> int:
    warnings.filterwarnings("ignore")
    import numpy as np
    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    print("[INFO] reading the song", flush=True)
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", song, "-vn", "-ac", "2", "-ar", str(RATE), "-f", "f32le", "-"],
        capture_output=True)
    if decoded.returncode != 0 or not decoded.stdout:
        print("[ERROR] ffmpeg could not read the song: "
              + decoded.stderr.decode(errors="replace").strip()[-300:], file=sys.stderr)
        return 2
    samples = np.frombuffer(decoded.stdout, dtype=np.float32).reshape(-1, 2)
    seconds = len(samples) / RATE
    if seconds < 1:
        print("[ERROR] the song is shorter than a second", file=sys.stderr)
        return 2
    if seconds > MAX_SECONDS:
        print(f"[ERROR] the song runs {seconds / 60:.0f} minutes; the limit is {MAX_SECONDS // 60}", file=sys.stderr)
        return 2
    wav = torch.from_numpy(samples.T.copy())

    print(f"[INFO] separating {seconds:.0f}s of audio into instruments", flush=True)
    model = get_model(MODEL).eval()
    # Demucs' own normalisation (demucs/separate.py).
    ref = wav.mean(0)
    scale = float(ref.std()) or 1.0
    with torch.no_grad():
        stems = apply_model(model, ((wav - ref.mean()) / scale)[None], device="cpu",
                            split=True, overlap=0.25, progress=False)[0]
    stems = stems * scale + ref.mean()

    hop = int(RATE * HOP)
    frames = wav.shape[1] // hop

    def level(track) -> list[float]:
        """RMS over both channels, per hop."""
        x = track[:, : frames * hop].reshape(2, frames, hop)
        return [round(float(v), 5) for v in (x ** 2).mean(dim=(0, 2)).sqrt()]

    doc = {
        "model": MODEL, "seconds": round(seconds, 3), "hop": HOP,
        "mix": level(wav),
        "stems": {name: level(stems[i]) for i, name in enumerate(model.sources)},
    }
    Path(out).write_text(json.dumps(doc, separators=(",", ":")))
    print("[INFO] done", flush=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        sys.exit(64)
    sys.exit(main(sys.argv[1], sys.argv[2]))
