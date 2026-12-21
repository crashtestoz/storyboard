"""Exchange two scenes' places in the cut, rendered clips and all.

A scene's render lives in ``shots/NN``, numbered by its position on the board,
and the final cut reads each clip from its position. So reordering the scene
list on its own leaves every moved scene pointing at another scene's clip.
Putting an instrument close-up where its instrument plays is exactly such a
move, and the scenes involved are already rendered.

``swap`` exchanges two scenes: their places in the list, their folders, the
scene-numbered copies of their clips inside those folders, and every stored
path that named either folder.

On a board that plays to a soundtrack nothing else may move, or every scene
after the first of the two would slide against the song. So there each scene
takes over the *length* of the place it moves into: its clip is cut to that
length by its trims (the end is trimmed first; the trimmed-off head is used
when more is needed). A clip shorter than its new place is refused, with what
would make it fit. On a board without a soundtrack the scenes keep their own
lengths.

A scene that performs to the song (it sings, or plays to its stretch) was
rendered against the stretch it is leaving. Its render fingerprint includes
that stretch, so the swap leaves it marked changed and it has to be rendered
again; a silent cutaway is still current.
"""

from __future__ import annotations

import copy
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from . import scene_versions, song_sync
from .store import Store, artifact_filename, render_fingerprint, slugify

FPS = song_sync.FPS


def _frames(seconds: Any) -> int:
    try:
        return max(0, round(float(seconds or 0) * FPS))
    except (TypeError, ValueError):
        return 0


def _kept(shot: dict[str, Any]) -> int:
    """Frames of the scene that are in the cut."""
    return max(0, int(shot.get("frames") or 0) - _frames(shot.get("trimIn")) - _frames(shot.get("trimOut")))


def keeps_time(board: dict[str, Any]) -> bool:
    """Does the cut play to a soundtrack, so that no scene may slide?"""
    s = board.get("soundtrack") if isinstance(board.get("soundtrack"), dict) else {}
    ref = (board.get("assembly") or {}).get("backgroundAudio") or {}
    return bool(s.get("enabled") or ref.get("path"))


def _label(index: int, shot: dict[str, Any]) -> str:
    title = " ".join(str(shot.get("title") or "").split())
    return f"scene {index + 1}" + (f" “{title[:50]}”" if title else "")


def _fit(shot: dict[str, Any], kept: int, label: str, place: str) -> dict[str, float]:
    """The trims that make *shot* last *kept* frames in the cut."""
    total, head = int(shot.get("frames") or 0), _frames(shot.get("trimIn"))
    if total < kept:
        raise ValueError(
            f"{label[0].upper() + label[1:]} is {total / FPS:.2f}s long, too short for the {kept / FPS:.2f}s "
            f"place {place} holds, and on a board with a soundtrack a swap must not move any other "
            f"scene. Make it at least {kept / FPS:.2f}s long and render it first, or swap it with a "
            "scene whose place is no longer than it is.")
    if total - head < kept:
        head = total - kept        # not enough after its trim-in: take some of the head back
    return {"trimIn": round(head / FPS, 4), "trimOut": round((total - head - kept) / FPS, 4)}


