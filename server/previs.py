"""Plan and render silent camera/blocking previews independently of production jobs."""
import contextlib
import hashlib
import json
import math
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from . import assemble

SOURCE = Path(__file__).parent / "native" / "previs.cpp"
LOCK = threading.Lock()
KINDS = {"wall", "ceiling", "floor", "door", "bed", "alarm", "person", "reach", "ladder", "unfold", "van", "box"}


def suggested_plan(shot):
    title = (shot.get("title") or "").lower()
    prompt = (shot.get("prompt") or "").lower()
    setting = (prompt.partition("setting:")[2] or prompt).partition("pose / action:")[0]
    camera = prompt.partition("setting:")[0]
    bedroom = "bedroom" in setting or "bedroom" in title
    exterior = any(word in setting for word in ("driveway", "front step", "front garden")) and not bedroom
    hall = not bedroom and not exterior and "hallway" in setting
    items = []

    def add(kind, start, end=None, color="a46648", begin=0, finish=1):
        items.append(dict(kind=kind, start=list(start), end=list(end or start),
                          color=color, begin=begin, finish=finish))

    add("floor", (0, 0, 3), color="87897c" if exterior else "bd946c")
    add("wall", (0, 0, 6), color="b47057" if exterior else "ddd2bc")
    add("door", (-2, 0, 5.85), color="765747")
    if hall:
        add("door", (0, 0, 5.85))
        add("door", (2, 0, 5.85))
    eye = [0, 1.55, -3.6]
    end_eye = list(eye)
    tilt = end_tilt = -4
    if bedroom:
        add("ceiling", (0, 2.91, 3), color="f1e8da")
        add("bed", (2.05, 0, 3.35), color="91a8b9")
        mounted, held = (0, 2.8, 2), (0, 2.53, 1.78)
        removed = any(word in title for word in ("cleans", "inspects", "reattaches"))
        lowered = any(word in title for word in ("removes", "cleans", "inspects"))
        add("alarm", held if removed else mounted, held if lowered else mounted, "ffffff", .35, .9)
        entering = "enter" in title
        setting_up = "sets up" in title or "opens the stepladder" in prompt
        descending = "climbs down" in title
        climbing = "climbs" in title
        overhead = any(word in title for word in ("removes", "cleans", "inspects", "reattaches"))
        start = (-2, 0, 5.4) if entering else (0, .95 if descending or overhead else 0, 2)
        end = (0, .95 if overhead or (climbing and not descending) else 0, 2)
        add("ladder" if not setting_up else "unfold",
            start if entering else (0, 0, 2.22), (0, 0, 2.22), "b95040")
        add("reach" if overhead else "person", start, end, "c14538")
        add("box", (-1.7, 0, 5.3) if entering else (-.8, 0, 2), (-.8, 0, 2), "64717b")
        # Moving the shared work position keeps the ladder, alarm and performer aligned.
        for item in items:
            if item["kind"] in {"floor", "ceiling", "wall", "door", "bed"}:
                continue
            for field in ("start", "end"):
                if item[field][2] < 4:
                    item[field + "Mark"] = "bedroom.work"
    elif exterior:
        driving = "drives in" in prompt or "parks" in title
        add("van", (5, 0, 1) if driving else (.9, 0, 2.3), (.9, 0, 2.3), "e8eae3", finish=.8)
        if not driving:
            add("person", (-.5, 0, 1.6), color="c14538")
    elif hall:
        positions = {"left": (-2, 0, 5.35), "far": (0, 0, 5.35), "right": (2, 0, 5.35)}
        side = next((k for k in positions if k in title), None)
        start = positions.get(side, (-1.2, 0, 2.3))
        dest = {"left": "far", "far": "right"}.get(side)
        end = positions[dest] if dest else ((.2, 0, 2.6) if side else positions["left"])
        add("person", start, end, "c14538")
        if len(shot.get("characterIds") or []) > 1:
            add("person", (1.1, 0, 3.6), color="53799a")
    else:
        moving = any(word in prompt for word in ("walk", "runs", "crosses"))
        add("person", (-1 if moving else 0, 0, 2), (1 if moving else 0, 0, 2), "487ea0")
    if "push" in camera or "close shot" in camera or "close-up" in camera:
        end_eye = [0, 1.88 if bedroom else 1.3, .45]
        end_tilt = 24 if bedroom else 0
        if "push" not in camera:
            eye, tilt = list(end_eye), end_tilt
    return dict(eye=eye, endEye=end_eye, tilt=tilt, endTilt=end_tilt, objects=items)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


