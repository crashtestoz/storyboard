"""Small cached poster frames for reference-video pickers."""
from __future__ import annotations

import hashlib
import math
import os
import subprocess
import tempfile
import threading
from pathlib import Path

_WORKERS = threading.BoundedSemaphore(3)


def thumbnail(source: Path, cache_dir: Path | None = None) -> Path:
    """Cache by source path, size and modification time; never modify the clip."""
    source = source.resolve()
    stat = source.stat()
    key = hashlib.sha256(f"{source}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()
    cache = cache_dir or Path(tempfile.gettempdir()) / "storyboard-video-thumbnails"
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"{key}.jpg"
    if target.is_file():
        return target
    with _WORKERS:
        if target.is_file():
            return target
        seek = 1.0  # Avoid black lead-in frames in music-video intros.
        try:
            result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "default=noprint_wrappers=1:nokey=1", str(source)],
                                    capture_output=True, text=True, timeout=10)
            duration = float(result.stdout.strip())
            if math.isfinite(duration) and duration > 0:
                seek = min(1.0, duration / 2)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        fd, name = tempfile.mkstemp(suffix=".jpg", dir=cache)
        os.close(fd)
        temporary = Path(name)
        try:
            for at in (seek, 0):
                try:
                    result = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-ss", str(at),
                                             "-i", str(source), "-map", "0:v:0", "-frames:v", "1", "-an",
                                             "-vf", "scale=480:320:force_original_aspect_ratio=decrease",
                                             "-q:v", "3", str(temporary)], capture_output=True, timeout=20)
                except FileNotFoundError as exc:
                    raise ValueError("FFmpeg is required for video thumbnails") from exc
                except subprocess.TimeoutExpired as exc:
                    raise ValueError("Video thumbnail generation timed out") from exc
                if result.returncode == 0 and temporary.is_file() and temporary.stat().st_size:
                    temporary.replace(target)
                    return target
            raise ValueError("Could not extract a thumbnail from this video")
        finally:
            temporary.unlink(missing_ok=True)
