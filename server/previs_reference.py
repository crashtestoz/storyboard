"""Build a photographic animatic from the shot's own staging and image references."""

import contextlib
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .llm import load_services, _strip_wrapping
from .backends.base import ShotPaths
from .backends.mflux_backend import MfluxStills, load_engines

ROOT = Path(__file__).resolve().parents[1]
VERSION = "reference-poses-1"


def action_beats(shot):
    override = shot.get("previsBeats")
    if override is not None:
        if (
            not isinstance(override, list)
            or not 1 <= len(override) <= 8
            or not all(
                isinstance(line, str) and line.strip() and len(line) <= 4000
                for line in override
            )
        ):
            raise ValueError("Enter one to eight nonempty action beats, one per line.")
        return override
    prompt = (shot.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("Add a visual prompt before generating a reference animatic.")
    sections = re.split(
        r"(?im)^\s*(?:pose\s*/\s*action|action)\s*:\s*", prompt, maxsplit=1
    )
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z@])", sections[-1].strip())
    count = min(3, len(sentences))
    return [
        " ".join(
            sentences[i * len(sentences) // count : (i + 1) * len(sentences) // count]
        )
        for i in range(count)
    ]


PLANNER = """Turn this single movie shot into three successive, drawable keyframes.
Return only a JSON array of three short strings. The opening reference already supplies the first frame.
For each later frame describe one visible instant: shot size and angle, subject position, hands,
feet, props and which objects remain stationary. Respect the exact action order, camera lock or
camera move, final pose, and left/right in the prompt. Show the pose attained at this instant.
Do not stage hypothetical actions used to explain the set, repeated opening poses, future actions,
extra people, or cutaways. Include enough information in each string to draw it independently."""


def planned_beats(board, shot, directory):
    literal = action_beats(shot)
    service_id = (board.get("defaults") or {}).get("llm")
    if shot.get("previsBeats") is not None or not service_id or service_id == "none":
        return literal
    service = load_services(ROOT).get(service_id)
    if service is None:
        return literal
    source = shot["prompt"]
    if shot.get("startRef"):
        # The opening photograph establishes the room. Setting prose can describe
        # hypothetical movement (e.g. how far someone *could* reach). Plan
        # movement from the action section and preserve the explicit camera.
        sections = re.split(
            r"(?im)^\s*(?:pose\s*/\s*action|action)\s*:", source, maxsplit=1
        )
        if len(sections) == 2:
            camera = re.split(r"(?im)^\s*setting\s*:", sections[0], maxsplit=1)[0]
            source = camera + "\nActions to stage, in order: " + sections[1]
    cache = directory / (
        "beats-" + key([PLANNER, source, service_id, service.model]) + ".json"
    )
    if cache.is_file():
        return json.loads(cache.read_text())
    try:
        reply = service.complete(PLANNER, source, timeout=45, max_tokens=900)
        beats = action_beats({"previsBeats": json.loads(_strip_wrapping(reply))})
    except (OSError, RuntimeError, ValueError, TypeError):
        return literal
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False) as f:
        json.dump(beats, f)
    Path(f.name).replace(cache)
    return beats


def media(ref, root):
    if not ref:
        return None
    if isinstance(ref, str):
        rel = ref
    elif ref.get("kind") == "chain":
        rel = ref.get("resolved")
    else:
        rel = ref.get("path") or ref.get("resolved")
    if not rel:
        raise ValueError(
            "The shot's reference frame is unresolved. Set an opening frame or resolve the chain first."
        )
    path = (root / rel).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError(f"Missing previs reference: {Path(rel).name}")
    return path