def number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        raise ValueError(f"Previs plan requires a number between {low} and {high}")
    return value


def point(value):
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError("Previs positions need three coordinates [x, y, z]")
    return [number(v, -100, 100) for v in value]


def geometry(board):
    size = assemble.frame_size((board.get("defaults") or {}).get("resolution"))
    scale = min(480 / min(size), 1280 / max(size))
    return tuple(max(2, round(v * scale / 2) * 2) for v in size)


def offsets(marks):
    if not isinstance(marks, dict) or len(marks) > 100:
        raise ValueError("Shared marks must be an object with up to 100 named positions")
    return {name: point(value) for name, value in marks.items()}


def instructions(plan, size, frames, marks=None):
    marks = offsets({} if marks is None else marks)

    def position(obj, field):
        xyz = point(obj.get(field))
        mark = obj.get(field + "Mark", "")
        if not isinstance(mark, str):
            raise ValueError("Mark names must be text")
        return [a + b for a, b in zip(xyz, marks.get(mark, (0, 0, 0)))]

    if not isinstance(plan, dict):
        raise ValueError("Previs plan must be an object")
    objects = plan.get("objects")
    if not isinstance(objects, list) or not 1 <= len(objects) <= 100:
        raise ValueError("Previs plan needs 1 to 100 objects")
    values = [*size, number(frames, 1, 3600), *point(plan.get("eye")), *point(plan.get("endEye")),
              number(plan.get("tilt"), -85, 85), number(plan.get("endTilt"), -85, 85), len(objects)]
    for obj in objects:
        if not isinstance(obj, dict) or not isinstance(obj.get("kind"), str) or obj["kind"] not in KINDS:
            raise ValueError("Unknown previs object kind")
        color = obj.get("color")
        if not isinstance(color, str) or not re.fullmatch("[0-9a-fA-F]{6}", color):
            raise ValueError("Object color needs six hexadecimal digits")
        begin, finish = number(obj.get("begin"), 0, 1), number(obj.get("finish"), 0, 1)
        if finish <= begin:
            raise ValueError("Object finish must follow begin")
        values.extend([obj["kind"], *position(obj, "start"), *position(obj, "end"), begin, finish, int(color, 16)])
    return " ".join(map(str, values)).encode()


def compiled_renderer(work, version):
    work.mkdir(exist_ok=True, parents=True)
    binary = work / ("previs-" + version)
    if not binary.exists():
        compiler = shutil.which("c++")
        if not compiler:
            raise ValueError("Install a C++17 compiler to build the previs renderer")
        with tempfile.TemporaryDirectory(dir=work) as build:
            exe = Path(build) / "renderer"
            subprocess.run([compiler, "-std=c++17", "-O2", str(SOURCE), "-o", str(exe)], check=True, timeout=120)
            exe.replace(binary)
    return binary


