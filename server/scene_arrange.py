"""Change the list of scenes and keep every rendered clip with its scene.

A scene's render lives in ``shots/NN``, numbered by its position on the board,
and the final cut reads each clip from its position (see scene_swap.py). So
whenever scenes are moved, deleted or added mid-board the numbered folders
have to move too. ``rearrange`` is the one place that does it: the folders,
the scene-numbered copies of the clips inside them, and every stored path.
``arrange`` is the page's drag and Delete; ``change`` is the same thing said as
"delete these" and "move these after that one", for Storyboard AD and MCP;
scene_insert.py adds new scenes.

Nothing about a scene changes except its number. On a board that plays to a
soundtrack a scene that performs to the song may get another stretch of it;
it then shows as changed, and nothing is trimmed to hide that.

A deleted scene's folder is kept, under ``work/deleted-scenes``: left in
``shots`` its clip would be taken for that of whichever scene gets the number.
"""

from __future__ import annotations

import copy
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from . import scene_versions
from .scene_swap import _rewrite, renumber_files
from .store import Store, artifact_filename, render_fingerprint, slugify


def _move_folders(project: Path, numbers: dict[int, int], gone: dict[int, Path],
                  name: str) -> list[tuple[Path, Path]]:
    """Renumber ``shots/NN`` as *numbers* (old -> new) says and put the
    folders of *gone* (old -> destination) there. Returns the renames."""
    shots_dir = project / "shots"
    tag = uuid.uuid4().hex[:8]
    done: list[tuple[Path, Path]] = []

    def move(src: Path, dst: Path) -> None:
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            done.append((src, dst))

    holding = shots_dir / f".arrange-{tag}"
    try:
        for old, kept in gone.items():
            move(shots_dir / f"{old:02d}", kept)
        # All out of the way first: the new numbers are other scenes' old ones.
        for old in numbers:
            move(shots_dir / f"{old:02d}", holding / f"{old:02d}")
        for old, new in numbers.items():
            # Whatever still has the number belongs to no scene on the board
            # (left by a scene deleted before deleting moved folders). Kept.
            move(shots_dir / f"{new:02d}", project / "work" / "unused-scene-folders" / f"{new:02d}-{tag}")
            move(holding / f"{old:02d}", shots_dir / f"{new:02d}")
        for old, new in numbers.items():
            renumber_files(shots_dir / f"{new:02d}", name, old, new)
    except OSError:
        _put_back(project, numbers, name, done)
        raise
    finally:
        if holding.is_dir() and not any(holding.iterdir()):
            holding.rmdir()
    return done


def _put_back(project: Path, numbers: dict[int, int], name: str, done: list[tuple[Path, Path]]) -> None:
    moved = {dst for _, dst in done}
    for old, new in numbers.items():
        folder = project / "shots" / f"{new:02d}"
        if folder in moved:
            renumber_files(folder, name, new, old)
    for src, dst in reversed(done):
        if dst.exists() and not src.exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            dst.rename(src)


