"""Archive a project to a folder of its own choosing, and bring it back.

Archiving keeps what the video is made from and drops what rendering made,
so the archive is small and the video can be made again from scratch:

* kept: ``storyboard.json`` (every prompt, seed and setting), ``final.mp4``,
  the reference and sound folders, spoken dialogue, the project's notes and
  scripts, any file the board itself uses as an input, and for every
  rendered scene its clip, its upscale, its preview frame and log, and the
  frame a chained scene starts from;
* dropped: the scenes' other frames, upscale+raw mixes (remade at the next
  assembly), song slices, seed and refine takes, other cut versions, and
  media in ``work/``.

It never deletes before the archive is whole: the kept files are copied into
a staging folder, each copy is checked against its original (size and
SHA-256), a manifest (``ARCHIVE.json``) records what was kept and dropped,
the staging folder takes its final name, and only then is the project folder
removed. Restoring copies the folder back, checks it the same way, and resets
every scene whose clip was dropped so the next render makes it again.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

MANIFEST = "ARCHIVE.json"
FORMAT = 1

#: Folders kept whole: what the user brought in, plus sound and YouTube files.
KEEP_DIRS = {"refs", "music", "youtube", "reference-images", "character-images", "score"}
#: Folders rendering made; only board inputs (and spoken dialogue) survive.
RENDER_DIRS = {"shots", "seed-takes", "scene-versions", "refine-runs", "takes"}
#: Folders of working files: text only.
TEXT_ONLY_DIRS = {"work"}

TEXT = {".py", ".md", ".txt", ".json", ".jsonl", ".csv", ".tsv", ".srt", ".vtt", ".swift",
        ".sh", ".js", ".ts", ".html", ".css", ".yaml", ".yml", ".toml", ".ini", ".cfg"}
AUDIO = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".aif", ".aiff"}
IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".tif", ".tiff"}
#: Never worth keeping anywhere.
JUNK_NAMES = {".DS_Store"}
JUNK_SUFFIXES = (".assembling.mp4", ".title.png", ".partial", ".mixing.mp4")

#: Board keys whose paths are rendered output, not inputs a render needs.
OUTPUT_KEYS = {"outputs", "thumb", "logUrl", "speechLogUrl", "renderedAs", "validation",
               "upscaled", "resolved"}

#: Scene fields a render writes, reset on restore for a scene with no clip.
RENDER_STATE = {"status": "draft", "reason": "", "progress": 0, "runtimeSeconds": None,
                "outputs": [], "validation": None, "thumb": None, "logUrl": None,
                "renderedAs": None, "renderFingerprint": None}


class ArchiveError(RuntimeError):
    pass


def macos_blocked(err: BaseException) -> bool:
    """True when macOS privacy settings, not file permissions, refused access.

    A Python started in the background has no window to ask from, so macOS
    refuses external drives silently with EPERM ("Operation not permitted")
    until Python is given Full Disk Access. Plain permission problems are
    EACCES instead.
    """
    return (sys.platform == "darwin" and isinstance(err, PermissionError)
            and err.errno == errno.EPERM)


def python_app() -> Path | None:
    """The Python.app this server runs as: the item Full Disk Access needs."""
    app = Path(sys.base_prefix) / "Resources" / "Python.app"
    return app.resolve() if app.is_dir() else None


KNOWN_APPS = {"com.apple.Terminal": "/System/Applications/Utilities/Terminal.app",
              "com.microsoft.VSCode": "/Applications/Visual Studio Code.app"}


def access_app() -> dict[str, Any]:
    """The app macOS checks when this server opens a protected folder.

    Started from Terminal (start.sh), macOS holds Terminal responsible, so
    Terminal needs the access and giving it to Python changes nothing. Only
    a server started with no app behind it (a login item) answers for
    itself, as Python. ``terminal`` says whether restarting means starting
    Storyboard again from that app, which only picks up the access once it
    has been quit and reopened.
    """
    bundle = os.environ.get("__CFBundleIdentifier", "")
    if bundle and bundle != "org.python.python":
        path = KNOWN_APPS.get(bundle)
        if not path:
            try:
                found = subprocess.run(["mdfind", f"kMDItemCFBundleIdentifier == '{bundle}'"],
                                       capture_output=True, text=True, timeout=10).stdout.split("\n")
                path = next((f for f in found if f.endswith(".app")), "")
            except (OSError, subprocess.SubprocessError):
                path = ""
        if path and Path(path).is_dir():
            return {"name": Path(path).stem, "path": path, "terminal": True}
    app = python_app()
    return {"name": "Python", "path": str(app or ""), "terminal": False}


def open_access_settings() -> dict[str, Any]:
    """Open System Settings at Full Disk Access and show the app that needs
    it (see :func:`access_app`) in Finder, ready to drag into the list."""
    subprocess.run(["open", "x-apple.systempreferences:"
                    "com.apple.settings.PrivacySecurity.extension?Privacy_AllFiles"],
                   check=False, timeout=10)
    app = access_app()
    if app["path"]:
        subprocess.run(["open", "-R", app["path"]], check=False, timeout=10)
    return app


# -- what to keep ----------------------------------------------------------- #

def board_inputs(board: dict[str, Any], project: Path) -> set[Path]:
    """Files inside *project* that the board uses as inputs (a start frame,
    a reference, a voice clip), whatever folder they sit in."""
    slug, found = project.name, set()

    def walk(value: Any, key: str | None) -> None:
        if key in OUTPUT_KEYS:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, k)
        elif isinstance(value, list):
            for v in value:
                walk(v, key)
        elif isinstance(value, str):
            rel = value.split("?", 1)[0]
            rel = rel[len("/media/"):] if rel.startswith("/media/") else rel
            if rel.startswith(slug + "/"):
                path = project.parent / rel
                if path.is_file():
                    found.add(path.resolve())

    walk(board, None)
    return found


# A scene's upscale beside its clip: clip-seedvr2-1080.mp4 or clip-x2.mp4 and
# their .json stamps. The upscale+raw mixes (…-raw50.mp4) are not kept; the
# next assembly remakes them in seconds from these two.
UPSCALED = re.compile(r"^clip(-dubbed)?-(seedvr2-\d+|x\d+)\.(mp4|json)$")


def _media_file(project: Path, url: Any, slug: str | None = None) -> Path | None:
    """The file a board URL such as /media/<slug>/shots/02/x.png?t=1 names,
    inside *project* (which, while restoring, is not yet named *slug*)."""
    slug = slug or project.name
    if not isinstance(url, str) or not url:
        return None
    rel = url.split("?", 1)[0]
    rel = rel[len("/media/"):] if rel.startswith("/media/") else rel
    if not rel.startswith(slug + "/"):
        return None
    path = project / rel[len(slug) + 1:]
    return path.resolve() if path.is_file() else None


def rendered_scenes(board: dict[str, Any], project: Path) -> set[Path]:
    """What keeps each rendered scene usable after a restore: its clip (and
    dubbed clip), its upscale, its preview frame and log, and the one frame
    a chained scene starts from. Everything else a render made is dropped."""
    from .assemble import shot_clip
    from .store import chain_frame_limit, last_saved_frame
    shots = board.get("shots") or []
    found: set[Path] = set()
    for n, shot in enumerate(shots, 1):
        shot_dir = project / "shots" / f"{n:02d}"
        if shot_clip(shot_dir, shot) is None:
            continue
        for path in shot_dir.iterdir():
            if path.name in ("clip.mp4", "clip-dubbed.mp4", "run.log") or UPSCALED.match(path.name):
                found.add(path.resolve())
        thumb = _media_file(project, shot.get("thumb"))
        if thumb is not None:
            found.add(thumb)
    index = {shot.get("id"): i for i, shot in enumerate(shots)}
    for shot in shots:
        for key in ("startRef", "endRef"):
            ref = shot.get(key)
            if not isinstance(ref, dict) or ref.get("kind") != "chain":
                continue
            src = index.get(ref.get("from"))
            if src is None:
                continue
            frames = project / "shots" / f"{src + 1:02d}" / "frames"
            frame = last_saved_frame(frames, chain_frame_limit(shots[src]))
            if frame is not None:
                found.add(frame.resolve())
    return found


def _keep(rel: Path, inputs: set[Path], path: Path) -> bool:
    name, suffix = rel.name, rel.suffix.lower()
    if name in JUNK_NAMES or name.endswith(JUNK_SUFFIXES):
        return False
    if len(rel.parts) == 1:
        # The project's own top level. The board records every cut it made
        # (final-2K-seedvr2.mp4 and so on), but only final.mp4 is kept.
        if name in ("storyboard.json", "final.mp4"):
            return True
        return suffix in TEXT | AUDIO | IMAGE
    if path.resolve() in inputs:
        return True
    top = rel.parts[0]
    if top in KEEP_DIRS:
        return True
    if top in RENDER_DIRS:
        return top == "shots" and name == "dialogue.wav"
    if top in TEXT_ONLY_DIRS:
        return suffix in TEXT
    return suffix in TEXT | AUDIO | IMAGE


def plan(project: Path, board: dict[str, Any] | None = None) -> dict[str, Any]:
    """What archiving *project* keeps and drops, with sizes. Bytes freed count
    a hard-linked file once, and not at all while a kept name shares it."""
    if board is None:
        board = json.loads((project / "storyboard.json").read_text())
    inputs = board_inputs(board, project) | rendered_scenes(board, project)
    keep, drop = [], []
    for path in sorted(project.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(project)
        (keep if _keep(rel, inputs, path) else drop).append((rel, path.stat()))
    kept_inodes = {(st.st_dev, st.st_ino) for _, st in keep}
    freed, seen = 0, set()
    groups: dict[str, int] = {}
    for rel, st in drop:
        inode = (st.st_dev, st.st_ino)
        if inode in kept_inodes or inode in seen:
            continue
        seen.add(inode)
        freed += st.st_size
        group = rel.parts[0] if len(rel.parts) > 1 else "(top level)"
        groups[group] = groups.get(group, 0) + st.st_size
    return {
        "keep": [{"path": rel.as_posix(), "bytes": st.st_size} for rel, st in keep],
        "drop": [{"path": rel.as_posix(), "bytes": st.st_size} for rel, st in drop],
        "keptBytes": sum(st.st_size for _, st in keep),
        "freedBytes": freed,
        "droppedByFolder": dict(sorted(groups.items(), key=lambda kv: -kv[1])),
    }


# -- folders ---------------------------------------------------------------- #

def check_folder(archive_dir: Path, data_dir: Path) -> Path:
    """*archive_dir* made absolute and safe to use: not the projects folder,
    not inside it, and not holding it."""
    archive_dir = Path(archive_dir).expanduser()
    if not archive_dir.is_absolute():
        raise ArchiveError("the archive folder must be an absolute path")
    a, d = archive_dir.resolve(), Path(data_dir).resolve()
    if a == d or a.is_relative_to(d):
        raise ArchiveError("the archive folder must be outside the projects folder, "
                           "or archived projects would still show up as projects")
    if d.is_relative_to(a):
        raise ArchiveError("the archive folder can't contain the projects folder")
    return archive_dir


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _copy_checked(src: Path, dst: Path, moved: Callable[[int], None] | None = None) -> str:
    """Copy *src* to *dst*, then read the copy back and compare checksums.
    *moved(n)* is told of every block, once copied and again once checked."""
    tell = moved or (lambda _: None)
    dst.parent.mkdir(parents=True, exist_ok=True)
    want = hashlib.sha256()
    with src.open("rb") as fin, dst.open("wb") as fout:
        for block in iter(lambda: fin.read(1 << 20), b""):
            want.update(block)
            fout.write(block)
            tell(len(block))
    shutil.copystat(src, dst)
    got = hashlib.sha256()
    with dst.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            got.update(block)
            tell(len(block))
    if src.stat().st_size != dst.stat().st_size or want.hexdigest() != got.hexdigest():
        raise ArchiveError(f"the copy of {src.name} does not match the original")
    return got.hexdigest()


class _Progress:
    """Progress for a copy of *files*: each byte counts twice (copied, then
    read back to check), sent at most every 0.2 s so a big video doesn't
    flood the page."""

    def __init__(self, say: Callable[[dict[str, Any]], None], files: list[dict[str, Any]]):
        self.say = say
        self.total_files = len(files)
        self.total = 2 * sum(int(item.get("bytes") or 0) for item in files)
        self.done = 0
        self.file = 0
        self.last = 0.0

    def next_file(self) -> None:
        self.file += 1
        self.send(force=self.file == 1)

    def moved(self, n: int) -> None:
        self.done += n
        self.send()

    def send(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self.last >= 0.2:
            self.last = now
            self.say({"stage": "copying", "file": self.file, "files": self.total_files,
                      "bytes": min(self.done, self.total), "totalBytes": self.total})


def _free_name(folder: Path, name: str) -> str:
    if not (folder / name).exists():
        return name
    return f"{name}-{time.strftime('%Y%m%d-%H%M%S')}"


# -- archive and restore ------------------------------------------------------ #

def archive(project: Path, archive_dir: Path, *,
            progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Archive *project* into *archive_dir*; the project folder is removed
    only once the archive is complete and checked. *progress* gets
    ``{"stage": "copying", file, files, bytes, totalBytes}`` as files copy,
    then ``{"stage": "removing"}``."""
    say = progress or (lambda _: None)
    project = Path(project)
    board_file = project / "storyboard.json"
    if not board_file.is_file():
        raise ArchiveError(f"{project.name} has no storyboard.json")
    board = json.loads(board_file.read_text())
    p = plan(project, board)
    archive_dir.mkdir(parents=True, exist_ok=True)
    name = _free_name(archive_dir, project.name)
    staging = archive_dir / f".{name}.partial"
    if staging.exists():
        shutil.rmtree(staging)
    try:
        kept = []
        meter = _Progress(say, p["keep"])
        for item in p["keep"]:
            meter.next_file()
            src = project / item["path"]
            kept.append({**item, "sha256": _copy_checked(src, staging / item["path"], meter.moved)})
        meter.send(force=True)
        manifest = {
            "format": FORMAT, "slug": project.name, "name": board.get("name") or project.name,
            "archivedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "from": str(project),
            "keptBytes": p["keptBytes"], "freedBytes": p["freedBytes"],
            "droppedByFolder": p["droppedByFolder"], "kept": kept, "dropped": p["drop"],
        }
        (staging / MANIFEST).write_text(json.dumps(manifest, indent=1) + "\n")
        staging.rename(archive_dir / name)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    say({"stage": "removing"})
    try:
        shutil.rmtree(project)
    except OSError as exc:
        raise ArchiveError(f"archived to {archive_dir / name}, but the project folder could not "
                           f"be fully removed ({exc}); delete what is left of it by hand") from exc
    return {"archive": str(archive_dir / name), "name": name, "kept": len(kept),
            "keptBytes": p["keptBytes"], "freedBytes": p["freedBytes"]}


