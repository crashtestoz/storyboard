"""The prompt layout MiniMax H3 was trained on, built from a board's fields.

H3 does not read a prompt the way a chat model reads an instruction. Its
hosted service rewrites whatever the user typed into a fixed layout before
the model sees it, and the released checkpoints expect that layout too
(h3.c and vpipe both pass the prompt through verbatim). MiniMax documents
it in two guides in the model repository -- local copies are in
``storyboard-work/h3-prompt-guides/``:

* ``VIDEO_PROMPT_WRITING_GUIDE_ref_en.md`` -- "full-reference mode", which
  is Ref2VA: six sections, in this order, each header on its own line::

      subject_definitions:
      summary:
      retention_analysis:
      detailed_description:
      overall_soundscape:
      non_diegetic_music:

* ``VIDEO_PROMPT_WRITING_GUIDE_base_en.md`` -- no references at all: three
  fields, ``integrated_multimodal_description:``, ``overall_soundscape:``
  and ``non_diegetic_music:``.

What each board field becomes:

* a cast member with a portrait is a ``<Subject N>`` defined from its
  ``<Picture N>``; the portrait gets no line of its own, which is how the
  format says "identity only, not a frame of the video"
* a shot reference image is a ``<Subject N>`` too (a prop, a location)
* a Start or End frame is a standalone ``<Picture N>`` and makes the task
  ``keyframe completion``
* the speaker's voice clip is ``<Audio 1>``, bound to the speaker's ``(S1)``
* the line itself goes inside ``<d>[English] ...</d>``; whoever never
  speaks gets no speaker ID, which is the trained way to keep them quiet
* "no music" is ``non_diegetic_music: N/A``

The whole prompt describes the finished video. It never gives the model
orders ("do not copy the pose", "dialogue priority: ..."): the guide's own
examples contain none, and such sentences are just more words competing
with the description of the shot.

Which shots use this: Ref2VA with sound, without reference videos. A video
recreation shot keeps the older assembly in ``vpipe_backend`` (its wording
was tuned separately), and so does every other model.
"""

from __future__ import annotations

import os
import re
from typing import Any

from .. import song_sync

FORMATS = ("legacy", "h3-ir")

_format = "h3-ir"

# The four paragraph labels this app's own prompt rewriter used to ask for.
# They are not part of H3's format, so a prompt written that way is turned
# back into plain sentences, in the order the guide's examples describe a
# shot: framing, place, who is there, what happens.
_LABELS = (
    ("camera", re.compile(r"camera(?: direction)?(?: *(?:&|and) *framing)?|framing", re.I)),
    ("setting", re.compile(r"setting|location|environment", re.I)),
    ("look", re.compile(r"clothing(?: */ *appearance)?|appearance|wardrobe", re.I)),
    ("action", re.compile(r"pose(?: */ *action)?|action", re.I)),
)
_LABEL_LINE = re.compile(r"^\s*([A-Za-z][A-Za-z &/]{2,40}?)\s*:\s*(.*)$", re.S)
_TAG = re.compile(r"@([A-Za-z0-9_-]+)")
_SHOT_MARK = re.compile(r"\[Shot (\d+)\]")
_ACCENT_TIME = re.compile(r"\[([0-9]{1,2}):([0-5][0-9])(?:\.([0-9]{1,3}))?\]\s+(.+)")


def set_format(value: Any) -> None:
    """Choose the layout for the whole server (``promptFormat`` in
    server-config.json). Anything unrecognised leaves the default alone."""
    global _format
    if value in FORMATS:
        _format = value


def active_format() -> str:
    env = os.environ.get("SBV_PROMPT_FORMAT", "")
    return env if env in FORMATS else _format


def applies(shot: dict, with_audio: bool, model: str, fmt: str | None = None) -> bool:
    return (
        (fmt or active_format()) == "h3-ir"
        and model == "ref2va"
        and with_audio
        and not shot.get("referenceVideos")
    )


