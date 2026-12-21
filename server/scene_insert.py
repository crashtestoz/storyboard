"""Put new scenes in the middle of the board, moving later clips along.

A scene's render lives in ``shots/NN``, numbered by its position on the board,
and the final cut reads each clip from its position (see scene_swap.py). So
putting a scene into the list on its own would leave every later scene
pointing at the clip of the scene before it. ``insert`` adds the scenes, and
scene_arrange.py moves the later scenes' files and stored paths up to match.

Nothing about a later scene changes except its number, so a locked scene may
be moved up too: its words, settings and clip stay as they are.

On a board that plays to a soundtrack the later scenes do start later in the
song. Nothing is trimmed to hide that: a scene that performs to the song then
has a different stretch, so it shows as changed until it is rendered again or
a neighbour is shortened by the same amount. The AD's proposal says so before
it is applied (storyboard_chat.validate_actions).
"""

from __future__ import annotations

from typing import Any

from .scene_arrange import rearrange
from .store import Store, default_shot, new_id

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


def insert(store: Store, slug: str, items: Any) -> dict[str, Any]:
    """Insert *items* (``[{shot, beforeShotId}]``) on disk and on the board.
    The caller checks that nothing is rendering or assembling. Returns
    ``{board, summary}``."""
    board = store.load(slug)
    shots, added = _place(board, items)
    board = rearrange(store, slug, board, shots, "insert")
    at = {s["id"]: n for n, s in enumerate(shots, 1)}
    where = [at[s["id"]] for s in added]
    titles = ", ".join(f"scene {n} “{' '.join(str(s.get('title') or 'Untitled').split())[:50]}”"
                       for n, s in sorted(zip(where, added), key=lambda p: p[0]))
    return {"board": board,
            "summary": f"Inserted {titles}. The scenes after {'it' if len(added) == 1 else 'them'} "
                       "moved up, clips included."}