def plan(board: dict[str, Any], a_id: str, b_id: str) -> dict[str, Any]:
    """What swapping the two scenes would do: ``{first, second, trims, fit}``
    with *first* < *second* as list positions and *trims* by scene id.
    Raises ValueError with a sentence for the user when it cannot be done."""
    shots = board.get("shots") or []
    at = {s.get("id"): i for i, s in enumerate(shots)}
    if a_id not in at or b_id not in at:
        raise ValueError("One of the two scenes is not on this storyboard.")
    if a_id == b_id:
        raise ValueError("A scene cannot be swapped with itself.")
    i, j = sorted((at[a_id], at[b_id]))
    for index in (i, j):
        if shots[index].get("locked"):
            raise ValueError(f"{_label(index, shots[index])[0].upper() + _label(index, shots[index])[1:]} "
                             "is locked. Unlock it before moving it.")
    moving = {shots[i].get("id"), shots[j].get("id")}
    for index, shot in enumerate(shots):
        for key in ("startRef", "endRef"):
            ref = shot.get(key)
            if isinstance(ref, dict) and ref.get("kind") == "chain" and (
                    shot.get("id") in moving or ref.get("from") in moving):
                source = at.get(ref.get("from"))
                raise ValueError(
                    f"{_label(index, shot)[0].upper() + _label(index, shot)[1:]} starts from the last frame of "
                    f"scene {source + 1 if source is not None else '?'} (a chained frame), and a chain depends "
                    "on the order of the scenes. Remove the chain before swapping either of them.")
    fit = keeps_time(board)
    trims: dict[str, dict[str, float]] = {}
    if fit:
        first, second = shots[i], shots[j]
        trims[first["id"]] = _fit(first, _kept(second), _label(i, first), f"scene {j + 1}")
        trims[second["id"]] = _fit(second, _kept(first), _label(j, second), f"scene {i + 1}")
    for index, shot, to in ((i, shots[i], j), (j, shots[j], i)):
        fitted = {**shot, **trims.get(shot["id"], {})}
        cross = float(shot.get("crossfadeSeconds") or 0)
        if to and cross and cross * FPS >= _kept(fitted):
            raise ValueError(f"{_label(index, shot)[0].upper() + _label(index, shot)[1:]} has a {cross:g}s crossfade, "
                             f"as long as the place it would move into. Shorten the crossfade first.")
    return {"first": i, "second": j, "trims": trims, "fit": fit}


def _rewrite(node: Any, fix) -> Any:
    if isinstance(node, str):
        return fix(node)
    if isinstance(node, list):
        return [_rewrite(v, fix) for v in node]
    if isinstance(node, dict):
        return {k: _rewrite(v, fix) for k, v in node.items()}
    return node


def renumber_files(folder: Path, name: str, old: int, new: int) -> None:
    """Rename the files in *folder* that are named for scene *old* to *new*."""
    if not folder.is_dir():
        return
    was, now = artifact_filename(name, old, "", ""), artifact_filename(name, new, "", "")
    for path in list(folder.rglob("*")):
        if path.is_file() and path.name.startswith(was):
            path.rename(path.with_name(now + path.name[len(was):]))


def _move_folders(shots_dir: Path, i: int, j: int, name: str) -> None:
    """Exchange ``shots/II`` and ``shots/JJ`` (either may not exist yet), and
    renumber the scene-named copies of stills and clips inside them."""
    first, second = shots_dir / f"{i + 1:02d}", shots_dir / f"{j + 1:02d}"
    holding = shots_dir / f".swap-{uuid.uuid4().hex[:8]}"
    done: list[tuple[Path, Path]] = []

    def move(src: Path, dst: Path) -> None:
        if src.exists():
            src.rename(dst)
            done.append((src, dst))

    try:
        move(first, holding)
        move(second, first)
        move(holding, second)
    except OSError:
        for src, dst in reversed(done):      # put back whatever did move
            if dst.exists() and not src.exists():
                dst.rename(src)
        raise
    for folder, old, new in ((first, j, i), (second, i, j)):
        renumber_files(folder, name, old + 1, new + 1)


def swap(store: Store, slug: str, a_id: str, b_id: str) -> dict[str, Any]:
    """Swap the two scenes on disk and on the board. The caller checks that
    nothing is rendering or assembling. Returns ``{board, summary, rerender}``:
    the saved board, a sentence for the user, and the ids of the two scenes
    that now need rendering again."""
    board = store.load(slug)
    todo = plan(board, a_id, b_id)
    i, j = todo["first"], todo["second"]
    shots = board["shots"]
    first, second = shots[i], shots[j]
    was_current = {s["id"]: bool(s.get("renderFingerprint"))
                   and s.get("renderFingerprint") == render_fingerprint(s, board) for s in (first, second)}
    before = {s["id"]: _kept(s) for s in (first, second)}

    for shot in (first, second):
        shot.update(todo["trims"].get(shot["id"], {}))
    shots[i], shots[j] = second, first
    # With the old paths still in place: what each scene's fingerprint is
    # after the move itself. Only a difference beyond this one is the paths.
    moved = {s.get("id"): render_fingerprint(s, board) for s in shots}

    safe = slugify(slug)
    project = store.project_dir(slug)
    # The board as it was, in case the swap has to be undone by hand.
    backups = project / "work" / "board-backups"
    backups.mkdir(parents=True, exist_ok=True)
    shutil.copy2(store.board_path(slug),
                 backups / f"before-swap-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.json")
    _move_folders(project / "shots", i, j, board.get("name") or "storyboard")
    try:
        board = _finish(store, slug, board, shots, i, j, moved, safe)
    except Exception:
        # The board on disk still has the old order: put the folders back.
        _move_folders(project / "shots", i, j, board.get("name") or "storyboard")
        raise
    return _result(board, todo, first, second, was_current, before, i, j)


