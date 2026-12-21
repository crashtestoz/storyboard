"""Decide which H3 inputs can travel together before composing the prompt."""
from . import song_sync
from .dubbing import speaker_for
from .video_recreation import effective_shot


def route(shot: dict, board: dict) -> tuple[str, str]:
    """Return h3.c transformer and, when requested anchors can't be used, why."""
    shot = effective_shot(shot, board)
    anchors = [shot.get(k) for k in ("startRef", "endRef") if shot.get(k)]
    wanted = set(shot.get("characterIds") or [])
    portraits = any(c.get("id") in wanted and c.get("image") for c in board.get("characters") or [])
    native = bool(shot.get("nativeFrames") and anchors)
    if shot.get("referenceImages") or shot.get("referenceVideos") or portraits or shot.get("recreationAdapter"):
        return "ref2va", "Extra images, cast portraits or video require reference mode." if native else ""
    if not anchors:
        return "fl2va", ""
    if not native:
        return "ref2va", ""
    if any(isinstance(ref, dict) and ref.get("tag") for ref in anchors):
        return "ref2va", "Tagged pictures require reference mode."
    if song_sync.window(shot, board):
        return "ref2va", "Soundtrack sync requires reference mode."
    if (shot.get("dialogue") or "").strip() and shot.get("dialogueSource") != "recording":
        if ((speaker_for(shot, board) or {}).get("voice") or {}).get("path"):
            return "ref2va", "Voice cloning requires reference mode."
    return "fl2va", ""


def prompt_inputs(shot: dict, transformer: str) -> dict:
    """Native keyframes use dedicated ports, with no numbered picture bindings."""
    if transformer == "fl2va":
        return {**shot, "startRef": None, "endRef": None}
    return shot
