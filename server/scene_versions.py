"""Keep a scene's earlier clips when only its render options change.

A scene has one clip, in ``shots/NN``. Trying 20 steps instead of 16 used to
overwrite the 16-step clip, and going back cost another render. Now a clip
that is about to be replaced is filed in ``scene-versions/<scene id>/<key>/``
with everything a render leaves beside it (its upscaled copies included), and
it comes back by itself when the board asks for exactly that render again.

"Exactly that render" is the render fingerprint (store.render_fingerprint),
which is also the key. It covers both the *content* of a scene -- prompt,
dialogue, cast, references, length, its stretch of the song -- and the
*options* it was rendered with: resolution, steps, draft, seed, engine. A
version belongs to the present content when the board, given that version's
options, would fingerprint to the version's key (``same_content``).

Versions of other content are deleted only once a render of the new content
has succeeded (``prune``). Until then undoing an edit brings the clip back.

The frame a chained scene starts from counts as an option here, not as
content: it changes when the scene before it switches version, and has to be
able to change back. Versions are filed by scene id, so moving scenes on the
board does not touch them.

Everything here moves files in and out of a scene's folder. The caller makes
sure nothing is rendering on the board.
"""

from __future__ import annotations

import copy
import itertools
import json
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from .store import Store, artifact_filename, chain_frame_limit, last_saved_frame, render_fingerprint, half_turbo_draft, detailed_draft, effective_steps, matches_ltx_steps

VERSIONS_DIR = "scene-versions"
RECORD = "version.json"
#: Held from reading a board to saving it with other clips: two requests at
#: once must not both move the same files.
LOCK = threading.RLock()

#: What a render leaves on the scene, and so what a version brings back.
FIELDS = ("status", "reason", "progress", "runtimeSeconds", "outputs", "validation", "thumb", "logUrl",
          "renderedAs", "renderFingerprint", "renderedDialogueSource", "renderedWith", "renderedOptions",
          "upscaled", "dubUrl", "dubAppliedMode")
#: A scene with no clip, for the fields that are not simply absent then.
BLANK = {"outputs": [], "validation": None, "thumb": None, "logUrl": None, "upscaled": None, "dubUrl": None}
#: The files in a scene's folder that belong to its clip. Not its spoken line
#: (dialogue.*), which the next render uses, nor its preview stills.
TAKE = re.compile(r"(clip[.-].*|frames|run\.log|shot\..*|song-segment\.wav|\.h3-frames-ppm|.* - scene \d+ - clip\..*)")


# -- options ----------------------------------------------------------------- #

def options_of(shot: dict[str, Any], board: dict[str, Any]) -> dict[str, Any]:
    """The render options the board gives this scene now."""
    defaults = board.get("defaults") or {}
    chain = {key: {k: shot[key].get(k) for k in ("resolved", "contentHash")}
             for key in ("startRef", "endRef")
             if isinstance(shot.get(key), dict) and shot[key].get("kind") == "chain"}
    return {"resolution": defaults.get("resolution") or shot.get("resolution") or "",
            "steps": effective_steps(shot, board), "seed": int(shot.get("seed") or 0),
            "draft": bool(defaults.get("draft")),
            "halfTurbo": half_turbo_draft(shot, board),
            "detailedDraft": detailed_draft(shot, board),
            "sketch": bool(defaults.get("draft")) and bool(defaults.get("sketch")),
            "model": shot.get("model") or defaults.get("model") or "ref2va",
            **({"chain": chain} if chain else {})}


def _fingerprint_with(shot: dict[str, Any], board: dict[str, Any], options: dict[str, Any]) -> str:
    """What the scene would fingerprint to if only its options were these."""
    shot = {**shot, "steps": options.get("steps"), "seed": options.get("seed"), "model": options.get("model")}
    for key, frame in (options.get("chain") or {}).items():
        if isinstance(shot.get(key), dict) and shot[key].get("kind") == "chain":
            shot[key] = {k: v for k, v in {**shot[key], **frame}.items() if v is not None}
    board = {**board, "defaults": {**(board.get("defaults") or {}), "resolution": options.get("resolution"),
                                   "model": options.get("model"), "halfTurbo": options.get("halfTurbo", False),
                                   "detailedDraft": options.get("detailedDraft", False),
                                   "draft": options.get("draft"), "sketch": options.get("sketch")}}
    # The recorded count as it stands: LTX clips filed before its fixed steps
    # stopped counting are kept under the scene's own number.
    return render_fingerprint(shot, board, _steps=int(options.get("steps") or 0))


