# Faster Storyboard renders with MiniMax H3 and h3.c

**Trial plan · 19 December 2026 · No production settings changed**

Start with **16 steps, 50 layers and reuse 2** on a copy of a singing shot.
It changes one setting, keeps the full canvas and can be tested with the
existing wrapper. Watch the mouth, eyes and hands at normal speed before
judging a still. A faster take that needs a rerender can cost more than the
original.

The goal is to reduce elapsed time from starting a batch to an approved
final video, including upscaling, assembly and rejected takes. A 30–50%
reduction is a stretch target to test. The individual savings below overlap.

## Measured starting point

Apple M5 Max, 128 GB unified memory. The active h3.c configuration uses
50 layers, reuse 1 and no SSD streaming. New projects default to 20 steps.
The projects reviewed here use 16. A separate four-step Turbo checkpoint
is enabled for eligible drafts.

Historical medians from the local `render-timings.json` for `h3c:ref2va` at
16 steps, rounded to the nearest second. Parentheses give the sample count.

| Generated frames at 24 fps | Duration | 832 × 480 | 1344 × 768 |
| ---: | ---: | ---: | ---: |
| 22 | 0.92 s | 1m 04s (9) | 2m 19s (6) |
| 56 | 2.33 s | 2m 14s (15) | 7m 30s (5) |
| 107 | 4.46 s | 4m 24s (23) | 16m 48s (17) |
| 124 | 5.17 s | 5m 14s (12) | 20m 06s (7) |
| 175 | 7.29 s | 8m 20s (4) | 38m 50s (11) |

The 124-frame groups differ by about 3.8×. These records combine different
shots and references. They do not establish the speed or visual quality of
a matched resolution change. The timing history also lacks separate keys
for reuse and layer settings. Keep trial measurements separate.

## First experiment

Use an isolated test configuration and copies of the projects. Keep the live
queue and approved clips intact. The [h3.c wrapper](../server/backends/h3c_backend.py)
reads `h3cOptions` at startup. A change there affects the whole server.

1. Render **GWEN – Saved, scene 12, Upgraded and Refreshed** at 1344 × 768,
   107 frames, 16 steps, 50 layers, `reuse: 1`. Use final mode, a fixed
   nonzero seed and the original audio window. Keep the full preceding
   timeline so the same lyric reaches H3.
2. Repeat with only `reuse: 2` changed. Keep `coreReuse: 0` and
   `tokenReduction: false`. Verify the actual command in each run log.
   Force a fresh render for each variant so a cached take cannot win.
3. If the pair looks promising, repeat with **Echos in Time Ep 2, scene 47,
   Her Own Hand** for quiet speech and **scene 16, Transfer Bay Twelve**
   for two-person blocking. Compare a second seed in reverse order to
   reduce warm-cache bias.
4. Review matched clips blind at normal speed with sound, then step through
   mouths, hands, cuts and fine textures. Compare the first and last kept
   frames against adjacent shots. Record issues even if the render finished.
5. **Proposed adoption rule:** offer Balanced as an opt-in preset if median
   paired elapsed time falls by at least 20% and the review finds no new
   identity, sync, continuity or motion failures. If only dialogue or singing
   fails, retain the baseline for those shots. Confirm on a representative
   batch before changing any defaults.

At 16 steps, h3.c evaluates the denoiser on the first and last steps and
every reuse interval in between. Reuse 1, 2 and 3 therefore require 16, 9
and 6 fresh evaluations. Reuse 2 removes about 44% of these evaluations.
Reference encoding, decoding and file output still take time. The earlier
30–45% elapsed-time estimate remains unverified.

## Next experiments, in order

### 2. Fit shots to H3 frame boundaries

Have the AD compare the required action and speech time with the nearest
legal frame counts. H3 generates 22, 39, 56 and subsequent lengths in
increments of 17, up to 362. Trimming after generation saves no render time.
See [cut planning](../server/storyboard_chat.py) and [song timing](../server/song_sync.py).

In Episode 2, scenes 8, 15, 16, 20, 24, 30, 33, 35 and 41 each keep 144
frames from 158. At 141 frames the cut loses just three frames per shot
(0.125 s). All nine together could avoid generating 153 frames, about 2.5%
of the episode’s 6,108 generated frames. They would also shorten the edit by
27 frames. Recover those from suitable existing handles if the cut must
remain four minutes. Check scene 20’s knock rhythm and every spoken line
before approving changes. Keep locked cuts and musical cues fixed.