def file_key(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


def build(board, shot, project, work, size, frames, binary, gpu=contextlib.nullcontext):
    root = project.parent.resolve()
    engine = MfluxStills(load_engines(ROOT), ROOT / "server-config.json")
    available = [
        e
        for e in engine.engines.values()
        if e.references == "edit" and e.resolve_command()
    ]
    if not available:
        raise ValueError(
            "Reference animatics require an installed mflux image-edit engine. Choose C++ blockout for geometry previews."
        )
    selected = (board.get("defaults") or {}).get("stillsEngine")
    model = next((e for e in available if e.id == selected), available[0])
    picked = engine.resolve(model)
    directory = project / "previs" / key(shot["id"])
    directory.mkdir(parents=True, exist_ok=True)
    beats = planned_beats(board, shot, directory)
    start, end = (media(shot.get(k), root) for k in ("startRef", "endRef"))
    cast = [
        c
        for c in board.get("characters", [])
        if c["id"] in (shot.get("characterIds") or [])
    ]
    portraits = [
        (media(c["image"], root), c.get("name", "cast")) for c in cast if c.get("image")
    ]
    refs = [
        (media(r, root), r.get("tag") or r.get("role") or "scene reference")
        for r in shot.get("referenceImages") or []
    ]
    # With no opening frame, establish the set from an environment reference.
    refs.sort(
        key=lambda pair: (
            not re.search(r"environment|setting|location|house|room", pair[1], re.I)
        )
    )
    if not start and not portraits and not refs and not end:
        raise ValueError(
            "Add a start frame, cast portrait or scene reference for the photographic preview."
        )
    text = shot.get("prompt", "")
    direction = re.split(
        r"(?im)^\s*(?:pose\s*/\s*action|action)\s*:", text, maxsplit=1
    )[0].strip()
    if direction == text.strip():
        direction = ""
    photos = [start] if start else []
    template = (
        "Create one photographic movie frame. Preserve the referenced room layout, wardrobe and identity. "
        "Stage the visible action at the end of this beat. Use the camera direction for this moment. "
        "One view, no text or panels."
    )
    for idx, beat in enumerate(beats):
        base = start or (photos[0] if photos else None)
        inputs = (
            ([(base, "camera composition and set")] if base else []) + portraits + refs
        )
        # Give the edit engine the temporal context in words. Always anchor on the
        # original set, so errors from a generated panel do not accumulate.
        labels = []
        unique = []
        for path, label in inputs:
            if path not in unique:
                unique.append(path)
                labels.append(label)
        unique, labels = unique[: model.max_references], labels[: model.max_references]
        if not unique and end:
            unique, labels = [end], ["end frame and set"]
        shot_camera = (
            re.split(r"(?im)^\s*setting\s*:", direction)[0] if base else direction
        )
        identity = " ".join(
            f"{c.get('name', '')}: {c.get('description', '')}" for c in cast
        )
        prompt = "\n".join(
            [
                template,
                f"Action to show now: {beat}",
                shot_camera,
                "Reference roles: "
                + "; ".join(f"{i + 1}: {s}" for i, s in enumerate(labels)),
                identity,
                board.get("renderStyle") or "",
                "" if base else board.get("sceneDescription") or "",
            ]
        )
        seed = int(shot.get("seed") or 1)
        token = key(
            [
                VERSION,
                prompt,
                size,
                [file_key(p) for p in unique],
                picked,
                vars(model),
                seed,
            ]
        )
        panel = directory / ("pose-" + token + ".jpeg")
        if not panel.exists():
            with tempfile.TemporaryDirectory(dir=directory) as tmp:
                paths = ShotPaths(
                    work, Path(tmp), str(Path(tmp).relative_to(project.parent)), root
                )
                synthetic = dict(
                    id=shot["id"],
                    model=model.id,
                    steps=model.steps,
                    seed=seed,
                    prompt=prompt,
                    referenceImages=[
                        {"path": str(p.relative_to(root))} for p in unique
                    ],
                )
                # The edit prompt above explicitly identifies every image and actor.
                job = engine.prepare(
                    synthetic, {"defaults": {"resolution": "%dx%d" % size}}, paths
                )
                with gpu():
                    result = engine.run(job, lambda event: None, lambda: False)
                if (
                    result.error
                    or result.exit_code
                    or not job.expected_outputs[0].is_file()
                ):
                    detail = result.error or " ".join(
                        line for _, line in result.log[-4:]
                    )
                    raise ValueError(f"Previs pose {idx + 1} failed: {detail}")
                job.expected_outputs[0].replace(panel)
        photos.append(panel)
    if end:
        photos.append(end)
    clip = directory / (
        "reference-"
        + key([VERSION, binary.name, size, frames, [file_key(p) for p in photos]])
        + ".mp4"
    )
    if not clip.exists():
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ValueError("Install FFmpeg to encode previews")
        w, h = size
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            rgb = Path(tmp) / "poses.rgb"
            with rgb.open("wb") as raw:
                for photo in photos:
                    subprocess.run(
                        [
                            ffmpeg,
                            "-v",
                            "error",
                            "-i",
                            str(photo),
                            "-frames:v",
                            "1",
                            "-vf",
                            f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
                            "-pix_fmt",
                            "rgb24",
                            "-f",
                            "rawvideo",
                            "-",
                        ],
                        stdout=raw,
                        check=True,
                    )
            with (
                rgb.open("rb") as raw,
                subprocess.Popen(
                    [binary, "panels", str(w), str(h), str(frames), str(len(photos))],
                    stdin=raw,
                    stdout=subprocess.PIPE,
                ) as renderer,
            ):
                out = Path(tmp) / "clip.mp4"
                try:
                    subprocess.run(
                        [
                            ffmpeg,
                            "-v",
                            "error",
                            "-f",
                            "rawvideo",
                            "-pix_fmt",
                            "rgb24",
                            "-s",
                            f"{w}x{h}",
                            "-r",
                            "24",
                            "-i",
                            "pipe:0",
                            "-c:v",
                            "libx264",
                            "-pix_fmt",
                            "yuv420p",
                            "-movflags",
                            "+faststart",
                            str(out),
                        ],
                        stdin=renderer.stdout,
                        check=True,
                        timeout=180,
                    )
                finally:
                    renderer.stdout.close()
                if renderer.wait():
                    raise ValueError("C++ animatic compositor failed")
                out.replace(clip)
    return clip, {"beats": beats, "lastImage": str(photos[-1].relative_to(root))}
