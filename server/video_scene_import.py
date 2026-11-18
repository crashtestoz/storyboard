"""Split a source video into reviewed, renderable storyboard shots using FFmpeg."""
from __future__ import annotations

import math
import copy
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

from .video_recreation import enabled as video_recreation_enabled
from .store import default_shot

FPS = 24
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
IMPORT_LOCK = threading.Lock()
MAX_SHOTS = 400
# h3.c rounds video references DOWN to 17n+5 before validating audio.
# 48 physical frames become 39; the first audio-safe grid point is 56.
MIN_REFERENCE_FRAMES = 56
MAX_REFERENCE_FRAMES = 345  # last grid point within the 15-second audio limit


def _run(argv: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ValueError("Install FFmpeg and ffprobe to import scenes from video") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Video processing timed out; use a shorter reference video") from exc
    if result.returncode:
        raise ValueError("Video processing failed: " + result.stderr[-1500:])
    return result


def source_file(store, slug: str, path: str) -> Path:
    if not isinstance(path, str) or not path:
        raise ValueError("Choose a reference video first")
    source = (store.data_dir / path).resolve()
    try:
        source.relative_to(store.project_dir(slug).resolve())
    except ValueError as exc:
        raise ValueError("Choose a video from this project or copy it here through the library") from exc
    if not source.is_file() or source.suffix.lower() not in VIDEO_EXTS:
        raise ValueError("Reference video not found or unsupported video format")
    return source


def fingerprint(source: Path) -> str:
    stat = source.stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def video_info(source: Path) -> dict:
    import json
    result = _run(["ffprobe", "-v", "error", "-show_entries",
                   "format=duration:stream=codec_type,duration", "-of", "json", str(source)])
    info = json.loads(result.stdout)
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    if not video:
        raise ValueError("The reference file has no video stream")
    raw_duration = video.get("duration")
    if raw_duration in (None, "N/A"):
        raw_duration = info.get("format", {}).get("duration")
    try:
        duration = float(raw_duration)
    except (TypeError, ValueError) as exc:
        raise ValueError("Cannot read the reference video's duration") from exc
    if not math.isfinite(duration) or not 2 <= duration <= 1800:
        raise ValueError("Choose a video between 2 seconds and 30 minutes long")
    return {"duration": duration, "hasAudio": any(s.get("codec_type") == "audio" for s in info["streams"])}


def reference_frame_count(content_frames: int, frame_rule) -> int:
    frames = frame_rule.snap(max(MIN_REFERENCE_FRAMES, content_frames))
    if frames > MAX_REFERENCE_FRAMES:
        raise ValueError("A video-with-audio reference exceeds H3's supported frame grid; preview shorter scenes")
    return frames


def write_reference_clip(source: Path, output: Path, start: int, end: int,
                         frames: int, has_audio: bool) -> None:
    """Extract on the normalized timeline and pad to a complete H3 frame chunk."""
    args = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(source), "-map", "0:v:0"]
    args += ["-map", "0:a:0?"] if has_audio else ["-an"]
    video_filter = (f"fps=24,trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS,"
                    "scale=w='min(1280,iw)':h=-2,tpad=stop_mode=clone:stop_duration=3")
    args += ["-vf", video_filter, "-frames:v", str(frames), "-t", f"{frames / FPS:.12f}",
             "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p"]
    if has_audio:
        args += ["-c:a", "aac", "-b:a", "128k", "-ar", "32000", "-ac", "2", "-af",
                 f"atrim=start={start / FPS:.12f}:end={end / FPS:.12f},asetpts=PTS-STARTPTS,apad"]
    args += ["-movflags", "+faststart", str(output)]
    _run(args)


