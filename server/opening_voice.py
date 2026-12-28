"""Take the scrap of voice H3 leaves before a line out of scenes with background sound.

H3 often opens a spoken scene with a fraction of a second of voice-like noise,
then waits, then says the line. When the scene has no other sound the cut just
silences that moment (assemble.stray_sounds). Rain or music under it would drop
out too, so here the voice is split from the rest and only the voice removed.

The splitting is Demucs in the optional listener add-on (see listen.py), run by
``tools/clean_opening.py`` once for all the clips of a cut: a second or so each.
Results are cached in the project by the clip's content.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from . import listen

DRIVER = Path(__file__).resolve().parent / "tools" / "clean_opening.py"
#: Part of the cache name: raise it when the driver's output changes.
VERSION = 1


def clean(clips: list[Path], cache: Path, ui_root: Path | None = None) -> tuple[dict[str, tuple[Path, float]], str]:
    """``({clip: (sound file to use instead, where the scrap ended)}, problem)``.
    Clips with nothing to remove are not in it. *problem* says why some could
    not be checked, or is empty; it never stops the cut."""
    base = {str(clip): cache / f"opening-{listen._digest(clip)}-v{VERSION}" for clip in clips}

    def cached(stem: Path) -> float | None:
        try:
            end = float(json.loads(stem.with_suffix(".json").read_text())["end"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return end if not end or stem.with_suffix(".wav").is_file() else None

    todo = [clip for clip, stem in base.items() if cached(stem) is None]
    problem = ""
    if todo:
        info = listen.tool(ui_root)
        problem = _run(todo, base, cache, info) if info["ok"] else info["message"]
    found = {clip: (stem.with_suffix(".wav"), end) for clip, stem in base.items() if (end := cached(stem))}
    return found, problem


def _run(todo: list[str], base: dict[str, Path], cache: Path, info: dict) -> str:
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".opening-", dir=cache) as tmp:
        jobs, results = Path(tmp) / "jobs.json", Path(tmp) / "results.json"
        outs = [Path(tmp) / f"{n}.wav" for n in range(len(todo))]
        jobs.write_text(json.dumps([{"clip": c, "out": str(o)} for c, o in zip(todo, outs)]))
        try:
            run = subprocess.run([info["python"], str(DRIVER), str(jobs), str(results)],
                                 capture_output=True, text=True, timeout=120 + 20 * len(todo),
                                 env={**os.environ, "TORCH_HOME": info["models"]})
            done = json.loads(results.read_text()) if run.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return f"separating the voice failed ({type(exc).__name__})"
        if done is None:
            return "separating the voice failed: " + ((run.stderr or "").strip().splitlines() or ["no reason given"])[-1][:200]
        failed = 0
        for clip, out, result in zip(todo, outs, done):
            if "end" not in result:
                failed += 1
                continue
            if result["end"]:
                out.replace(base[clip].with_suffix(".wav"))
            base[clip].with_suffix(".json").write_text(json.dumps({"end": result["end"]}))
    return f"the voice could not be separated in {failed} scene(s)" if failed else ""