def build(shot: dict, project: dict) -> str:
    """The complete prompt for one Ref2VA shot. ``shot`` is already the
    effective shot (see ``video_recreation.effective_shot``)."""
    from . import vpipe_backend as vb

    bindings = vb._reference_bindings(shot, project, "ref2va")
    token_of: dict[str, str] = {}
    for e in bindings:
        token_of.setdefault(_ref_key(e["ref"]), e["token"])

    def token(ref: Any) -> str:
        return token_of.get(_ref_key(ref), "")

    cast = vb._shot_characters(shot, project)
    start, end = shot.get("startRef"), shot.get("endRef")
    start_token = token(start) if start else ""
    # The End frame has its own entry even when it is the Start frame's picture.
    end_token = next((e["token"] for e in bindings if e["name"].split(" / ")[0] == "End frame"), "") if end else ""
    chained = isinstance(start, dict) and start.get("kind") == "chain"

    # ---- subjects: cast with a portrait, then the shot's own references
    subjects: list[dict] = []
    for ch in cast:
        tok = token(ch.get("image")) if ch.get("image") else ""
        if tok:
            subjects.append(dict(kind="cast", cast=ch, picture=tok,
                                 label=f"<Subject {len(subjects) + 1}>"))
    tags: dict[str, dict] = {}
    for ref in shot.get("referenceImages") or []:
        tok = token(ref)
        if not tok or tok in (start_token, end_token):
            # A reference that is also the Start/End frame is described as
            # that frame; it still answers to its tag below.
            data = ref if isinstance(ref, dict) else {}
            tag = (data.get("tag") or "").strip().lstrip("@")
            if tok and tag:
                tags[tag] = dict(kind="frame", picture=tok, label=tok, words=_words(tag))
            continue
        if any(s["picture"] == tok for s in subjects):
            continue
        data = ref if isinstance(ref, dict) else {}
        tag = (data.get("tag") or "").strip().lstrip("@")
        entry = dict(kind="ref", picture=tok, tag=tag, words=_words(tag),
                     role=_one_line(data.get("role") or ""),
                     label=f"<Subject {len(subjects) + 1}>")
        subjects.append(entry)
        if tag:
            tags[tag] = entry
    subject_of = {id(s["cast"]): s for s in subjects if s["kind"] == "cast"}

    def who(ch: dict | None) -> str:
        if ch is not None and id(ch) in subject_of:
            return subject_of[id(ch)]["label"]
        return ((ch or {}).get("name") or "").strip() or "The visible character"

    # ---- the line, and who says it
    line = _one_line(shot.get("dialogue") or "")
    speaker = vb.speaker_for(shot, project) if line else None
    has_picture = bool(bindings)
    # A sung line performed to the uploaded soundtrack (see song_sync): the
    # song is the clip's audio, so there is no voice to clone and no line
    # for H3 to time by itself.
    sings = bool(line) and has_picture and song_sync.window(shot, project) is not None
    # No line, but the scene still plays to its stretch of the song
    # (``songInstrumental``): the same audio reuse, with nobody singing.
    instrumental = not line and has_picture and song_sync.window(shot, project) is not None
    # ...or it is sung by people outside the cast (``songVocalBy``).
    chorus = song_sync.vocal_by(shot) if instrumental else ""
    clones = (bool(line) and not sings
              and vb._clones_voice(shot, project, "ref2va") and has_picture)
    aloud = bool(line) and (
        vb._clones_voice(shot, project, "ref2va")
        or vb._speaks_line_aloud(shot, project, "ref2va")
    )
    speaker_on_screen = speaker is not None and any(c is speaker for c in cast)

    def swap_tags(text: str) -> str:
        def one(match):
            tag = match.group(1)
            if tag not in tags:
                raise ValueError(f"Unknown or unsupported reference tag @{tag}")
            entry = tags[tag]
            if entry["kind"] == "frame":
                return entry["label"]
            return f"{entry['label']} (the {entry['words']})"
        return _TAG.sub(one, text)

    body = swap_tags(_flow(shot.get("prompt") or ""))
    body = _name_subjects(body, [s for s in subjects if s["kind"] == "cast"],
                          [c for c in cast if id(c) not in subject_of])
    marks = sorted({int(n) for n in _SHOT_MARK.findall(body)}) or [1]
    shots_text = ", ".join(f"[Shot {n}]" for n in marks)
    last_shot = f"[Shot {marks[-1]}]"

    # ---- subject_definitions / retention_analysis
    definitions: list[str] = []
    retention: list[str] = []
    for s in subjects:
        if s["kind"] == "cast":
            ch = s["cast"]
            name = (ch.get("name") or "").strip() or "the character"
            desc = _one_line(ch.get("description") or "")
            if desc.lower().startswith(name.lower() + ":"):
                desc = desc[len(name) + 1:].strip()
            definitions.append(_sentence(
                f"{s['label']} is {name}, the character shown in {s['picture']}"
                + (f": {desc}" if desc else "")
            ))
            retention.append(
                f"{s['label']} (appears in {shots_text}): fully_preserved - the identity, "
                f"face, hair and build of {s['label']} are retained. Clothing is retained "
                f"unless the description of the shot gives different clothing."
            )
        elif s["tag"]:
            definitions.append(_sentence(
                f"{s['label']} is the {s['words']} shown in {s['picture']}"
                + (f", the reference for {s['role']}" if s["role"] else "")
            ))
            retention.append(
                f"{s['label']} (appears in {shots_text}): fully_preserved - the shape, "
                f"materials, colours and details of the {s['words']} are retained."
            )
        else:
            definitions.append(_sentence(
                f"{s['label']} is the setting shown in {s['picture']}"
                + (f", the reference for {s['role']}" if s["role"]
                   else ", with its location, layout, lighting and surface details")
            ))
            retention.append(
                f"{s['label']} (appears in {shots_text}): fully_preserved - the location, "
                f"layout, lighting and surface details are retained."
            )
    if start_token:
        definitions.append(
            f"{start_token} is the first frame of [Shot 1]"
            + (", the final frame of the preceding shot." if chained else ".")
        )
        retention.append(
            f"{start_token} ([Shot 1] first frame): fully_preserved - [Shot 1] opens on the "
            f"composition, subject positions, setting and lighting of {start_token}."
        )
    if end_token and end_token != start_token:
        definitions.append(f"{end_token} is the last frame of {last_shot}.")
        retention.append(
            f"{end_token} ({last_shot} last frame): fully_preserved - {last_shot} ends on the "
            f"composition, subject positions, setting and lighting of {end_token}."
        )
    if sings:
        definitions.append(
            f"<Audio 1> is the song that plays through the whole video; its lead vocal "
            f"is sung by {who(speaker)} (S1)."
        )
        retention.append(
            "<Audio 1>: fully_copy - <Audio 1> is reused 1:1 as the target video's "
            "complete final audio track."
        )
    elif chorus:
        definitions.append(
            f"<Audio 1> is the song that plays through the whole video; the vocal in this part "
            f"of it is sung by {chorus} (S1)."
        )
        retention.append(
            "<Audio 1>: fully_copy - <Audio 1> is reused 1:1 as the target video's "
            "complete final audio track."
        )
    elif instrumental:
        definitions.append(
            "<Audio 1> is the song that plays through the whole video; this part of it is "
            "instrumental music with no vocal."
        )
        retention.append(
            "<Audio 1>: fully_copy - <Audio 1> is reused 1:1 as the target video's "
            "complete final audio track."
        )
    if clones:
        definitions.append(
            f"<Audio 1> is the voice-timbre reference for {who(speaker)} (S1)."
        )
        retention.append(
            f"<Audio 1>: reference - only the voice timbre of <Audio 1> is followed for the "
            f"line spoken by {who(speaker)}, without copying the original signal, its words "
            f"or its delivery."
        )

    # ---- detailed_description
    opening = []
    style = _one_line(project.get("renderStyle") or "")
    if style:
        opening.append(_sentence(f"The target video is rendered in this style: {style}"))
    scene = swap_tags(_one_line(project.get("sceneDescription") or ""))
    if scene:
        opening.append(_sentence(scene))

    lead = []
    if start_token:
        lead.append(
            f"The shot begins from {start_token}"
            + (", continuing directly from the end of the preceding shot." if chained else ".")
        )
    for ch in cast:
        if id(ch) in subject_of:
            continue
        described = _describe_unpictured(ch)
        if described:
            lead.append(described)

    tail = []
    if end_token and end_token != start_token:
        tail.append(f"The shot ends on {end_token}.")
    if chorus:
        tail.extend(_chorus_speech(shot, project, cast, who, chorus))
    else:
        tail.extend(_speech(shot, project, cast, speaker, who, line, clones, aloud,
                            speaker_on_screen, chained, sings, instrumental))

    accents = shot.get("soundNote") or ""
    if not (sings or instrumental):
        accents, timed_accents = _sound_accents(accents, int(shot.get("frames") or 0))
        tail.extend(timed_accents)

    if _SHOT_MARK.search(body):
        # The prompt already lays out its own shots: keep them, one per line.
        body = re.sub(r"\s*(\[Shot \d+\])", r"\n\1", body).strip()
        first, _, rest = body.partition("\n")
        first = first if first.startswith("[Shot") else f"[Shot 1] {first}"
        mark, _, first_text = first.partition("] ")
        shot_lines = "\n".join(filter(None, [
            " ".join(filter(None, [mark + "]", *lead, first_text])), rest,
        ]))
        shot_lines = " ".join(filter(None, [shot_lines, *tail]))
    else:
        shot_lines = " ".join(filter(None, ["[Shot 1]", *lead, body, *tail]))

    soundscape = " ".join(_sentence(p) for p in (
        _one_line(project.get("soundscape") or "") if project.get("soundscapeInShots", True) else "",
        _one_line(accents),
    ) if p) or "Natural ambience of the place and the physical sounds of the actions shown."
    music = ("N/A" if vb.no_music_in_shots(project)
             else "Only the music the soundscape above describes, if any.")
    if sings or instrumental:
        # The reused song is the whole track: nothing is composed around it.
        soundscape = "The complete audio track is <Audio 1>, copied unchanged."
        music = "N/A"

    if not (definitions or retention):
        # Nothing is referenced: this is the base guide's text-only layout,
        # where the style opens [Shot 1] instead of standing before it.
        text = shot_lines
        if opening:
            text = text.replace("[Shot 1]", "[Shot 1] " + " ".join(opening), 1)
        return "\n\n".join([
            f"integrated_multimodal_description: {text}",
            f"overall_soundscape: {soundscape}",
            f"non_diegetic_music: {music}",
        ])

    tasks = []
    if start_token or end_token:
        tasks.append("keyframe completion")
    if subjects:
        tasks.append("reference generation")
    if clones:
        tasks.append("audio reference")
    if sings or instrumental:
        tasks.append("audio reuse")
    summary = _summary(shot, cast, who, subjects, marks, start_token, end_token,
                       chained, clones, speaker, line, aloud, sings, instrumental, chorus)

    return "\n\n".join([
        "subject_definitions:\n" + "\n".join(definitions),
        f"summary:\n[{' + '.join(tasks)}] {summary}",
        "retention_analysis:\n" + "\n".join(retention),
        "detailed_description:\n" + "\n".join(filter(None, [" ".join(opening), shot_lines])),
        f"overall_soundscape:\n{soundscape}",
        f"non_diegetic_music:\n{music}",
    ])