### 3. Bypass video generation for suitable inserts

Prototype a still or editorial source in the assembly path. Account for
the time needed to prepare assets and sound. Preserve the shot’s frame
count, cut points, audio mix and any outgoing chain frame.

| Episode 2 scene | Trial | Check |
| --- | --- | --- |
| 12 and 25 | Compose the tape and envelope as artwork | Correct lettering, believable light and perspective |
| 37 and 38 | Push into one interview photo and crop the same image for the detail | Identical faces, cups and sugar packets |
| 42 | Use a document insert | Keep live action if the hand movement carries the reveal |
| 52 | Render black and place the two knocks in the edit | Exact silence where the third knock should fall |

Test scene 52 first. Extend the same idea to titles, credits, freeze frames
and licensed existing footage. This needs new scene handling in Storyboard.

### 4. Match resolution and steps to the shot

Test resolution and step count separately. Compare at the same delivery size.
Include resize or AI upscaling time and inspect moving edges, facial detail,
flicker and text. Measure ordinary resizing before paying for Real-ESRGAN or
SeedVR2. Mixed-resolution generation and automatic per-shot choices need
engineering and validation of the available upscale paths.

| Shot type | First canvas to test | Steps to test separately |
| --- | --- | --- |
| Emotional close-up, dialogue or singing | 1344 × 768 | 16, then 20 only where needed |
| Medium action or establishing view | 960 × 544 | 12–14 |
| Atmospheric footage or short cutaway | 832 × 480 | 10–12 |
| Simple moving insert | 832 × 480 | 8–12 |

Keep the original aspect ratio and check framing after alignment or cropping.
Protect recurring faces and shots that supply the next scene’s starting frame.

### 5. Measure the value of a persistent h3.c worker

Profile process startup, reference encoding, model loading, denoising, VAE
decode, FFmpeg and PNG export on several consecutive short shots. Compare
cold and warm launches. If setup dominates, investigate retaining compatible
model components between jobs. Confirm that the interactive engine can handle
the required references, audio, cancellation and output paths. Test alternating
cast members, seeds, FL2VA and Ref2VA, Turbo and final weights. Check for
stale inputs, memory growth and recovery after a failed job. Keep a fresh
process as the fallback.

### 6. Explore advanced controls individually

- **Layer count.** Try 45 after testing 50. This removes 10% of blocks.
  Check detail, camera stability and clothing across cuts.
- **M5 row-wise INT8.** Test `int8RowFc2` on the normal resident path.
  The local h3.c README reports about 2.6% faster denoiser forwards in its
  own tests. Confirm the flag actually reaches the process.
- **Core reuse.** Try `coreReuse: 4` with whole-denoiser reuse disabled.
  These modes are mutually exclusive. Check rapid motion and speech.
- **Token reduction.** Test last on previews. Check framing and colour.
  Avoid combining it with 40 layers and reuse 3 because h3.c reports colour
  problems with that combination.

## Proposed Settings → Video → Render Optimisation

These are candidate profiles for comparison. The existing Turbo draft
controls remain separate from final rendering.

| Profile | Steps | Layers | Reuse | Canvas |
| --- | ---: | ---: | ---: | --- |
| Quality | 20 | 50 | 1 | Full |
| Cinematic baseline | 16 | 50 | 1 | Full |
| Balanced | 16 | 50 | 2 | Full |
| Fast | 12 | 45 | 2 | Full |
| Adaptive AD | Per shot | Validated profiles | Validated profiles | Per shot |
| Turbo draft | 4 | 50 | 1 | Optional half-size on eligible Ref2VA shots |

Before exposing presets, include the effective settings in render records,
cache invalidation and [time estimates](../server/render_timings.py). Show
the expected project time and allow a shot-level override. Keep a matched
seed comparison available before applying a profile across a project.

## Trial log

Copy a row per run. Save the command, model build, prompt, references and
output with each result. Record the elapsed time from launch to usable clip,
then record any additional finishing time separately.

| Shot / seed | Profile / actual settings | Cold or warm | Render | Finish | Quality observations | Keep or retry |
| --- | --- | --- | ---: | ---: | --- | --- |
| GWEN 12 / 12345 | Cinematic, reuse 1 | Pending | — | — | — | — |
| GWEN 12 / 12345 | Balanced, reuse 2 | Pending | — | — | — | — |

For a matched pair, calculate the percentage saved as
`100 × (baseline seconds − trial seconds) / baseline seconds`.
For the batch decision, include retries and assembly in both totals.