def rearrange(store: Store, slug: str, board: dict[str, Any], shots: list[dict[str, Any]],
              why: str) -> dict[str, Any]:
    """Make *shots* the scene list of *board* (as loaded), on disk too, and
    return the saved board. A scene of the old list that is not in *shots* is
    deleted; one that was not in the old list is new and has no render. *why*
    names the backup. The caller checks that nothing is rendering here."""
    as_loaded = copy.deepcopy(board)          # to compare with, once the paths have changed
    old_shots = as_loaded.setdefault("shots", [])
    at = {s["id"]: n for n, s in enumerate(shots, 1)}
    old_ids = {s["id"] for s in old_shots}
    numbers = {n: at[s["id"]] for n, s in enumerate(old_shots, 1) if at.get(s["id"], n) != n}
    current = {s["id"] for s in old_shots
               if s.get("renderFingerprint") and s["renderFingerprint"] == render_fingerprint(s, board)}

    name = board.get("name") or "storyboard"
    safe = slugify(slug)
    project = store.project_dir(slug)
    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    gone = {n: project / "work" / "deleted-scenes" / f"{n:02d}-{slugify(s.get('title') or '')[:40]}-{stamp}"
            for n, s in enumerate(old_shots, 1) if s["id"] not in at}
    # The board as it was, in case this has to be undone by hand.
    backups = project / "work" / "board-backups"
    backups.mkdir(parents=True, exist_ok=True)
    shutil.copy2(store.board_path(slug), backups / f"before-{why}-{stamp}.json")

    folder = re.compile(rf"({re.escape(safe)}/)shots/(\d+)/")

    def fix(text: str) -> str:
        found = folder.search(text)
        old = int(found.group(2)) if found else None
        if old in gone:
            return (text[:found.start()] + found.group(1) + gone[old].relative_to(project).as_posix()
                    + "/" + text[found.end():])
        if old not in numbers:
            return text
        new = numbers[old]
        tail = f"/{text[found.end():]}".replace("/" + artifact_filename(name, old, "", ""),
                                                "/" + artifact_filename(name, new, "", ""))
        return f"{text[:found.start()]}{found.group(1)}shots/{new:02d}{tail}"

    # New and deleted scenes too: a scene may use a picture from another's folder.
    fixed = {s["id"]: _rewrite(s, fix) for s in [*old_shots, *shots]}
    for key in ("styleRefs", "characters"):
        if key in board:
            board[key] = _rewrite(board[key], fix)
    for shot in fixed.values():
        ref = shot.get("startRef")
        if isinstance(ref, dict) and ref.get("kind") == "chain" and ref.get("from") in at \
                and re.fullmatch(r"last frame of shot \d+", str(ref.get("label") or "")):
            ref["label"] = f"last frame of shot {at[ref['from']]}"
    # A scene that was current is re-stamped for its renumbered paths only:
    # measured with the scenes in their old places, so one that now has
    # another stretch of the song still shows as changed.
    as_it_was = {**board, "shots": [fixed[s["id"]] for s in old_shots]}
    for shot in as_it_was["shots"]:
        if shot["id"] in current:
            shot["renderFingerprint"] = render_fingerprint(shot, as_it_was)
        if isinstance(shot.get("renderedOptions"), dict):
            shot["renderedOptions"] = _rewrite(shot["renderedOptions"], fix)
    board["shots"] = [fixed[s["id"]] for s in shots]

    final = board.get("finalVideo")
    if isinstance(final, dict) and final:
        final["settingsFingerprint"] = ""     # joined from the old list: out of date
    # An open tab holds the old list: make it reload before it can save.
    board["externalEditRevision"] = uuid.uuid4().hex

    done = _move_folders(project, numbers, gone, name)
    try:
        saved = store.save(slug, board)
    except Exception:
        _put_back(project, numbers, name, done)
        raise
    for n, shot in enumerate(old_shots, 1):
        kept = project / scene_versions.VERSIONS_DIR / shot["id"]
        if n in gone and kept.is_dir():       # a deleted scene's versions go with its clip
            gone[n].mkdir(parents=True, exist_ok=True)
            kept.rename(gone[n] / "versions")
        elif kept.is_dir():
            scene_versions.restamp(store, slug, shot, as_loaded, fixed[shot["id"]], as_it_was, fix)
    return saved


def _named(index: int, shot: dict[str, Any]) -> str:
    return f"Shot {index + 1} “{shot.get('title') or 'Untitled'}”"


def check_locked(shots: list[dict[str, Any]], order: list[str]) -> None:
    """Refuse an *order* that would move or delete a locked scene."""
    for index, shot in enumerate(shots):
        if shot.get("locked") and (shot["id"] not in order or order.index(shot["id"]) != index):
            raise ValueError(f"{_named(index, shot)} is locked, and this change would move or delete it. Unlock it first.")