def _clip_model(fields: dict, options: dict | None) -> str | None:
    """Project model that produced a clip, including older H3 transformer records."""
    made = fields.get("renderedWith") or {}
    model = (options or {}).get("model") or made.get("model")
    if not model and made.get("engine") == "h3c":
        return "ref2va"
    return "ref2va" if model in ("fl2va", "ref2va") else model


def same_content(shot: dict[str, Any], board: dict[str, Any], key: str, options: dict[str, Any] | None) -> bool:
    return bool(options) and _fingerprint_with(shot, board, options) == key


def rendered_options(shot: dict[str, Any], board: dict[str, Any]) -> dict[str, Any] | None:
    """The options the scene's clip was rendered with.

    Recorded at every render from now on. For a clip older than that: the
    options under which the board's present content gives the clip's recorded
    fingerprint, or None when none does (its content has changed since).
    """
    if isinstance(shot.get("renderedOptions"), dict):
        return shot["renderedOptions"]
    key = shot.get("renderFingerprint")
    if not key:
        return None
    now = options_of(shot, board)
    made = shot.get("renderedWith") or {}
    sizes = [now["resolution"]]
    if made.get("width") and made.get("height"):
        sizes.append(f"{made['width']}x{made['height']}")
    steps = [now["steps"], made.get("steps"), *range(1, 61)]
    drafts = [(now["draft"], now["sketch"]), (False, False), (True, False), (True, True)]
    for size, draft, count in itertools.product(dict.fromkeys(sizes), dict.fromkeys(drafts),
                                                dict.fromkeys(int(n) for n in steps if n)):
        options = {**now, "resolution": size, "steps": count, "draft": draft[0], "sketch": draft[1]}
        for half in ([now["halfTurbo"], not now["halfTurbo"]] if draft == (True, False) else [False]):
            # Every Detailed draft records its options, so none is searched for.
            options.update(halfTurbo=half, detailedDraft=False)
            if _fingerprint_with(shot, board, options) == key:
                return options
    return None


# -- files ------------------------------------------------------------------- #