def _summary(shot, cast, who, subjects, marks, start_token, end_token, chained,
             clones, speaker, line, aloud, sings=False, instrumental=False, chorus="") -> str:
    from ..length_estimate import FPS

    seconds = int(shot.get("frames") or 0) / FPS
    length = f" lasting about {seconds:.0f} seconds" if seconds else ""
    shape = ("a single continuous shot" if len(marks) == 1
             else f"a sequence of {len(marks)} shots")
    people = _join([who(c) for c in cast])
    parts = [f"The target video is {shape}{length}" + (f", with {people}." if people else ".")]
    props = _join([f"{s['label']} (the {s['words']})" for s in subjects
                   if s["kind"] == "ref" and s["tag"]])
    places = _join([s["label"] for s in subjects if s["kind"] == "ref" and not s["tag"]])
    if props:
        parts.append(f"It features {props}.")
    if places:
        parts.append(f"It takes place in {places}.")
    if start_token:
        parts.append(
            f"It begins from {start_token}"
            + (", the final frame of the preceding shot, and continues from it." if chained else ".")
        )
    if end_token and end_token != start_token:
        parts.append(f"It ends on {end_token}.")
    if sings:
        parts.append(f"{who(speaker)} sings along with the song in <Audio 1>.")
    elif line and aloud:
        parts.append(
            f"{who(speaker)} speaks one line"
            + (", with <Audio 1> as the voice-timbre reference." if clones else ".")
        )
    elif chorus:
        names = [who(c) for c in cast]
        parts.append(f"{chorus[0].upper() + chorus[1:]} sing along with the song in <Audio 1>"
                     + (f"; {_join(names)} {'do' if len(names) > 1 else 'does'} not sing." if names else "."))
    elif instrumental:
        parts.append("The music in <Audio 1> plays; nobody sings or speaks.")
    elif not line:
        parts.append("Nobody speaks.")
    return " ".join(parts)