def order_after(shots: list[dict[str, Any]], changes: Any) -> list[str]:
    """The scene ids as *changes* leave them, made one after the other:
    ``{"delete": [ids]}``, or ``{"move": [ids]}`` with ``"after"`` or
    ``"before"`` (an id; the end of the board without either). Scenes moved
    together end up side by side, in the order they are listed."""
    order = [s["id"] for s in shots]
    if not isinstance(changes, list) or not changes:
        raise ValueError("Say which scenes to delete or move.")
    for change in changes:
        kinds = [k for k in ("delete", "move") if isinstance(change, dict) and k in change]
        ids = change[kinds[0]] if len(kinds) == 1 else None
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids) \
                or len(set(ids)) != len(ids):
            raise ValueError("Each change is either a delete or a move, with a list of different scene ids.")
        if any(i not in order for i in ids):
            raise ValueError("One of the scenes to delete or move is not on this storyboard.")
        rest = [i for i in order if i not in ids]
        if kinds == ["move"]:
            after, before = change.get("after"), change.get("before")
            if after and before:
                raise ValueError("Give the scene to move after or the one to move before, not both.")
            anchor = after or before
            if anchor and anchor not in rest:
                raise ValueError("A scene can only be moved next to another scene that is on this storyboard "
                                 "and is not being moved with it.")
            at = rest.index(anchor) + (1 if after else 0) if anchor else len(rest)
            rest[at:at] = ids
        order = rest
    return order


def broken_chains(shots: list[dict[str, Any]], order: list[str], skip: set[str] = frozenset()) -> list[str]:
    """What *order* does to scenes that start from another scene's last frame:
    a sentence for each chain that worked before and will not any more.
    Scenes in *skip* are left out."""
    was = {s["id"]: n for n, s in enumerate(shots)}
    now = {sid: n for n, sid in enumerate(order)}
    out = []
    for index, shot in enumerate(shots):
        ref = shot.get("startRef")
        if shot["id"] not in now or shot["id"] in skip or not isinstance(ref, dict) or ref.get("kind") != "chain":
            continue
        source = ref.get("from")
        if was.get(source, index) >= index:
            continue                                      # already broken
        if source not in now or now[source] >= now[shot["id"]]:
            why = "is deleted" if source not in now else "would come after it"
            out.append(f"{_named(index, shot)} starts from the last frame of {_named(was[source], shots[was[source]])}, "
                       f"which {why}: it will not render until its start frame is changed.")
    return out


def change(store: Store, slug: str, changes: Any) -> dict[str, Any]:
    """Delete and move scenes as *changes* say (see ``order_after``), clips
    included, in one step. Returns ``{board, summary}``."""
    shots = store.load(slug).get("shots") or []
    order = order_after(shots, changes)
    broken = broken_chains(shots, order)
    board = arrange(store, slug, order)
    now = {sid: n for n, sid in enumerate(order, 1)}
    asked = {i for c in changes for i in c.get("move") or []}
    gone = [_named(n, s) for n, s in enumerate(shots) if s["id"] not in now]
    moved = [f"{_named(n, s)} is now shot {now[s['id']]}" for n, s in enumerate(shots)
             if s["id"] in asked and now.get(s["id"], n + 1) != n + 1]
    parts = []
    if gone:
        parts.append(f"Deleted {', '.join(gone)}. Any rendered files are kept in the project's work/deleted-scenes folder.")
    if moved:
        parts.append(f"{'; '.join(moved)}.")
    if not parts:
        parts.append("The scenes were already in that order." if order == [s["id"] for s in shots]
                     else "The scenes are in their new order.")
    return {"board": board, "summary": " ".join(parts + broken)}


def arrange(store: Store, slug: str, order: Any) -> dict[str, Any]:
    """Put the scenes in *order* (a list of ids) and delete those not in it."""
    board = store.load(slug)
    shots = board.get("shots") or []
    by_id = {s["id"]: s for s in shots}
    if not isinstance(order, list) or len(set(map(str, order))) != len(order) or any(i not in by_id for i in order):
        raise ValueError("The scenes on this storyboard have changed. Reload the page and try again.")
    check_locked(shots, order)
    if order == [s["id"] for s in shots]:
        return board
    return rearrange(store, slug, board, [by_id[i] for i in order],
                     "delete" if len(order) < len(shots) else "move")


def detached_by(store: Store, slug: str, current: dict[str, Any], incoming: dict[str, Any]) -> str:
    """A scene with files in ``shots/NN`` that saving *incoming* as it is
    would move or drop without them, as "Shot 3 “Title”", or ""."""
    at = {s.get("id"): n for n, s in enumerate(incoming.get("shots") or [])}
    shots_dir = store.project_dir(slug) / "shots"
    for index, shot in enumerate(current.get("shots") or []):
        if at.get(shot.get("id")) != index and (shots_dir / f"{index + 1:02d}").is_dir():
            return _named(index, shot)
    return ""