def _root(store: Store, slug: str, shot_id: str) -> Path:
    if not isinstance(shot_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", shot_id):
        raise ValueError("bad scene id")
    return store.project_dir(slug) / VERSIONS_DIR / shot_id


def _folder(store: Store, slug: str, shot_id: str, key: str) -> Path:
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError("bad version")
    return _root(store, slug, shot_id) / key


def _read(folder: Path) -> dict[str, Any] | None:
    try:
        rec = json.loads((folder / RECORD).read_text())
        return rec if isinstance(rec.get("fields"), dict) else None
    except (OSError, ValueError, AttributeError):
        return None


def _scene_dir(store: Store, slug: str, number: int) -> Path:
    return store.data_dir / store.shot_rel_dir(slug, number)


def _url(store: Store, path: Path) -> str:
    rel = path.relative_to(store.data_dir).as_posix()
    try:
        return f"/media/{rel}?t={path.stat().st_mtime_ns}"
    except OSError:
        return f"/media/{rel}"


def _map(node: Any, change: Callable[[str], str]) -> Any:
    if isinstance(node, str):
        return change(node)
    if isinstance(node, list):
        return [_map(v, change) for v in node]
    if isinstance(node, dict):
        return {k: _map(v, change) for k, v in node.items()}
    return node


def has_clip(shot: dict[str, Any]) -> bool:
    """A clip worth keeping: not what a failed render left for inspection.
    (``clipStatus`` is the clip's own, under a later render's failure.)"""
    return bool(shot.get("outputs")) and (shot.get("clipStatus") or shot).get("status") != "failed"


def record_completed_clip(store: Store, slug: str, shot: dict, number: int) -> None:
    """Keep the verified result beside its video in case a stale board save wins."""
    folder = _scene_dir(store, slug, number)
    clip = folder / "clip.mp4"
    if not clip.is_file():
        return
    stat = clip.stat()
    record = {"shotId": shot["id"], "dir": store.shot_rel_dir(slug, number),
              "size": stat.st_size, "mtime": stat.st_mtime_ns,
              "fields": {key: shot[key] for key in FIELDS if key in shot}}
    path = folder / "clip.render.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(record) + "\n")
    temp.replace(path)


def recover_completed_clips(store: Store, slug: str, board: dict) -> bool:
    """Recover only a missing result for the same scene and exact output file."""
    recovered = False
    for number, shot in enumerate(board.get("shots") or [], 1):
        if shot.get("outputs") or shot.get("locked") or shot.get("status") not in ("running", "interrupted", "queued"):
            continue
        folder = _scene_dir(store, slug, number)
        rec = _read_receipt(folder)
        if not rec or rec.get("shotId") != shot["id"] or rec.get("dir") != store.shot_rel_dir(slug, number):
            continue
        fields = rec.get("fields")
        if not isinstance(fields, dict) or fields.get("status") not in ("done", "review") or not fields.get("outputs"):
            continue
        shot.update({key: fields[key] for key in FIELDS if key in fields})
        shot.pop("heldVersion", None)
        shot.pop("clipStatus", None)
        recovered = True
    return recovered


def _read_receipt(folder: Path) -> dict | None:
    try:
        record = json.loads((folder / "clip.render.json").read_text())
        stat = (folder / "clip.mp4").stat()
        if isinstance(record, dict) and (record.get("size"), record.get("mtime")) == (stat.st_size, stat.st_mtime_ns):
            return record
    except (ValueError, OSError):
        pass
    return None


def file_away(store: Store, slug: str, board: dict[str, Any], shot: dict[str, Any], number: int) -> str | None:
    """Move the scene's clip into its versions and blank the scene's render
    fields (in memory; the caller saves). Returns the version's key, or None
    when there is nothing to keep."""
    if shot.get("locked") or not has_clip(shot):
        return None
    folder = _scene_dir(store, slug, number)
    items = [p for p in folder.iterdir() if TAKE.fullmatch(p.name)] if folder.is_dir() else []
    if not any(p.is_file() and p.suffix != ".log" for p in items):
        return None
    # A clip from before fingerprints can be put back, but never matches.
    key = shot.get("renderFingerprint") or f"untracked-{int(time.time() * 1000)}"
    dest = _folder(store, slug, shot["id"], key)
    named = artifact_filename(board.get("name") or "storyboard", number, "clip", "")
    here = f"/media/{store.shot_rel_dir(slug, number)}/"

    def pack(text: str) -> str:
        # "@file", so the record survives a renumbered scene or renamed project.
        if not text.startswith(here):
            return text
        rel = unquote(text[len(here):].split("?", 1)[0])
        if rel.startswith(named) and (folder / f"clip{Path(rel).suffix}").is_file():
            rel = f"clip{Path(rel).suffix}"       # the readable copy is made again on the way back
        return "@" + rel

    was = {**shot, **(shot.get("clipStatus") or {})}
    fields = _map({k: was[k] for k in FIELDS if k in was}, pack)
    clip = folder / "clip.mp4"
    rec = {"key": key, "shotId": shot["id"], "options": rendered_options(shot, board), "fields": fields,
           "renderedAt": (clip if clip.is_file() else items[0]).stat().st_mtime, "filedAt": time.time()}
    if dest.exists():
        shutil.rmtree(dest)                       # the same render, made again since
    dest.mkdir(parents=True)
    moved: list[Path] = []
    try:
        (dest / RECORD).write_text(json.dumps(rec, indent=2) + "\n")
        for item in items:
            item.rename(dest / item.name)
            moved.append(item)
    except OSError:
        for item in moved:
            (dest / item.name).rename(item)
        shutil.rmtree(dest, ignore_errors=True)
        raise
    for item in moved:
        if item.name.startswith(named) and (dest / f"clip{item.suffix}").is_file():
            (dest / item.name).unlink(missing_ok=True)
    if _clip_model(fields, rec["options"]) == options_of(shot, board)["model"]:
        _thin_frames(dest / "frames", shot, board, str(fields.get("thumb") or ""))
    for field in FIELDS:
        if field in BLANK:
            shot[field] = copy.copy(BLANK[field])
        elif field not in ("status", "reason", "progress"):
            shot.pop(field, None)
    shot.pop("clipStatus", None)
    return key


def _thin_frames(frames: Path, shot: dict[str, Any], board: dict[str, Any], thumb: str) -> None:
    """Keep the thumbnail and the closing frames of a filed clip: the rest of
    the dump is most of its size, and only chaining reads it. All of it stays
    when another scene starts from this one."""
    if not frames.is_dir() or any(
            isinstance(s.get(k), dict) and s[k].get("kind") == "chain" and s[k].get("from") == shot["id"]
            for s in board.get("shots") or [] for k in ("startRef", "endRef")):
        return
    keep = {Path(thumb).name}
    for frame in (last_saved_frame(frames), last_saved_frame(frames, chain_frame_limit(shot))):
        if frame:
            keep.add(frame.name)
    for frame in frames.glob("*.png"):
        if frame.name not in keep:
            frame.unlink(missing_ok=True)


def bring_back(store: Store, slug: str, board: dict[str, Any], shot: dict[str, Any], number: int,
               key: str) -> bool:
    """Make a version the scene's clip again (in memory; the caller saves).
    Anything a failed or stopped render left in the folder goes. Returns
    False when there is no such version."""
    source = _folder(store, slug, shot["id"], key)
    rec = _read(source)
    if rec is None:
        return False
    folder = _scene_dir(store, slug, number)
    folder.mkdir(parents=True, exist_ok=True)
    for item in list(folder.iterdir()):
        if TAKE.fullmatch(item.name):
            shutil.rmtree(item) if item.is_dir() and not item.is_symlink() else item.unlink()
    moved: list[tuple[Path, Path]] = []
    try:
        for item in list(source.iterdir()):
            if item.name != RECORD:
                item.rename(folder / item.name)
                moved.append((item, folder / item.name))
    except OSError:
        for was, now in moved:
            now.rename(was)
        raise
    for clip in [p for p in folder.iterdir() if p.stem == "clip" and p.is_file() and p.suffix != ".json"]:
        shutil.copy2(clip, folder / artifact_filename(board.get("name") or "storyboard", number, "clip", clip.suffix))

    def unpack(text: str) -> str:
        if not text.startswith("@"):
            return text
        path = folder / text[1:]
        if path.parent == folder and path.stem == "clip":
            path = folder / artifact_filename(board.get("name") or "storyboard", number, "clip", path.suffix)
        return _url(store, path)

    fields = {k: _map(v, unpack) if k in ("outputs", "thumb", "logUrl", "dubUrl") else v
              for k, v in rec["fields"].items() if k in FIELDS}
    for field in FIELDS:
        if field in fields:
            shot[field] = fields[field]
        elif field in BLANK:
            shot[field] = copy.copy(BLANK[field])
        else:
            shot.pop(field, None)
    shot.pop("heldVersion", None)
    shot.pop("clipStatus", None)
    shutil.rmtree(source, ignore_errors=True)
    return True


# -- what the board and the renderer call ------------------------------------ #

def put_back_held(store: Store, slug: str, board: dict[str, Any]) -> list[str]:
    """Return clips that were filed for a render which then produced none
    (stopped, failed, or the app quit). In memory; the caller saves. A scene
    whose render failed keeps saying so, above its earlier clip."""
    done = []
    for number, shot in enumerate(board.get("shots") or [], 1):
        key = shot.get("heldVersion")
        if not key or shot.get("outputs") or shot.get("locked"):
            continue
        failure = {k: shot.get(k) for k in ("status", "reason", "progress")} \
            if shot.get("status") in ("failed", "blocked") else {}
        if bring_back(store, slug, board, shot, number, key):
            if failure:
                shot["clipStatus"] = {k: shot.get(k) for k in failure}
                shot.update(failure)
            done.append(shot["id"])
        else:
            shot.pop("heldVersion", None)
    return done


def _same_ltx_render(root: Path, shot: dict[str, Any], board: dict[str, Any]) -> dict[str, Any] | None:
    """A kept LTX clip that differs from what the board asks for only in the
    step count recorded for it, which LTX ignores."""
    now = options_of(shot, board)
    if now["model"] != "ltx-2.5" or not root.is_dir():
        return None
    found = []
    for folder in root.iterdir():
        rec = _read(folder)
        options = (rec or {}).get("options") or {}
        made = ((rec or {}).get("fields") or {}).get("renderedWith") or {}
        if (made.get("steps") in (None, now["steps"]) and {**options, "steps": now["steps"]} == now
                and same_content(shot, board, folder.name, options)):
            found.append(rec)
    return max(found, key=lambda rec: rec.get("renderedAt", 0), default=None)


def sync(store: Store, slug: str, board: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Give every scene the clip that matches the board, where one is kept.

    Returns the board (saved if anything changed) and the ids of the scenes
    whose clip changed."""
    changed = put_back_held(store, slug, board)
    swapped = []
    try:
        for number, shot in enumerate(board.get("shots") or [], 1):
            if shot.get("locked"):
                continue
            root = _root(store, slug, shot["id"])
            model = options_of(shot, board)["model"]
            previous = _clip_model(shot, shot.get("renderedOptions"))
            switching = bool(previous and previous != model and has_clip(shot))
            if not (switching or shot.get("clipStatus") or root.is_dir()):
                continue
            key = render_fingerprint(shot, board)
            if shot.get("clipStatus") and shot.get("renderFingerprint") == key:
                shot.update(shot.pop("clipStatus"))
                changed.append(shot["id"])
            if shot.get("outputs") and (shot.get("renderFingerprint") == key
                                        or matches_ltx_steps(shot.get("renderFingerprint"), shot, board)):
                continue
            target = _read(root / key) or _same_ltx_render(root, shot, board)
            if target is None and root.is_dir() and (switching or not shot.get("outputs")):
                # Prefer an exact render. If the scene has since been edited,
                # show this model's latest clip with its original stale badge.
                records = (_read(folder) for folder in root.iterdir())
                target = max((rec for rec in records if rec and
                              _clip_model(rec["fields"], rec.get("options")) == model),
                             key=lambda rec: rec.get("renderedAt", 0), default=None)
            if not target and not switching:
                continue
            if has_clip(shot) and not file_away(store, slug, board, shot, number):
                continue
            if target is None:
                shot.update(status="draft", reason="", progress=0)
            elif not bring_back(store, slug, board, shot, number, target["key"]):
                continue
            swapped.append(shot["id"])
            # A later scene may start from this one's last frame.
            store._resolve_chain_previews(slug, board)
    finally:
        if changed or swapped:
            final = board.get("finalVideo")
            if swapped and isinstance(final, dict) and final:
                # Judged by file times otherwise, and these clips are older.
                final["settingsFingerprint"] = ""
            board = store.save(slug, board)
    return board, list(dict.fromkeys(changed + swapped))


def use(store: Store, slug: str, shot_id: str, key: str) -> dict[str, Any]:
    """Make one version the scene's clip because the user picked it: the
    scene gets its steps, seed and engine, and the present clip is filed.
    Returns the saved board."""
    with LOCK:
        board = store.load(slug)
        number, shot = next(((n, s) for n, s in enumerate(board["shots"], 1) if s["id"] == shot_id), (0, None))
        source = _folder(store, slug, shot_id, key)
        rec = _read(source)
        if shot is None or rec is None:
            raise FileNotFoundError("that version is no longer there")
        if shot.get("locked"):
            raise RuntimeError("This scene is locked. Unlock it to use another version.")
        options = rec.get("options") or {}
        if not same_content(shot, board, key, options):
            raise RuntimeError("The scene's prompt, cast, references or length has changed since this version.")
        now = options_of(shot, board)
        if any(options.get(k, False) != now[k] for k in ("resolution", "draft", "sketch", "halfTurbo", "detailedDraft", "model")):
            raise RuntimeError("This version needs another project model, resolution or draft setting. Change that first.")
        if options.get("chain") != now.get("chain"):
            raise RuntimeError("This version starts from another last frame of the scene it is linked to.")
        # Aside first: the present clip may be a render of the same settings.
        aside = _folder(store, slug, shot_id, f"picked-{int(time.time() * 1000)}")
        source.rename(aside)
        try:
            file_away(store, slug, board, shot, number)
            bring_back(store, slug, board, shot, number, aside.name)
        except OSError:
            if aside.is_dir() and not source.exists():
                aside.rename(source)
            raise
        shot.update(steps=options["steps"], seed=options["seed"])
        store._resolve_chain_previews(slug, board)
        if isinstance(board.get("finalVideo"), dict) and board["finalVideo"]:
            board["finalVideo"]["settingsFingerprint"] = ""
        return store.save(slug, board)


def prune(store: Store, slug: str, board: dict[str, Any], shot: dict[str, Any]) -> int:
    """After a successful render of *shot* from *board*: delete its versions
    of any other content, and any that is this same render."""
    root = _root(store, slug, shot["id"])
    now = render_fingerprint(shot, board)
    model = options_of(shot, board)["model"]
    gone = 0
    for folder in list(root.iterdir()) if root.is_dir() else []:
        rec = _read(folder)
        if rec is None:
            continue
        # A render may retire older edits for its own model only. Keep
        # unidentified legacy clips too, since their owner cannot be proven.
        if _clip_model(rec["fields"], rec.get("options")) != model:
            continue
        if folder.name == now or not same_content(shot, board, folder.name, rec.get("options")):
            shutil.rmtree(folder, ignore_errors=True)
            gone += 1
    if root.is_dir() and not any(root.iterdir()):
        root.rmdir()
    return gone


def restamp(store: Store, slug: str, shot: dict[str, Any], board: dict[str, Any],
            new_shot: dict[str, Any], new_board: dict[str, Any], fix: Callable[[str], str]) -> None:
    """Scenes were renumbered: a path in a version's fingerprint (a chained
    frame, a picture from another scene) may have changed with them. File the
    versions of the present content under what they fingerprint to now."""
    root = _root(store, slug, shot["id"])
    for folder in list(root.iterdir()) if root.is_dir() else []:
        rec = _read(folder)
        if rec is None or not same_content(shot, board, folder.name, rec.get("options")):
            continue
        options = _map(rec["options"], fix)
        key = _fingerprint_with(new_shot, new_board, options)
        if key == folder.name or (root / key).exists():
            continue
        rec["key"] = rec["fields"]["renderFingerprint"] = key
        rec["options"] = options
        if rec["fields"].get("renderedOptions"):
            rec["fields"]["renderedOptions"] = options
        (folder / RECORD).write_text(json.dumps(rec, indent=2) + "\n")
        folder.rename(root / key)


def counts(store: Store, slug: str, board: dict[str, Any]) -> dict[str, int]:
    """How many clips are filed, for each scene that has any."""
    root = store.project_dir(slug) / VERSIONS_DIR
    if not root.is_dir():
        return {}
    found = {s["id"]: sum(1 for _ in (root / s["id"]).glob(f"*/{RECORD}")) for s in board.get("shots") or []}
    return {sid: n for sid, n in found.items() if n}


def versions(store: Store, slug: str, board: dict[str, Any], shot: dict[str, Any]) -> list[dict[str, Any]]:
    """The scene's filed clips, newest first, for the page."""
    root = _root(store, slug, shot["id"])
    now = options_of(shot, board)
    out = []
    for folder in root.iterdir() if root.is_dir() else []:
        rec = _read(folder)
        if rec is None:
            continue
        fields, options = rec["fields"], rec.get("options")
        same = same_content(shot, board, folder.name, options)

        def link(value: Any) -> str | None:
            path = folder / str(value or "")[1:]
            return _url(store, path) if str(value or "").startswith("@") and path.is_file() else None
        clip = next((u for u in map(link, [fields.get("dubUrl") if fields.get("renderedDialogueSource") != "native"
                                           else None, *(fields.get("outputs") or [])]) if u), None)
        out.append({
            "key": folder.name, "options": options, "sameContent": same,
            # What has to change on the project, not the scene, to use it.
            "needs": {k: options.get(k, False) for k in ("resolution", "draft", "sketch", "halfTurbo", "detailedDraft", "model")
                      if options and options.get(k, False) != now[k]} if same else {},
            "otherStartFrame": bool(same and options.get("chain") != now.get("chain")),
            "status": fields.get("status"), "runtimeSeconds": fields.get("runtimeSeconds"),
            "renderedAs": fields.get("renderedAs"), "renderedWith": fields.get("renderedWith"),
            "renderedAt": rec.get("renderedAt"), "clipUrl": clip, "thumbUrl": link(fields.get("thumb")),
            "bytes": sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()),
        })
    return sorted(out, key=lambda v: v.get("renderedAt") or 0, reverse=True)


def delete(store: Store, slug: str, shot_id: str, key: str) -> None:
    folder = _folder(store, slug, shot_id, key)
    if not folder.is_dir():
        raise FileNotFoundError("that version is no longer there")
    shutil.rmtree(folder)
    if not any(folder.parent.iterdir()):
        folder.parent.rmdir()