def split_ranges(total: int, cuts: list[int], maximum: int, minimum: int = 1) -> list[tuple[int, int]]:
    """Frame boundaries cover the source exactly, keeping cuts where possible."""
    if total < 1 or minimum < 1 or not minimum <= maximum <= 360:
        raise ValueError("Use a maximum shot length between 4 and 15 seconds")
    boundaries = [0]
    for cut in sorted(set(cuts)):
        if cut - boundaries[-1] >= minimum and total - cut >= minimum:
            boundaries.append(cut)
    boundaries.append(total)
    result = []
    for start, end in zip(boundaries, boundaries[1:]):
        count = math.ceil((end - start) / maximum)
        # Equal subdivisions avoid a very short tail after a long take.
        edges = [start + round((end - start) * i / count) for i in range(count + 1)]
        result.extend(zip(edges, edges[1:]))
    if len(result) > MAX_SHOTS:
        raise ValueError(f"This would create more than {MAX_SHOTS} shots; raise the cut threshold or grouping length, or use a shorter video")
    return result


def plan_import(store, slug: str, payload: dict, frame_rule, emit=lambda event: None) -> dict:
    if not video_recreation_enabled(store.load(slug)):
        raise ValueError("Enable Video recreation in the project sidebar before importing video scenes")
    source = source_file(store, slug, payload.get("path"))
    before = fingerprint(source)
    info = video_info(source)
    try:
        maximum = float(payload.get("maxSeconds", 8))
        threshold = float(payload.get("threshold", .15))
        minimum_seconds = float(payload.get("minSceneSeconds", 0))
    except (ValueError, TypeError) as exc:
        raise ValueError("Scene length, grouping length and cut threshold must be numbers") from exc
    mode = payload.get("mode", "cuts")
    if not math.isfinite(maximum) or not 4 <= maximum <= 15:
        raise ValueError("Use a maximum shot length between 4 and 15 seconds")
    if mode not in ("cuts", "fixed") or not math.isfinite(threshold) or not .01 <= threshold <= .9:
        raise ValueError("Choose cut detection or fixed-length splitting, with a threshold from 0.01 to 0.9")
    if not math.isfinite(minimum_seconds) or not 0 <= minimum_seconds <= 2:
        raise ValueError("Group shots shorter than 0–2 seconds; 0 preserves every detected cut")
    emit({"type": "progress", "message": "Reading video and finding scene boundaries…"})
    cuts = []
    leading_black_frames = 0
    if mode == "cuts":
        result = _run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(source),
                       "-map", "0:v:0", "-an", "-vf",
                       f"fps=24,scale=320:-2,blackdetect=d=0.04:pix_th=0.05,select='gt(scene,{threshold})',showinfo",
                       "-fps_mode", "vfr", "-f", "null", "-"])
        cuts = [round(float(t) * FPS) for t in re.findall(r"pts_time:([0-9.]+)", result.stderr)]
        # Retain a deliberate black intro with the first visible shot rather
        # than turning its end into a separate sub-second black scene.
        black_intro = re.search(r"black_start:0(?:\.0+)?\s+black_end:([0-9.]+)", result.stderr)
        if black_intro:
            leading_black_frames = round(float(black_intro.group(1)) * FPS)
            cuts = [cut for cut in cuts if cut > leading_black_frames]
    total = round(info["duration"] * FPS)
    cuts = sorted({cut for cut in cuts if 0 < cut < total})
    ranges = split_ranges(total, cuts, min(MAX_REFERENCE_FRAMES, round(maximum * FPS)), max(1, round(minimum_seconds * FPS)))
    retained = {start for start, _ in ranges if start in cuts}
    if before != fingerprint(source):
        raise ValueError("The source video changed during analysis; preview it again")
    segments = []
    for start, end in ranges:
        reference_frames = reference_frame_count(end - start, frame_rule)
        frames = reference_frames
        if frames > 362:
            raise ValueError("A planned shot exceeds H3's maximum render length; choose a shorter maximum")
        segments.append({"startFrame": start, "endFrame": end, "frames": frames,
                         "trimOut": frames - (end - start), "referenceFrames": reference_frames})
    return {"id": uuid.uuid4().hex, "path": str(source.relative_to(store.data_dir.resolve())),
            "fingerprint": before, "duration": info["duration"], "totalFrames": total,
            "fps": FPS, "mode": mode, "threshold": threshold, "minSceneSeconds": minimum_seconds,
            "leadingBlackFrames": leading_black_frames, "detectedCuts": len(cuts),
            "groupedCuts": len(cuts) - len(retained), "segments": segments}