def _chorus_speech(shot, project, cast, who, chorus) -> list[str]:
    """A stretch of the song sung by people outside the cast
    (``songVocalBy``): they sing it in time, the cast keep lips closed."""
    language = _one_line(shot.get("dialogueLanguage") or project.get("dialogueLanguage") or "") or "English"
    words = _one_line(shot.get("songVocalWords") or "")
    who_sings = chorus[0].upper() + chorus[1:]
    out = [f"{who_sings} (S1) sing the vocal of <Audio 1> together throughout, their mouths and jaws "
           f"visibly moving and forming every word exactly in time with the song"
           + (f": <d>[{language}] {words}</d>" if words else ".")]
    names = [who(c) for c in cast]
    if names:
        many = len(names) > 1
        out.append(f"{_join(names)} never sing{'' if many else 's'} or speak{'' if many else 's'}: "
                   f"lips closed throughout while {chorus} sing.")
    return out


def _speech(shot, project, cast, speaker, who, line, clones, aloud,
            speaker_on_screen, chained, sings=False, instrumental=False) -> list[str]:
    """The sentences about speaking, in the guide's form: the speaker and
    how they sound outside ``<d>``, only the words inside it."""
    from ..length_estimate import FPS, dialogue_seconds

    names = [who(c) for c in cast]
    if not line and instrumental and names:
        many = len(names) > 1
        return [f"<Audio 1> is instrumental music with no vocal. Nobody sings or speaks in this shot: "
                f"{_join(names)} keep{'' if many else 's'} lips closed throughout and never "
                f"mouth{'' if many else 's'} along to the music, moving only to its rhythm."]
    if not line:
        if not names:
            return ["Nobody speaks in this shot."]
        return [f"Nobody speaks in this shot: {_join(names)} "
                f"keep{'s' if len(names) == 1 else ''} lips closed throughout."]

    talker = who(speaker)
    if sings:
        # The song sets the timing, so no automatic lead-in or "then closes
        # their lips": the line is simply the words of the vocal being sung.
        language = _one_line(shot.get("dialogueLanguage") or project.get("dialogueLanguage") or "") or "English"
        # A scene that opens before its vocal comes in (the lights go down,
        # then the last line) says when with ``dialogueAt``; "throughout"
        # would otherwise have the singer mouthing through the opening.
        late = _line_start(shot, int(shot.get("frames") or 0) / FPS)
        if late:
            out = [f"During the first {late:g} seconds of the video the song in <Audio 1> has no lead vocal: "
                   f"{talker} keeps lips closed and does not sing.",
                   f"From about 00:{late:06.3f} to the end, {talker} (S1) sings the lead vocal of <Audio 1>, lips "
                   f"and jaw forming every word exactly in time with the song: <d>[{language}] {line}</d>"]
        else:
            out = [f"{talker} (S1) sings the lead vocal of <Audio 1> throughout, lips and jaw "
                   f"forming every word exactly in time with the song: <d>[{language}] {line}</d>"]
        silent = [who(c) for c in cast if c is not speaker]
        if silent:
            out.append(f"{_join(silent)} never sing{'s' if len(silent) == 1 else ''} or "
                       f"speak{'s' if len(silent) == 1 else ''}, lips closed throughout.")
        return out
    if not aloud:
        # The line is recorded separately and laid over the clip afterwards.
        return [f"{talker} silently mouths the words \"{line}\" with natural jaw and lip "
                "movement. No voice is heard: the audio has ambience and sound effects only."]

    out = []
    if chained:
        # A shot that continues from one which ended mid-conversation
        # otherwise opens with a burst of leftover talk.
        out.append("Nobody is speaking as the shot opens.")
    voice = _one_line((speaker or {}).get("voiceDescription") or "").rstrip(".")
    style = _one_line(shot.get("dialogueStyle") or "").rstrip(".")
    if clones:
        out.append(f"{talker} (S1) speaks with the voice timbre referenced from <Audio 1>.")
    if voice:
        out.append(f"The voice of {talker} (S1): {voice}.")
    if style:
        out.append(f"How {talker} (S1) delivers the line: {style}.")
    language = _one_line(shot.get("dialogueLanguage") or project.get("dialogueLanguage") or "") or "English"
    verb = "says" if speaker_on_screen or not cast else "says in an off-screen voiceover"
    clip = int(shot.get("frames") or 0) / FPS
    spoken, _ = dialogue_seconds(shot, None)
    # Left to itself H3 starts talking on the first frame, and the first
    # word is lost at the cut ("Come on" arrived as "...on!"). The guide
    # times an event with "At MM:SS.mmm"; give the line a short lead-in
    # whenever the clip has room for one.
    spare = clip - spoken if clip and spoken else 0.0
    lead_in = min(1.5, max(0.5, spare / 3)) if spare >= 1.0 else 0.0
    # A line that belongs late in the shot (an arrest after a long action)
    # carries its own start time in ``dialogueAt``; the automatic lead-in
    # would otherwise start it during the action that comes first.
    late = _line_start(shot, clip)
    if late:
        lead_in = late
        out.append(f"Nobody speaks during the first {late:g} seconds of the video.")
    when = f"At about 00:{lead_in:06.3f}, " if lead_in else ""
    out.append(f"{when}{talker} (S1) {verb}: <d>[{language}] {line}</d>")
    silent = [who(c) for c in cast if c is not speaker]
    if not speaker_on_screen and cast:
        out.append(f"{_join(silent)} keep{'s' if len(silent) == 1 else ''} lips completely closed.")
    else:
        out.append(f"{talker} then closes their lips and says nothing more.")
        if silent:
            out.append(f"{_join(silent)} never speak{'s' if len(silent) == 1 else ''}, "
                       "lips closed throughout.")
    if clip and spoken and clip - spoken > 1.5:
        out.append(f"The line takes about {spoken:.0f} seconds of the {clip:.0f}-second "
                   "video; the rest of it has no speech.")
    return out