def list_archived(archive_dir: Path) -> list[dict[str, Any]]:
    out = []
    if not archive_dir.is_dir():
        return out
    for folder in sorted(archive_dir.iterdir()):
        manifest = folder / MANIFEST
        if folder.name.startswith(".") or not manifest.is_file():
            continue
        try:
            doc = json.loads(manifest.read_text())
        except (OSError, ValueError):
            continue
        out.append({"folder": folder.name, "slug": doc.get("slug") or folder.name,
                    "name": doc.get("name") or folder.name, "archivedAt": doc.get("archivedAt"),
                    "keptBytes": doc.get("keptBytes"), "freedBytes": doc.get("freedBytes")})
    out.sort(key=lambda e: e.get("archivedAt") or "", reverse=True)
    return out


def restore(archive_dir: Path, folder: str, data_dir: Path, *,
            progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Move an archived project back into *data_dir*, under its old name.
    *progress* gets the same events as for :func:`archive`."""
    if not folder or "/" in folder or folder.startswith("."):
        raise ArchiveError("not an archived project")
    source = archive_dir / folder
    manifest_file = source / MANIFEST
    if not manifest_file.is_file() or not (source / "storyboard.json").is_file():
        raise ArchiveError(f"{folder} is not an archived project")
    doc = json.loads(manifest_file.read_text())
    slug = doc.get("slug") or folder
    target = data_dir / slug
    if target.exists():
        raise ArchiveError(f"a project folder named {slug} already exists; rename or archive it first")
    staging = data_dir / f".{slug}.restoring"
    if staging.exists():
        shutil.rmtree(staging)
    kept = doc.get("kept") or []
    meter = _Progress(progress or (lambda _: None), kept)
    try:
        for item in kept:
            src = source / item["path"]
            if not src.is_file():
                raise ArchiveError(f"{item['path']} is missing from the archive")
            meter.next_file()
            got = _copy_checked(src, staging / item["path"], meter.moved)
            if item.get("sha256") and got != item["sha256"]:
                raise ArchiveError(f"{item['path']} in the archive has changed since it was archived")
        notes = staging / "work"
        notes.mkdir(exist_ok=True)
        stamp = (doc.get("archivedAt") or "")[:10] or time.strftime("%Y-%m-%d")
        shutil.copy2(manifest_file, notes / f"archive-manifest-{stamp}.json")
        meter.send(force=True)
        reset, unlocked = reset_render_state(staging, slug)
        staging.rename(target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    shutil.rmtree(source, ignore_errors=True)
    return {"slug": slug, "name": doc.get("name") or slug, "reset": reset, "unlocked": unlocked}


def reset_render_state(project: Path, slug: str) -> tuple[list[int], list[int]]:
    """Mark every scene whose clip is gone as not rendered (and unlock it,
    since a locked scene is never rendered), so the next render makes it.
    Returns the scene numbers reset and unlocked."""
    from .assemble import shot_clip
    board_file = project / "storyboard.json"
    board = json.loads(board_file.read_text())
    # Older archives have no snapshot. Recover what we can before clearing
    # missing clips, without crediting the restoring machine for the render.
    final = board.get("finalVideo") or {}
    if final.get("parts") and not final.get("sharingSummary"):
        from .assemble import sharing_summary
        final["sharingSummary"] = sharing_summary(board, final, {}) + "\nReconstructed from archived scene records."
    reset, unlocked = [], []
    for n, shot in enumerate(board.get("shots") or [], 1):
        clip = shot_clip(project / "shots" / f"{n:02d}", shot)
        if clip is not None:
            # The named copy the card plays ("… - scene 02 - clip.mp4") is
            # the same video as clip.mp4 and isn't archived; play the clip.
            outputs = shot.get("outputs") or []
            if outputs and _media_file(project, outputs[0], slug) is None:
                shot["outputs"] = [f"/media/{slug}/shots/{n:02d}/{clip.name}"] + list(outputs[1:])
            continue
        if shot.get("outputs") or shot.get("status") not in (None, "draft"):
            shot.update({k: (list(v) if isinstance(v, list) else v) for k, v in RENDER_STATE.items()})
            shot.pop("upscaled", None)
            reset.append(n)
        if shot.get("locked"):
            shot["locked"] = False
            unlocked.append(n)
    board["externalEditRevision"] = uuid.uuid4().hex
    tmp = board_file.with_name(board_file.name + ".tmp")
    tmp.write_text(json.dumps(board, indent=2) + "\n")
    os.replace(tmp, board_file)
    return reset, unlocked