def _finish(store: Store, slug: str, board: dict[str, Any], shots: list, i: int, j: int,
            moved: dict[str, str], safe: str) -> dict[str, Any]:
    """Repoint the stored paths at the moved folders and save the board."""
    a, b = f"{i + 1:02d}", f"{j + 1:02d}"
    folder = re.compile(rf"({re.escape(safe)}/shots/)({a}|{b})(/)")
    name = board.get("name") or "storyboard"
    named = {n: artifact_filename(name, int(n), "", "") for n in (a, b)}

    def fix(text: str) -> str:
        if f"{safe}/shots/" not in text:
            return text
        text = folder.sub(lambda m: m.group(1) + (b if m.group(2) == a else a) + m.group(3), text)
        # A file named for the scene number it had is now in the other folder
        # under the other number.
        return (text.replace(f"/shots/{b}/{named[a]}", f"/shots/{b}/{named[b]}")
                    .replace(f"/shots/{a}/{named[b]}", f"/shots/{a}/{named[a]}"))

    as_moved = copy.deepcopy({**board, "shots": shots})
    board["shots"] = _rewrite(shots, fix)
    for key in ("styleRefs", "characters"):
        if key in board:
            board[key] = _rewrite(board[key], fix)
    for shot in board["shots"]:
        # A scene that was current and only had a path renumbered is still current.
        recorded = shot.get("renderFingerprint")
        if recorded and recorded == moved.get(shot.get("id")):
            shot["renderFingerprint"] = render_fingerprint(shot, board)

    final = board.get("finalVideo")
    if isinstance(final, dict) and final:
        final["settingsFingerprint"] = ""     # joined in the old order: out of date
    # An open tab holds the old order: make it reload before it can save.
    board["externalEditRevision"] = uuid.uuid4().hex
    saved = store.save(slug, board)
    for old, new in zip(as_moved["shots"], board["shots"]):
        scene_versions.restamp(store, slug, old, as_moved, new, board, fix)
    return saved


def _result(board: dict[str, Any], todo: dict[str, Any], first: dict, second: dict,
            was_current: dict[str, bool], before: dict[str, int], i: int, j: int) -> dict[str, Any]:
    by_id = {s["id"]: (n, s) for n, s in enumerate(board["shots"])}
    rerender = [sid for sid in (first["id"], second["id"])
                if was_current[sid] and by_id[sid][1].get("renderFingerprint") != render_fingerprint(by_id[sid][1], board)]
    parts = [f"Swapped scenes {i + 1} and {j + 1}, clips included."]
    for sid in (second["id"], first["id"]):
        n, shot = by_id[sid]
        title = " ".join(str(shot.get("title") or "").split())[:50]
        change = _kept(shot) - before[sid]
        parts.append(f"Scene {n + 1} is now “{title}”" + (
            f", cut from {before[sid] / FPS:.2f}s to {_kept(shot) / FPS:.2f}s to fit its place" if change < 0 else
            f", running {_kept(shot) / FPS:.2f}s instead of {before[sid] / FPS:.2f}s to fill its place" if change > 0 else "")
            + (" — it performed to the stretch of the song it left, so it needs rendering again" if sid in rerender else "") + ".")
    if not todo["fit"]:
        parts.append("The scenes kept their own lengths, so scenes between them start at new times.")
    parts.append("Assemble the final video again to see it.")
    return {"board": board, "summary": " ".join(parts), "rerender": rerender}