def _line_start(shot: dict, clip: float) -> float:
    """The shot's own start time for its line (``dialogueAt``, seconds), or
    0 when it has none or the time does not fall inside the clip."""
    from ..length_estimate import dialogue_start
    at = dialogue_start(shot)
    return at if clip and 0 < at < clip else 0.0


def _sound_accents(text: str, frames: int) -> tuple[str, list[str]]:
    """Separate ongoing ambience from events timed from the first render frame."""
    from ..length_estimate import FPS

    untimed = []
    events = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        match = _ACCENT_TIME.fullmatch(line)
        if not match:
            untimed.append(line)
            continue
        minutes, seconds, fraction, description = match.groups()
        millis = (int(minutes) * 60 + int(seconds)) * 1000 + int((fraction or "").ljust(3, "0"))
        if frames and millis * FPS < frames * 1000:
            events.append((millis, _sentence(_one_line(description))))
        else:
            untimed.append(description)
    events.sort(key=lambda event: event[0])
    return " ".join(untimed), [
        f"At about {at // 60_000:02d}:{at % 60_000 // 1000:02d}.{at % 1000:03d}, {description}"
        for at, description in events
    ]


def _describe_unpictured(ch: dict) -> str:
    """A cast member with no portrait is described in words where they
    appear, since a ``<Subject N>`` has to come from a reference."""
    name = (ch.get("name") or "").strip()
    desc = _one_line(ch.get("description") or "")
    if not desc:
        return ""
    if name and desc.lower().startswith(name.lower() + ":"):
        return _sentence(desc)
    if not name or desc.lower().startswith(name.lower()):
        return _sentence(desc)
    if re.match(r"(?:an?|the)\s", desc, re.I):
        return _sentence(f"{name} is {desc[0].lower()}{desc[1:]}")
    if re.match(r"[A-Z][\w'’-]+(?: [A-Z][\w'’-]+)*,", desc):
        return _sentence(f"{name} is {desc}")
    return _sentence(f"{name}: {desc}")


