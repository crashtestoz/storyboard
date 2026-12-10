# Storyboard: scene continuity, character references, and cloned voice

Update, 18 November 2026: a Ref2VA shot's prompt is now written in the
layout H3 was trained on (see "The prompt H3 receives" in REFERENCE.md). A
Start frame, chained or chosen, is declared there as the clip's first frame
(`[keyframe completion]`). In an A/B on Echos in Time shot 21 the clip then
opened on the frame it chained from, where the earlier wording did not; in
shot 10, whose prompt asks for a different camera angle than the frame it
chains from, it did not. So chain a shot that continues the same framing,
and leave a change of angle unchained. Where the text below says a Start
frame is "soft" or "never pinned", read it with that in mind.

Status: as of 21 September 2026, every video shot renders through Ref2VA
automatically — FL2VA (a separate model checkpoint that only accepts a hard
first/last-frame anchor, with no reference-list or audio-cloning mechanism at
all) is no longer auto-selected and is left dormant. Start/End frame images
— manually chosen or chained from the previous shot's last rendered frame —
are always sent to Ref2VA as ordered, soft references, never a hard-pinned
keyframe. The two previously-separate chaining controls ("Chain start frame
from shot N" and "Continue from shot N using Ref2VA references") are merged
into one: chaining is just a Start frame sourced from the previous shot.
`continuityRef`, the field the second control used to write, is retired; old
boards are migrated to the merged shape automatically on load
(`Store.migrate()`).

**Read this before relying on it for a real batch:** the combination this
makes the *default* case for any shot with a Start frame — Start/End frame
references + cast identity portraits + native voice cloning, all in one
Ref2VA render — was, before this change, reachable only by deliberately
opting into continuity references, and was flagged in this doc's own
"Beyond the first milestone" section (below) as **not yet quality-validated**.
It is now the common case, not a rare one. Do a visual/audio trial on a real
shot before trusting an unattended overnight batch. Separately, Ref2VA
measures roughly **1.3x slower** than FL2VA for the same geometry with no
extra references attached (see `_estimate_seconds` in
`vpipe_backend.py`) — every video shot now pays that cost, including ones
that previously rendered on FL2VA with nothing extra attached.

Native H3 dialogue no longer requires an assigned character or a voice clip
to proceed: with dialogue text present and no clone available, H3 is still
asked to speak the line aloud, in a voice it judges fits the character and
scene, instead of hard-blocking the shot or staying silent for a separate
dub.

## Using the implementation

1. Restart Storyboard and refresh the browser after any running render stops.
2. Set a **Start frame** on a shot (upload a still), or enable **Chain start
   frame from shot N's last rendered frame** to continue from the previous
   shot instead. Either way it is sent to Ref2VA as an ordered reference —
   there is no separate "hard anchor" mode to choose between any more.
3. Use **H3 native speech** to have H3 speak the dialogue itself — cloning
   the assigned character's voice clip when one is attached, or choosing its
   own voice when one isn't — or keep **Dialogue-window recording** for a
   separately prepared, cloned take.
4. **Prepare all dialogue** generates only missing/stale recordings and reuses
   current takes. Render batches perform the same server-side preparation before
   generating video. Native speech is generated during the video render.
5. Review adjacent scene endings/openings in the scene editor. Set start/end
   trims there, along with each scene's fade in, fade out and crossfade from
   the previous scene. Set an optional looping background audio file in
   Settings → Soundtrack.
6. Render all, or re-assemble existing clips when only cut settings changed.

Selected-scene renders automatically include missing or stale prerequisites,
with the reason shown in the queue. Sources must be earlier scenes: missing,
forward, and cyclic links are rejected before rendering. A failed source blocks
its dependents. A continuity frame's content hash detects changes even when the
filename stays the same.

**Audio correction:** replacing the generated soundtrack now preserves the full
video duration, padding a short recording with silence. Previously a short dub
could remove the ending used by the next scene's chain. Longer speech still
requires a longer scene or shorter line; dubbing reports truncation.

Trimming affects assembly only; chaining uses the original final rendered frame.
Review that relationship when trimming an ending. A crossfade blends picture and
sound over the start of the scene it is set on, while the scene before runs on
underneath (the end trimmed off it, then its last frame held), so it never
changes the cut's length or where a scene falls in a song. Neither reference
guidance nor crossfading ensures exact motion continuity.

Implementation lives in `storyboard/server/{orchestrator,store,speech,assemble}.py`,
`storyboard/server/backends/vpipe_backend.py`, and `storyboard/js/app.js`.
Regression coverage includes `storyboard/tests/continuity.py` and the existing
scene-layer, render-all, speech, persistence, and reference-control suites.
No existing project settings were changed and no new model render was started as
part of implementation.

## Goal

Render a sequence in which each scene continues naturally from the previous
scene, preserves the original character's appearance, and uses the same cloned
voice. A whole-board render should handle dependencies and audio preparation
without requiring Generate to be clicked separately on every scene.

The recommended first implementation is **Ref2VA continuity references**:
automatically pass the previous scene's final frame alongside the original
character portrait and, for native speech, the speaker's voice reference.
This guides continuity; it does not fix the opening frame or guarantee seamless
motion across the cut.

## What works today

The current implementation is in `storyboard/`:

| Configuration | Actual behavior |
| --- | --- |
| No Start/End frame | Uses Ref2VA with scene references and cast portraits. Project style references are a library — one is only sent if it's also added as one of the shot's own scene references. |
| Start/End frame, including a chain | Stays on Ref2VA. The supplied frame (manual or chained from the previous shot) is sent as an ordered reference alongside cast portraits and voice references — not a hard anchor. |
| Native speech, cast speaker has a voice clip | Sends the speaking character's voice reference and asks H3 to clone it into the generated dialogue. |
| Native speech, no assigned character or no voice clip | Still asks H3 to speak the line aloud, in a voice it judges fits the character and scene, with no reference clip to clone from. |
| Dialogue-window recording | Uses a separately prepared dialogue take, applied after the video render. |
| Replace clip audio with the dub | Replaces the generated soundtrack with the existing recording, including removing generated ambience and effects. It does not generate a recording. |
| Render all | Renders stale scenes and dependent frame chains, then assembles the clips. It prepares missing/stale recorded dialogue before video generation. |

Existing recordings can be reused after a render. The post-render relay checks
whether the spoken text and direction still match. Native speech bypasses that
relay so an older recording does not replace the newly generated speech.

### Example camera-test board observed on 16 September 2026

A ten-scene camera-motion test board had:

- The same character portrait and reference voice attached to the cast.
- No Start/End frame chains on any of its ten scenes.
- Scene 1 using native speech.
- Scenes 2–10 using recordings, with existing dialogue WAV files and matching
  spoken text.
- Replace mode enabled on all scenes, although native speech bypasses dubbing.

This is a snapshot, not a permanent statement about the project's settings.
Its camera-test prompts also specify different opening compositions. A
continuous version needs those instructions revised so a new scene does not
demand a framing reset that conflicts with the preceding scene's ending.

## Why the model documentation and UI seem inconsistent

MiniMax documents two distinct base variants: FL2VA accepts first/last-frame
images; Ref2VA accepts multimodal references, including images and audio.
Ref2VA supports up to nine images, three audio clips, and twelve total reference
files, with additional duration limits. These capabilities do not mean that
Storyboard currently exposes every combination or that a reference image is a
fixed first-frame constraint. See the
[official model specifications](https://huggingface.co/MiniMaxAI/MiniMax-H3#model-variants-and-input-specifications).

The full H3 system also includes hosted context processing that is not part of
the open-source release. Local results therefore depend on how the application
constructs the reference set and prompt. See
[H3-Context-IR](https://huggingface.co/MiniMaxAI/MiniMax-H3#h3-context-ir).

## 1. Separate continuity guidance from frame anchors — superseded

**Status: implemented, then simplified.** This section originally proposed a
separate `continuityRef` field, kept mutually exclusive with `startRef`/
`endRef`, so a shot could either hard-anchor to a frame (FL2VA) or softly
reference the previous scene (Ref2VA) but not both. Once every shot routes
through Ref2VA (see the status note at the top of this doc), that distinction
no longer exists — a Start frame, manual or chained, is always the same kind
of soft reference. `continuityRef` has been folded into `startRef`; see the
migration in `Store.migrate()` (`server/store.py`), which upgrades an old
board's `continuityRef` into the equivalent chain-sourced `startRef` on load.
The design record below is kept for history, not as current guidance.

Original proposal, for reference:

| Choice | Backend | Meaning |
| --- | --- | --- |
| Independent scene | Ref2VA | Use original cast/style/scene references. |
| Continue using previous scene as reference | Ref2VA | Add the previous final frame as composition and continuity guidance while retaining original references. |
| Anchor opening to previous final frame | FL2VA | Use the existing Start-frame chain behavior; use recorded dialogue for a cloned voice. |

```json
{
  "continuityRef": {
    "kind": "chain",
    "from": "previous-shot-id",
    "mode": "reference"
  }
}
```

## 2. Build one consistent Ref2VA reference manifest

Extend `_reference_bindings` and `_ref2va_references` in
`storyboard/server/backends/vpipe_backend.py` to include the continuity frame.
Use the same manifest for encoder inputs, numbered prompt references, and the
Prompt tab so labels cannot drift from actual input order.

Keep these roles explicit in the prompt:

- Previous final frame: opening composition, character position, environment,
  lighting, and direction of travel.
- Original character portrait: character identity and persistent appearance.
- Environment/style references: the intended setting and visual treatment.
- Speaker voice reference: voice identity when native speech is selected.

Retain the original portrait on every scene to help limit accumulated identity
drift. Validate the complete reference set against the limits; never silently
drop a portrait or continuity reference to make room. Deduplicate identical
files without losing their roles.

Do not promise exact matching from a prompt such as “continue from Picture 1.”
The model's response must be evaluated with actual generated clips.

## 3. Extend dependency handling and stale detection

Reference continuity needs the same dependency guarantees as frame chaining:

- Resolve the newest valid final frame, excluding stale frames from older takes.
- Render source scenes before dependents; reject cycles and missing sources.
- Block dependent scenes if the source fails or is interrupted.
- Save final frames even in draft mode when downstream scenes need them.
- Mark downstream scenes stale when a source is rerendered.
- Fingerprint the continuity mode, source take identity, and reference content.
  A stable filename alone cannot detect a changed image at that path.
- For a selected-scene render, report missing/stale prerequisites before
  starting and provide an explicit way to include them.

Relevant integration points:

- `storyboard/server/orchestrator.py`: `_pending`, `_resolve_chain`, `_run_one`
  (the `nativeDialogueSpoken` payload flag, read here, gates whether a
  leftover TTS take gets muxed onto a clip that already speaks its line —
  see the "second voice" note in `_run_one`).
- `storyboard/server/store.py`: reference identities, render fingerprints
  (`render_fingerprint`'s `layeringVersion`/`ref2vaProfile`), persisted
  defaults, chain previews, and the `continuityRef` → `startRef` migration
  in `migrate()`.
- `storyboard/server/backends/vpipe_backend.py`: `_effective_video_model`
  (always Ref2VA for H3 now), `_has_downstream_chain`, `_reference_bindings`,
  `_ref2va_references`, `_speaks_line_aloud` (native dialogue with no voice
  to clone), and `_resolved_prompt`.
- `storyboard/js/app.js`: `effectiveShotModel`, `dialogueReadiness` (its
  `blocking` field distinguishes a real blocker from an informational note),
  the merged Start-frame/chain control, and dependency preview.

## 4. Make voice handling consistent and automatic

Choose one dialogue approach across the sequence unless a deliberate exception
is needed:

**Native Ref2VA speech:** supply the same speaker voice reference in every
scene for a consistent cloned voice; a scene with no character assigned, or a
character with no voice clip, still speaks the line — just in a voice H3
chooses itself rather than a clone, which will not stay consistent across
scenes without a reference. H3 generates picture and speech together. This is
the first option to test for integrated speaking performance, but exact
wording, timing, and voice consistency still need review. Do not apply a
separate dub afterward.

**Cloned recordings:** reuse approved takes, and add a batch action to generate
missing or stale dialogue before rendering. The batch should fingerprint text,
direction, speaker, voice reference, engine, and relevant engine settings;
surface speech failures before expensive video generation; and let users
preview the results. Avoid regenerating an approved current take unnecessarily.

A recorded dub is applied after video generation. It does not currently drive
exact lip timing. Accurate synchronization would need a separately validated
audio-driven or lip-sync stage. Sending audio as a voice reference is not proof
that H3 will reproduce a prerecorded performance exactly.

Make Replace/Mix controls applicable only to recordings. Explain in the UI
that Replace removes generated ambience too. Apply audio-mode-only changes by
remuxing existing media where possible rather than rerendering video.

## 5. Finish continuity at assembly time

Matching a final frame to an opening frame does not preserve camera velocity,
gesture timing, or sound across the boundary. The current assembly joins clips
directly. A later assembly improvement should provide:

- Boundary previews showing the end and beginning of adjacent scenes.
- Optional trimming and short transitions, selected after reviewing the cut.
- A continuous ambience/music track independent of per-scene dialogue.
- Audio fades and level matching to reduce audible joins.

Crossfades can hide some cuts but may create ghosting; they are not a substitute
for coherent camera and action direction. Native generated dialogue and
ambience may share one track, so mixing a continuous bed needs listening checks.

## Delivery and validation

1. Implement reference continuity, reference-role prompts, dependency handling,
   fingerprints, and clear model/source feedback.
2. Add batch preparation of missing/stale cloned recordings and reliable reuse
   of approved takes.
3. Add boundary review and assembly audio/transition controls.
4. Investigate previous-video reference conditioning only after the image-based
   path is evaluated. Official Ref2VA video support does not establish that the
   local VPIPE adapter already supports it correctly.

Start with a separate three-scene copy of that test board, leaving the active
render untouched. Compare independent Ref2VA, Ref2VA reference continuity, and
FL2VA frame chaining with cloned recordings. Keep duration, resolution, and
shared scene direction comparable; test native speech and recorded speech as
separate runs. Check identity drift, opening composition, camera motion at cuts,
voice similarity, wording, lip timing, and audio discontinuities.

Automated checks should cover reference numbering and limits, retained cast
portraits, correct model selection, cycle/failure handling, downstream stale
propagation, changed source content at the same filename, current audio reuse,
and prevention of double dialogue. Extend the existing tests in
`storyboard/tests/scene_layers.py` and `storyboard/tests/render_all.py`.

The first milestone is complete when one batch automatically passes each
finished scene's final frame into the next Ref2VA request while retaining the
character portrait and selected voice path, with visible and accurate status.
Whether the resulting joins are smooth enough is a separate visual/audio
acceptance check, not something a successful pipeline run can guarantee.

## Beyond the first milestone

Exact opening-frame constraints plus separate identity references plus native
voice conditioning in one generation are not implemented by the current
Storyboard paths. Achieving that combination requires a backend/model workflow
that demonstrably supports all three together. Treat hybrid checkpoints or
mixed conditioning as a separate experiment, with compatibility and quality
validation before exposing them as a supported mode.
