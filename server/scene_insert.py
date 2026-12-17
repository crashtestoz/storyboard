"""Put new scenes in the middle of the board, moving later clips along.

A scene's render lives in ``shots/NN``, numbered by its position on the board,
and the final cut reads each clip from its position (see scene_swap.py). So
putting a scene into the list on its own would leave every later scene
pointing at the clip of the scene before it. ``insert`` adds the scenes and
moves the later scenes' folders, the scene-numbered copies of their clips and
every stored path up to match.

Nothing about a later scene changes except its number, so a locked scene may
be moved up too: its words, settings and clip stay as they are.

On a board that plays to a soundtrack the later scenes do start later in the
song. Nothing is trimmed to hide that: a scene that performs to the song then
has a different stretch, so it shows as changed until it is rendered again or
a neighbour is shortened by the same amount. The AD's proposal says so before
it is applied (storyboard_chat.validate_actions).
"""

from __future__ import annotations

import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from .scene_swap import _rewrite, renumber_files
from .store import Store, artifact_filename, default_shot, new_id, render_fingerprint, slugify

MAX_SCENES = 24
# A new scene has no render, whatever the page sent.
NOT_RENDERED = ("status", "reason", "progress", "runtimeSeconds", "outputs", "validation", "thumb",
                "logUrl", "renderedAs", "renderFingerprint", "locked")


def _place(board: dict[str, Any], items: Any) -> tuple[list[dict], list[dict]]:
    """The scene list with the new scenes in it, and the new scenes."""
    if not isinstance(items, list) or not items or len(items) > MAX_SCENES:
        raise ValueError(f"Give between 1 and {MAX_SCENES} scenes to insert.")
    shots = list(board.get("shots") or [])
    used = {s.get("id") for s in shots}
    existing = set(used)
    added = []
    for item in items:
        fields = item.get("shot") if isinstance(item, dict) else None
        before = item.get("beforeShotId") if isinstance(item, dict) else None
        if not isinstance(fields, dict):
            raise ValueError("A scene to insert has no content.")
        if before not in existing:
            raise ValueError("The scene to insert before is not on this storyboard.")
        blank = default_shot(board.get("defaults"))
        shot = {**blank, **fields}
        for key in NOT_RENDERED:
            if key in blank:
                shot[key] = blank[key]
            else:
                shot.pop(key, None)
        if not isinstance(shot.get("id"), str) or not shot["id"] or shot["id"] in used:
            shot["id"] = new_id()
        used.add(shot["id"])
        # Directly before its successor, so several going to one place keep
        # the order they were given in.
        shots.insert(next(i for i, s in enumerate(shots) if s.get("id") == before), shot)
        added.append(shot)
    return shots, added


def _move_folders(project: Path, numbers: dict[int, int], name: str) -> list[tuple[Path, Path]]:
    """Rename ``shots/NN`` as *numbers* (old -> new, all upwards) says, from
    the last one down so no folder lands on another. Returns the renames."""
    shots_dir = project / "shots"
    done: list[tuple[Path, Path]] = []

    def move(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        done.append((src, dst))

    try:
        for old, new in sorted(numbers.items(), reverse=True):
            src, dst = shots_dir / f"{old:02d}", shots_dir / f"{new:02d}"
            if dst.exists():
                # Left by a scene deleted from the end: no scene on the board
                # owns it. Kept, but out of the way.
                move(dst, project / "work" / "unused-scene-folders" / f"{dst.name}-{uuid.uuid4().hex[:8]}")
            if src.exists():
                move(src, dst)
        for old, new in numbers.items():
            renumber_files(shots_dir / f"{new:02d}", name, old, new)
    except OSError:
        _put_back(project, numbers, name, done)
        raise
    return done


def _put_back(project: Path, numbers: dict[int, int], name: str, done: list[tuple[Path, Path]]) -> None:
    moved = {dst for _, dst in done}
    for old, new in numbers.items():
        folder = project / "shots" / f"{new:02d}"
        if folder in moved:
            renumber_files(folder, name, new, old)
    for src, dst in reversed(done):
        if dst.exists() and not src.exists():
            dst.rename(src)


def insert(store: Store, slug: str, items: Any) -> dict[str, Any]:
    """Insert *items* (``[{shot, beforeShotId}]``) on disk and on the board.
    The caller checks that nothing is rendering or assembling. Returns
    ``{board, summary}``."""
    board = store.load(slug)
    old_shots = board.get("shots") or []
    shots, added = _place(board, items)
    new_ids = {s["id"] for s in added}
    at = {s["id"]: n for n, s in enumerate(shots, 1)}
    numbers = {n: at[s["id"]] for n, s in enumerate(old_shots, 1) if at[s["id"]] != n}
    current = {s["id"] for s in old_shots
               if s.get("renderFingerprint") and s["renderFingerprint"] == render_fingerprint(s, board)}

    name = board.get("name") or "storyboard"
    safe = slugify(slug)
    project = store.project_dir(slug)
    # The board as it was, in case this has to be undone by hand.
    backups = project / "work" / "board-backups"
    backups.mkdir(parents=True, exist_ok=True)
    shutil.copy2(store.board_path(slug),
                 backups / f"before-insert-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.json")

    folder = re.compile(rf"({re.escape(safe)}/shots/)(\d+)(/)")

    def fix(text: str) -> str:
        found = folder.search(text)
        new = numbers.get(int(found.group(2))) if found else None
        if new is None:
            return text
        old = int(found.group(2))
        head, tail = text[:found.start()], text[found.end():]
        return (f"{head}{found.group(1)}{new:02d}/"
                + f"/{tail}".replace("/" + artifact_filename(name, old, "", ""),
                                     "/" + artifact_filename(name, new, "", ""))[1:])

    # New scenes too: one may reuse a picture from a scene that moves.
    board["shots"] = _rewrite(shots, fix)
    for key in ("styleRefs", "characters"):
        if key in board:
            board[key] = _rewrite(board[key], fix)
    for shot in board["shots"]:
        ref = shot.get("startRef")
        if isinstance(ref, dict) and ref.get("kind") == "chain" and ref.get("from") in at \
                and re.fullmatch(r"last frame of shot \d+", str(ref.get("label") or "")):
            ref["label"] = f"last frame of shot {at[ref['from']]}"
    # A scene that was current is re-stamped for its renumbered paths only:
    # measured with the scenes in their old places, so one that now has
    # another stretch of the song still shows as changed.
    as_it_was = {**board, "shots": [s for s in board["shots"] if s["id"] not in new_ids]}
    for shot in as_it_was["shots"]:
        if shot["id"] in current:
            shot["renderFingerprint"] = render_fingerprint(shot, as_it_was)

    final = board.get("finalVideo")
    if isinstance(final, dict) and final:
        final["settingsFingerprint"] = ""     # joined without the new scenes: out of date
    # An open tab holds the old list: make it reload before it can save.
    board["externalEditRevision"] = uuid.uuid4().hex

    done = _move_folders(project, numbers, name)
    try:
        board = store.save(slug, board)
    except Exception:
        _put_back(project, numbers, name, done)
        raise
    where = [at[s["id"]] for s in added]
    titles = ", ".join(f"scene {n} “{' '.join(str(s.get('title') or 'Untitled').split())[:50]}”"
                       for n, s in sorted(zip(where, added), key=lambda p: p[0]))
    return {"board": board,
            "summary": f"Inserted {titles}. The scenes after {'it' if len(added) == 1 else 'them'} "
                       "moved up, clips included."}