def render_clip(board, shot, project, work, gpu=contextlib.nullcontext):
    size = geometry(board)
    frames = shot.get("frames", 124)
    if type(frames) is not int:
        raise ValueError("Frame count must be an integer")
    version = hashlib.sha256(SOURCE.read_bytes()).hexdigest()[:16]
    if (board.get("defaults") or {}).get("previsMode", "reference") == "reference":
        from . import previs_reference
        number(frames, 1, 3600)
        return previs_reference.build(board, shot, project.resolve(), work.resolve(), size, frames,
                                     compiled_renderer(work.resolve(), version), gpu)
    plan = shot.get("previsPlan") if shot.get("previsPlan") is not None else suggested_plan(shot)
    data = instructions(plan, size, frames, (board.get("defaults") or {}).get("previsMarks", {}))
    directory = project / "previs" / digest(shot["id"])
    directory.mkdir(parents=True, exist_ok=True)
    out = directory / (digest([version, data.decode()]) + ".mp4")
    if out.exists():
        return out, plan
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("Install FFmpeg to encode previs clips")
    binary = compiled_renderer(work, version)
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        encoded = Path(temp) / "clip.mp4"
        with subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as renderer:
            try:
                renderer.stdin.write(data)
                renderer.stdin.close()
                subprocess.run([ffmpeg, "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                                "-s", f"{size[0]}x{size[1]}", "-r", "24", "-i", "pipe:0", "-an",
                                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                                "-movflags", "+faststart", str(encoded)], stdin=renderer.stdout, check=True, timeout=180)
            finally:
                renderer.stdout.close()
            if renderer.wait(timeout=10):
                raise ValueError("C++ previs renderer failed")
        encoded.replace(out)
    return out, plan


def generate(store, slug, shot_id=None, gpu=contextlib.nullcontext):
    """Build a shot's preview, or the board's preview cut.

    *gpu* is entered around each image-model pose (the server passes
    Orchestrator.previs_gpu), so poses never run beside a render.
    """
    project = store.project_dir(slug).resolve()
    board = store.load(slug)
    shots = [s for s in board["shots"] if shot_id is None or s["id"] == shot_id]
    if not shots:
        raise ValueError("No matching shots for previs")
    with LOCK:
        parts = []
        trims, fades = {}, {}
        board_shots = board["shots"]
        indices = {s["id"]: i for i, s in enumerate(board_shots)}
        rendered = {}

        def preview(original):
            sid = original["id"]
            if sid in rendered:
                return rendered[sid]
            shot = dict(original)
            if (board.get("defaults") or {}).get("previsMode", "reference") == "reference":
                for field in ("startRef", "endRef"):
                    ref = shot.get(field)
                    if not isinstance(ref, dict) or ref.get("kind") != "chain":
                        continue
                    resolved = ref.get("resolved")
                    if resolved and (store.root / resolved).is_file():
                        continue
                    parent = indices.get(ref.get("from"), -1)
                    if not 0 <= parent < indices[sid]:
                        raise ValueError("Previs continuity requires an earlier shot on this board.")
                    _, previous = preview(board_shots[parent])
                    shot[field] = {"kind": "upload", "path": previous["lastImage"]}
            rendered[sid] = render_clip(board, shot, project, store.workspace / "previs-tools", gpu)
            return rendered[sid]

        for shot in shots:
            clip, plan = preview(shot)
            parts.append((shot.get("title", ""), clip))
            trims[str(clip)] = [shot.get(k, 0) for k in ("trimIn", "trimOut")]
            fades[str(clip)] = [shot.get(k, 0) for k in ("fadeInSeconds", "fadeOutSeconds", "crossfadeSeconds")]
        if shot_id is None:
            source_options = assemble.board_options(board, project, store.root)
            options = {k: source_options[k] for k in ("backgroundPath", "backgroundVolume") if k in source_options}
            options.update(trims=trims, fades=fades)
            audio = options.get("backgroundPath")
            key = digest([[(name, str(p)) for name, p in parts], options, Path(audio).stat().st_mtime_ns if audio else None])
            clip = project / "previs" / ("cut-" + key + ".mp4")
            if not clip.exists():
                with tempfile.TemporaryDirectory(dir=clip.parent) as tmp:
                    result = assemble.assemble(parts, Path(tmp) / "cut.mp4", *geometry(board), options=options)
                    if not result.ok:
                        raise ValueError(result.error)
                    result.path.replace(clip)
    return {"url": "/media/" + clip.relative_to(store.root.resolve()).as_posix(), "plan": plan if shot_id else None}
