# Storyboard prompt-to-video review · MiniMax H3 via h3.c

## Implementation status

The changes below are available in Storyboard. **Settings → Video → Render drafts** exposes optional half-size Turbo previews. Text-only h3.c drafts use the smaller stock canvas. **Use native H3 frames for continuity** is an opt-in shot setting under Start & end references. Dialogue and soundtrack timing now follow generated and kept frames respectively. See the [user guide](USER-GUIDE.md) for controls and compatibility.

## Original review

**Start with draft speed.** The biggest opportunity for the saved projects is a smaller preview that still uses Turbo and keeps the soundtrack. Of 201 saved H3 job files, 191 included references. The text-only draft issue is confirmed but affects a smaller group.

For quality, test native frame conditioning where a cut must look continuous. I would give timing normalization lower priority after checking the eight local boards. All 201 stored shot lengths already follow H3’s frame rule. The timing issue below matters when a nonstandard duration reaches the backend.

## 1. Reduce the cost of checking motion and timing

With the local four-step Turbo checkpoint enabled, I prepared the same 107-frame text-only shot twice. Draft and Final both requested **1344×768, 20 steps, 50 layers, reuse 1** from the stock checkpoint. Final also exported frames. Draft saved that export but kept the expensive generation settings.

[Shared preparation](../server/backends/vpipe_backend.py#L605) keeps full resolution whenever Turbo is installed and Storyboard reports Ref2VA. [The wrapper](../server/backends/h3c_backend.py#L253) only selects Turbo later, when the job actually contains references. With none, [h3.c](../../h3.c/h3.c#L866) runs FL2VA. Storyboard still records the job as Ref2VA.

**Change** — Decide Turbo eligibility from the resolved inputs before choosing dimensions. Apply the existing 384-pixel draft cap when no references survive. Keep full-size four-step drafts for eligible references and record the actual transformer in timing history.

### Give reference-heavy projects a faster preview

For a music video, the first question is often whether the singer comes in on the right beat or the camera reaches the intended position. Full-size Turbo already cuts denoising to four steps, but still processes every pixel of every frame. [Sketch mode](../server/backends/vpipe_backend.py#L559) drops audio and stretches a short motion sample, so it cannot answer either question reliably.

Add a **Half-size Turbo** choice to Draft. Keep the same references, audio segment, prompt, seed, frame count and four-step checkpoint. Change only the canvas. Keep full-size Turbo available for judging faces and small props.

| Example at 107 frames | Canvas | Steps | Intended use |
|---|---|---|---|
| Current Turbo with references | 1344 × 768 | 4 | Inspect facial expressions and framing |
| Proposed half-size Turbo with references | 672 × 384 | 4 | Check movement, cuts and vocal entrances |
| Corrected text-only draft | 384 × 224 | 20 | Check the action before adding references |
| Stock final in this example | 1344 × 768 | 20 | Judge finished detail and motion |

Half-size Turbo processes 75% fewer output pixels. Encoding references and loading weights still take time, so measure the complete job. Smaller renders can change composition even at the same seed. With the wrapper’s default reference sizing, a portrait can lose detail too. Avoid using this preview to approve likeness or precise lip shapes.

### Implementation and acceptance test

Resolve the inputs once in the backend, then use the same decision for checkpoint, dimensions, command line and estimated time. Update [the UI’s Turbo check](../js/app.js#L8490), which currently assumes installation makes every ordinary H3 draft eligible. Keep the shot’s step count on the stock video path even though the geometry helper also returns a step cap for stills.

Benchmark a portrait with dialogue, a moving wide shot and a singer with a song reference. Compare full and half-size Turbo using identical inputs and time from submission to playable MP4. Record whether the same action, camera direction and vocal entrance survive. If a preview changes the decision about a take, keep full size for that kind of shot.

**Text-only regression test** — Compare elapsed time on the same text-only shot and seed. Check that adding a portrait restores full-size Turbo and that Final remains unchanged. The local history shows why resolution matters. At 107 frames and 16 steps, median recorded time was 264 seconds at 832×480 (24 runs) and 1,008 seconds at 1344×768 (17 runs). These mixed historical jobs illustrate cost, not a measured speedup for this fix.

## 2. Test native frame conditioning for continuous cuts

[Automatic routing](../server/backends/vpipe_backend.py#L2056) sends even a lone previous frame as an ordered picture reference. The prompt asks H3 to preserve the opening, but the model can reinterpret pose, framing and lighting. That can produce a visible jump at a continuous cut.

**Change** — For shots whose only inputs are start or end frames, test an opt-in continuity mode using the [existing FL2VA path](../server/backends/h3c_backend.py#L283). Use native frame flags and remove picture labels from that prompt. Match the canvas first because [h3.c stretches the first frame and crops the last](../../h3.c/README.md#L664). Keep Ref2VA for portraits, props, video, cloned voices and song references. The native flags cannot be combined with those inputs.

### Example at a cut

Shot A ends with a cyclist halfway through a left turn. Shot B should pick up the same lean and screen position. With a soft picture reference, the next clip may open with the cyclist upright or recentered. A native first frame constrains the starting image more directly. It still gives H3 no direct measurement of the cyclist’s speed.

For B, pass the last **visible** frame of A through `--first-frame`. A useful motion prompt would be “The cyclist continues leaning left through the bend, moving left to right. The camera tracks alongside at the same speed. The wheels keep turning.” Use `--last-frame` only when the ending pose is also essential. A distant target pose in a short clip can force an abrupt move.

### Routing rules

- Offer this choice for an uninterrupted action with only frame anchors. Leave deliberate angle changes on the existing route.
- Decide before composing the prompt. Keep action, camera, style and sound instructions. Remove references to numbered pictures that the native frame path will never receive.
- If the shot also needs a singer’s audio, a voice sample or a separate identity image, keep Ref2VA and explain which input requires it. Never discard those inputs to force a frame match.
- Compare at final quality with stock weights on both sides. A four-step Turbo reference draft and a stock FL2VA shot change two variables at once.

**Verify** — Compare both modes at the same seed, size and duration on a moving subject. Inspect the join and the first half-second at normal speed. Adopt the mode only if it reduces position or lighting jumps without freezing motion.

## 3. Use the rendered frame count for speech and music

[Preparation builds the prompt](../server/backends/vpipe_backend.py#L580) before [rounding the frame count](../server/backends/vpipe_backend.py#L672) to H3’s supported lengths. A 30-frame input becomes 39 frames. At 24 fps that adds **375 ms**. I reproduced a 1.4-second dialogue cue disappearing from the prompt because [the cue check](../server/backends/h3_prompt.py#L522) sees only 1.25 seconds, while the render lasts 1.625 seconds.

[Song windows](../server/song_sync.py#L72) also use stored frame counts. [Assembly](../server/assemble.py#L503) normally measures the rendered video. If extra frames survive the cut, later singers can start moving their mouths ahead of the track. Already aligned shots avoid this mismatch.

**Change** — Resolve render length before building the prompt and extracting audio. Calculate subsequent song offsets from the actual kept frames after trims. Preserve explicit source durations. Warn when a cue leaves too little time for the words instead of silently moving the line to the opening.

### When this changes the cut

The [duration picker](../js/app.js#L8204) already offers valid lengths. The 30-frame case is a backend test of a custom input. It does not establish that current music videos drift.

Suppose shot A requests 30 frames and shot B starts on a drum hit. If all 39 rendered frames of A are kept, B appears at 1.625 seconds. Extracting B’s song reference from 1.250 seconds teaches the performer to follow a section 375 ms earlier than what the audience hears. If the edit trims A back to 30 frames, 1.250 seconds is correct.

Keep two counts per shot. Use generated frames for prompt cues and reference extraction length. Use frames surviving the edit for the next shot’s offset. Account for the current shot’s trim-in when looking up its opening audio. Calculate these values on a temporary render plan so preparing a draft leaves the saved edit untouched. For the 1.4-second cue above, only 225 ms remain. Flag that constraint even after restoring the cue.

**Verify** — Use two adjoining music shots with an off-grid first duration. Check the second vocal against the assembled waveform within one frame. Repeat with a trim and an already aligned shot.

## Evidence and limits

I reviewed the local wrapper and native source, inspected saved job metadata and render timings, and prepared test jobs without running inference. Both `python3 tests/h3_prompt.py` and `python3 tests/h3c_backend.py` passed. The backend suite uses a stand-in executable. Regression coverage now includes draft and native frame routing, frame fitting, cue validation and an FFmpeg tone alignment check. Visual gains and wall-clock savings still need paired renders.