def create_scenes(store, slug: str, payload: dict, frame_rule, emit=lambda event: None,
                  is_busy=lambda: False) -> dict:
    """Create references first, then append shots to the latest board in one save."""
    if not IMPORT_LOCK.acquire(blocking=False):
        raise RuntimeError("Another video import is running; wait for it to finish")
    try:
        return _create_scenes(store, slug, payload, frame_rule, emit, is_busy)
    finally:
        IMPORT_LOCK.release()


def scene_direction_defaults():
    return ("Camera Direction & Framing: Match this clip's shot size, angle, crop and camera movement in <Video 1>.\n\n"
            "Clothing / Appearance: Apply the selected Cast appearance attributes only to their corresponding visible lead performers. Retain the reference clothing and other unchecked attributes.\n\n"
            "Setting: Use only the location, objects and background people visible in this reference clip.\n\n"
            "Pose / Action: Follow this clip's visible actions, gaze, gestures and expressions.\n\n"
            "Performance: Follow the scene's singing setting; instrumental music alone does not imply visible singing.")


def clean_scene_directions(payload, segments, board):
    values = payload.get("sceneDirections", [])
    if not isinstance(values, list) or len(values) > len(segments):
        raise ValueError("Invalid per-scene directions")
    starts = {segment[0] for segment in segments}
    cast = {c['id'] for c in board.get('characters', [])}
    result = {}
    for value in values:
        if not isinstance(value, dict) or type(value.get('startFrame')) is not int or value['startFrame'] not in starts or value['startFrame'] in result:
            raise ValueError("Scene directions must match the preview's unique start frames")
        direction = {}
        if 'prompt' in value:
            if not isinstance(value['prompt'], str) or len(value['prompt']) > 12000:
                raise ValueError("Each scene prompt must be text up to 12000 characters")
            if value['prompt'].strip():
                direction['prompt'] = value['prompt'].strip()
        if 'followReferenceSinging' in value:
            if type(value['followReferenceSinging']) is not bool:
                raise ValueError("Each scene's singing setting must be on or off")
            direction['followReferenceSinging'] = value['followReferenceSinging']
        if 'characterIds' in value:
            ids = value['characterIds']
            if not isinstance(ids, list) or any(not isinstance(cid, str) or cid not in cast for cid in ids):
                raise ValueError("Scene Cast must use this project's existing characters")
            direction['characterIds'] = list(dict.fromkeys(ids))
        result[value['startFrame']] = direction
    return result