def _name_subjects(text: str, cast_subjects: list[dict], others: list[dict]) -> str:
    """Refer to a pictured cast member by its ``<Subject N>`` label wherever
    the shot prompt uses their name, as the guide's examples do.

    ``others`` are the shot's cast with no portrait. Their names are left as
    written, and matched first, so "Spectral Elias" is not read as "Elias".

    When two cast members in the shot share a name that way, the bare name is
    ambiguous: "sleeping Elias" may well mean the spectral one. Rewriting
    every "Elias" to the portrait's label then pins the wrong person's look
    on him (the apparition came back solid). So that name is tied to its
    label once, where it first appears, and otherwise left as written.
    """
    names: dict[str, str] = {}
    for ch in others:
        name = (ch.get("name") or "").strip()
        if name:
            names[name] = ""
    for s in cast_subjects:
        name = (s["cast"].get("name") or "").strip()
        if not name:
            continue
        names[name] = s["label"]
        # "Elias Vance, a man in his forties ..." also answers to the full name.
        desc = _one_line(s["cast"].get("description") or "")
        full = re.match(r"([A-Z][\w'’-]+(?: [A-Z][\w'’-]+){1,3}),", desc)
        if full and name.split()[0] in full.group(1).split():
            names.setdefault(full.group(1), s["label"])
    if not any(names.values()):
        return text
    ordered = sorted(names, key=len, reverse=True)
    lookup = {n.lower(): names[n] for n in ordered}
    shared = {n.lower() for n in names for other in names
              if other != n and names[other] != names[n] and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", other, re.I)}
    tied: set[str] = set()
    pattern = re.compile(
        r"(?<![\w<@-])(?:" + "|".join(re.escape(n) for n in ordered) + r")(?![\w>-])", re.I)

    def one(match):
        found = match.group(0)
        label = lookup.get(found.lower(), "")
        # A one-word name has to be capitalised as the cast list has it, so
        # an ordinary word ("will", "hope") is never taken for a person.
        if " " not in found and found not in names:
            return found
        if label and found.lower() in shared:
            if found.lower() in tied:
                return found
            tied.add(found.lower())
            return f"{found} ({label})"
        return label or found
    return pattern.sub(one, text)


def _flow(prompt: str) -> str:
    """One paragraph of plain sentences from a shot prompt, with this app's
    old paragraph labels removed and their paragraphs put in shot order."""
    paragraphs = [p for p in re.split(r"\n\s*\n|\n(?=\s*[A-Za-z][A-Za-z &/]{2,40}?\s*:)", prompt) if p.strip()]
    order = {key: i for i, (key, _) in enumerate(_LABELS)}
    labelled: list[tuple[int, int, str]] = []
    found = False
    for index, para in enumerate(paragraphs):
        text, rank = _one_line(para), None
        match = _LABEL_LINE.match(para)
        if match:
            for key, pattern in _LABELS:
                if pattern.fullmatch(match.group(1).strip()):
                    text, rank, found = _one_line(match.group(2)), order[key], True
                    break
        labelled.append((rank if rank is not None else -1, index, text))
    if found:
        # Unlabelled paragraphs stay where they were, relative to each other,
        # ahead of the labelled ones they were written above.
        labelled.sort(key=lambda item: (item[0], item[1]))
    return " ".join(_sentence(text) for _, _, text in labelled if text)


def _ref_key(ref: Any) -> str:
    data = ref if isinstance(ref, dict) else {"path": ref}
    return (data.get("path") or data.get("resolved")
            or ("chain:" + data.get("from", "") if data.get("kind") == "chain" else "")) or ""


def _words(tag: str) -> str:
    return re.sub(r"[-_]+", " ", tag).strip()


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def _join(items: list[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _sentence(text: str) -> str:
    text = text.strip()
    if not text or text[-1] in ".!?":
        return text
    if len(text) >= 2 and text[-1] in "\"”'" and text[-2] in ".!?":
        return text
    return text.rstrip(";:,") + "."
