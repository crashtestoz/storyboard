"""Render-aware evidence for the AD. Hints are questions, never a quality score."""
import re

from . import h3_inputs, song_sync
from .backends.vpipe_backend import (
    SKETCH_STYLE_PREFIX, _effective_video_model, _reference_bindings,
    _resolved_prompt, dialogue_warning,
)
from .video_recreation import effective_shot


INSTRUCTIONS = """
MINIMAX H3 RENDER ACCURACY — always check every prompt you assess, create or
revise before answering. Use h3Review as evidence. Its hints are fallible.
Even with no hints, mentally stage the shot using only what H3 receives.
Compare the author’s intent, notes and adjacent cuts with the assembled prompt,
bound inputs and kept seconds. H3 cannot read chat, notes or earlier shots.
- Can you draw the opening frame? Check subject count, identity, framing, depth,
  screen positions, gaze, setting and light. Portraits supply appearance alone.
  Native keyframes anchor endpoints. Ref2VA pictures guide them more loosely.
- Follow each named performer through one achievable action to a clear end
  state. Check hands, props, travel direction and eyelines across the cut.
- Walk the action beat by beat before returning any prompt you write or
  revise. At each beat note what each hand holds and what every set-down
  object rests on. Fix any beat where a full hand opens, takes, shakes or
  uses something; where a door, lid or object moves with no one moving it;
  where something stands tilted at an angle with nothing to lean on;
  where someone opens, closes or handles something without facing it
  (write the turn toward it first); or where something passes through a
  solid object. Count the beats: about
  1.2 to 1.5 seconds each must fit the kept seconds, or lengthen the scene
  or cut beats.
  Check camera direction and speed against actor motion and video references.
- Fit beats inside the kept interval. For vocals, identify the performer,
  mouth visibility and line timing. Keep listeners silent where appropriate.
  Check lyric cues against available timings. Never invent sync or evidence.
- Fix material ambiguities in proposed writing before returning it. Preserve
  intentional stillness and creative choices. Use concise visible details,
  avoid duplicating supplied context or copying generated tokens into edits.
  When reviewing, explain the most likely visible error and smallest useful
  fix, or say what is already clear. Never promise a render result. Keep the
  check silent on unrelated requests and respect the requested edit scope.
"""


def hints(shot, board, seconds):
    """Conservative cues for inspection. Leave semantic judgments to the AD."""
    text = (shot.get("prompt") or "").strip().lower()
    video = shot.get("referenceVideos")
    opening = shot.get("startRef") or video or shot.get("referenceImages")
    if not text:
        yield "Check what should move or hold during the shot."
        return
    staging = " ".join([text, (board.get("sceneDescription") or "").lower(),
                        (board.get("renderStyle") or "").lower()])
    if not opening:
        if not re.search(r"\b(wide|medium|close|portrait|full[- ]body|tight|establishing|overhead|pov|macro|long shot|waist|chest|framed|two[- ]shot)\b", staging):
            yield "Check opening framing and subject size."
        if len(shot.get("characterIds") or []) > 1 and not re.search(
                r"\b(left|right|centre|center|behind|beside|opposite|foreground|background|between|facing|next to)\b", staging):
            yield "Check where each performer stands and who faces whom."
    if not video and re.fullmatch(r"(?:a )?(?:wide shot|medium shot|close[- ]up|two[- ]shot)[.!]?", text):
        yield "Check the subject and what should move or hold in frame."
    if not video and re.fullmatch(r"(?:[\w@-]+ ){0,3}(?:performs?|dances?|sings?|moves?|acts?)[.!]?", text):
        yield "Specify a visible gesture or held pose and how it ends."
    if not video and re.search(r"\b(?:same as before|as in the previous shot|as before|continues from last shot)\b", text):
        yield "Check which earlier details actually carry into this shot."
    if (re.search(r"\b(?:locked[- ]off|static camera|camera stays still)\b", text)
            and re.search(r"\b(?:camera (?:slowly )?(?:pans|tracks|tilts|moves|pushes)|dolly in|dolly out)\b", text)):
        yield "Check whether the camera holds or moves, and when."
    if len(re.findall(r"\bthen\b", text)) >= max(2, seconds):
        yield "Check whether the successive actions fit the kept time."


def review(shot, board, backend="h3c"):
    if _effective_video_model(shot, board)[0] != "ref2va":
        return None
    data = {"hints": [], "warnings": []}
    try:
        shot = effective_shot(shot, board)
        mode, reason = h3_inputs.route(shot, board) if backend == "h3c" else ("ref2va", "")
        frames = song_sync.render_frames(shot, board)
        start = song_sync.trim_start(shot)
        duration = song_sync.kept_frames(shot, board) / song_sync.FPS
        data.update({"model": mode, "generatedSeconds": round(frames / song_sync.FPS, 3),
                "keptSeconds": [round(start, 3), round(start + duration, 3)],
                "hints": list(hints(shot, board, duration))})
        if reason:
            data["warnings"].append(reason)
        if mode == "fl2va":
            data["nativeFrames"] = [k for k in ("startRef", "endRef") if shot.get(k)]
        inputs = h3_inputs.prompt_inputs({**shot, "frames": frames}, mode)
        refs = _reference_bindings(inputs, board, "ref2va")
        data["bindings"] = [{k: ref[k] for k in ("token", "name", "role")} for ref in refs]
        defaults = board.get("defaults") or {}
        sketch = bool(defaults.get("draft") and defaults.get("sketch"))
        if not sketch and (warning := dialogue_warning(shot, board, "ref2va")):
            data["warnings"].append(warning)
        prompt = _resolved_prompt(inputs, board, with_audio=not sketch, model="ref2va")
        data["prompt"] = f"{SKETCH_STYLE_PREFIX} {prompt}" if sketch else prompt
    except ValueError as exc:
        data["warnings"].append(f"H3 may fail to render. {exc}")
    return data


def context(board, focus, backend):
    """Only duplicate full render text for the focus. Group recurring hints."""
    details, grouped = {}, {}
    shots = board.get("shots") or []
    for n, shot in enumerate(shots, 1):
        data = review(shot, board, backend)
        if data is None:
            continue
        if len(shots) == 1 or n in focus:
            details[str(n)] = data
        else:
            for hint in data["hints"] + data["warnings"]:
                grouped.setdefault(hint, []).append(n)
    return {"byScene": details, "otherHintsBySceneNumber": grouped}