def _create_scenes(store, slug, payload, frame_rule, emit, is_busy):
    plan = payload.get("plan") or {}
    import_id = plan.get("id", "")
    if not isinstance(import_id, str) or not re.fullmatch(r"[a-f0-9]{32}", import_id):
        raise ValueError("Preview the video before creating scenes")
    board = store.load(slug)
    if not video_recreation_enabled(board):
        raise ValueError("Enable Video recreation in the project sidebar before importing video scenes")
    prior = [s["id"] for s in board["shots"] if (s.get("sourceVideo") or {}).get("importId") == import_id]
    if prior:
        return {"slug": slug, "board": board, "shotIds": prior}
    if is_busy():
        raise RuntimeError("Wait for the active render to finish before importing video scenes")
    source = source_file(store, slug, plan.get("path"))
    if fingerprint(source) != plan.get("fingerprint"):
        raise ValueError("The reference video changed; preview the split again")
    info = video_info(source)
    total = round(info["duration"] * FPS)
    segments = plan.get("segments")
    if not isinstance(segments, list) or not 1 <= len(segments) <= MAX_SHOTS:
        raise ValueError("The split plan must contain 1–400 scenes")
    cursor = 0
    validated = []
    for segment in segments:
        if not isinstance(segment, dict):
            raise ValueError("Invalid split boundaries; preview the video again")
        start, end = segment.get("startFrame"), segment.get("endFrame")
        if type(start) is not int or type(end) is not int or start != cursor or not 1 <= end - start <= 360 or end > total:
            raise ValueError("Invalid split boundaries; preview the video again")
        frames = reference_frame_count(end - start, frame_rule)
        if frames > 362:
            raise ValueError("A scene exceeds H3's maximum render length")
        validated.append((start, end, frames))
        cursor = end
    if cursor != total:
        raise ValueError("The split must cover the complete video")
    directions = clean_scene_directions(payload, validated, board)
    template_id = payload.get("templateShotId")
    if template_id and not any(s["id"] == template_id for s in board["shots"]):
        raise ValueError("The template scene no longer exists")
    # These subdirectories keep each import self-contained and avoid filename collisions.
    dest = (store.refs_dir(slug) / f"video-scenes-{import_id}").resolve()
    if dest.exists():
        raise ValueError("Reference files for this import already exist; preview the video again")
    dest.parent.mkdir(parents=True, exist_ok=True)
    committed = False
    moved = False
    try:
        with tempfile.TemporaryDirectory(prefix=".video-import-", dir=store.project_dir(slug)) as tmp:
            staging = Path(tmp) / "refs"
            staging.mkdir()
            refs = []
            for i, (start, end, frames) in enumerate(validated, 1):
                emit({"type": "progress", "message": f"Preparing scene {i} of {len(validated)}…",
                      "current": i, "total": len(validated)})
                target_frames = end - start
                reference_frames = frames
                name = f"scene-{i:03}.mp4"
                output = staging / name
                write_reference_clip(source, output, start, end, reference_frames, info["hasAudio"])
                if output.stat().st_size > 32 * 1024 * 1024:
                    raise ValueError("A split clip exceeds 32 MB; choose shorter scenes")
                # A source thumbnail makes the imported shot identifiable before rendering.
                _run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-ss", str(min(1.0, target_frames / FPS / 2)), "-i", str(output),
                      "-frames:v", "1", "-vf", "scale=320:-2", str(staging / f"scene-{i:03}.jpg")])
                refs.append(name)
            if fingerprint(source) != plan["fingerprint"]:
                raise ValueError("The source video changed; preview it again")
            if is_busy():
                raise RuntimeError("A render started during import; finish it and retry")
            emit({"type": "progress", "message": "Saving the new scenes…"})
            board = store.load(slug)
            template = next((s for s in board["shots"] if s["id"] == template_id), None)
            if template_id and not template:
                raise ValueError("The template scene was removed during import")
            if not video_recreation_enabled(board):
                raise ValueError("Video recreation was disabled during import; enable it and preview again")
            # Recheck Cast against the latest project after media preparation.
            directions = clean_scene_directions(payload, validated, board)
            shots = []
            for i, ((start, end, frames), name) in enumerate(zip(validated, refs), 1):
                shot = default_shot(board.get("defaults"))
                rel = str((dest / name).relative_to(store.data_dir.resolve()))
                shot.update(title=f"Video scene {i:02}", frames=frames, trimOut=(frames - (end - start)) / FPS,
                            prompt=((template or {}).get("prompt") if payload.get("copyTemplatePrompt") is True else None) or scene_direction_defaults(),
                            followReferenceSinging=False,
                            recreationAdapter=(template or {}).get("recreationAdapter", ""),
                            recreationStrength=(template or {}).get("recreationStrength", 1.0),
                            castIdentityScope=(template or {}).get("castIdentityScope", "full"),
                            castIdentityParts=copy.deepcopy((template or {}).get("castIdentityParts")),
                            characterIds=list((template or {}).get("characterIds") or []),
                            referenceImages=copy.deepcopy((template or {}).get("referenceImages") or []),
                            referenceVideos=[{"kind": "upload", "path": rel, "url": "/media/" + rel, "label": name}],
                            thumb="/media/" + str((dest / f"scene-{i:03}.jpg").relative_to(store.data_dir.resolve())),
                            sourceVideo={"path": plan["path"], "startFrame": start, "endFrame": end,
                                         "fps": FPS, "importId": import_id, "timingVersion": 2,
                                         **({"referencePaddedToFrames": frames} if end - start != frames else {})})
                shot.update(directions.get(start, {}))
                shots.append(shot)
            shutil.move(str(staging), str(dest))
            moved = True
            board["shots"].extend(shots)
            board = store.save(slug, board)
            committed = True
            return {"slug": slug, "board": board, "shotIds": [s["id"] for s in shots]}
    finally:
        if moved and not committed:
            shutil.rmtree(dest, ignore_errors=True)
