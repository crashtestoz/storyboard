"""vpipe backend.

Generates a `.vpipeline` file per shot and runs it with
``vpipe --launch <file>``, parsing stdout for progress.

The five templates here are transcriptions of pipelines that were built and
run by hand against real models, not guesses from documentation:

*   ``fl2va``          — text to video+audio
*   ``fl2va`` + anchor — the same, with ``generate-video`` port 5 fed a
                         ``vae-encode`` of a still, so the clip opens on that
                         exact frame (optionally port 6 for the closing frame)
*   ``ref2va``         — ``video-ref-encoder`` with a reference image list,
                         carrying subject/style across the whole clip
*   ``krea2-still``    — a single image, for cheap prompt previews
*   ``wan-i2v``        — Start frame + text to silent video on Wan 2.2's
                         A14B, port 5 fed the same shape of ``vae-encode``
                         FL2VA uses, minus End frame (Wan's DiT has no port
                         for one) and minus audio (Wan has none)
*   ``ltx-2.5``        — text (+ optional start/end frame anchors) to
                         video+audio on the LTX-2.5 plugin, structurally
                         the FL2VA template against ``ltx-2.5``'s own stage
                         types: no reference-image list at all (like
                         FL2VA/Wan), but unlike Wan its Start frame is
                         optional and it decodes audio jointly with video

Hard-won details encoded rather than left to the user:

*   Wan's checkpoint is in_channels=36 — image-to-video only, with no
    text-only mode. Without a Start frame, ``generate-video`` has no
    conditioning latent for ref_latent0 and silently skips at runtime: 0
    frames, no denoise, no error. ``prepare()`` rejects this eagerly (see
    its wan-i2v check) rather than letting a render burn ~40s doing nothing.
*   MiniMax H3 frame counts must be ``17n + 5`` **and** produce at least 8
    latent frames. ``frames: 5`` is accepted by the generate stage and then
    silently fails at VAE decode, writing nothing — hence a minimum of 39.
*   Wan frame counts must be ``4k + 1`` (its VAE's own chunking; see
    ``WAN_FRAME_RULE``).
*   Wan is not guidance-distilled the way H3 is: a negative prompt has to be
    wired to ``diffusion-conditioner`` and on to ``generate-video``'s iport1
    or its ``guidance_scale`` config is a no-op (see ``WAN_NEGATIVE_PROMPT``).
*   ``i8_gemm`` is a lossy speed mode that does nothing on M4 and changes the
    picture on M5, so it is off by default here; quality is the point of a
    long unattended render.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from .. import song_sync
from ..dubbing import speaker_for
from ..soundtrack.board import no_music_in_shots
from ..video_recreation import effective_shot
from ..cast_appearance import PARTS, HEAD_PARTS, selected_parts, describe, selection_instruction
from .base import (
    Backend,
    Check,
    FrameRule,
    JobSpec,
    ModelCapability,
    ProgressEvent,
    RunResult,
    ShotPaths,
)

# --- H3's frame arithmetic -------------------------------------------------
# frames = 17n + 5; latent frames = (frames - 5) / 17 * 5 + 2; decode needs >= 8
H3_FRAME_RULE = FrameRule(
    kind="affine",
    step=17,
    offset=5,
    minimum=39,
    note="MiniMax H3 packs video 17 frames at a time keeping 5 latents, and "
         "its VAE cannot decode fewer than 8 latent frames — so 39 "
         "(1.6s @ 24fps) is the shortest clip that decodes at all.",
)

# MiniMax H3 tiles at its VAE's 16x spatial stride times the DiT's 2x2 patch,
# so generate-video rounds any frame size UP to a multiple of 32. Sizes are
# snapped to it here rather than left to that rounding, because a start-frame
# anchor is vae-encoded at the size this file asks for: if the generate stage
# moves to a different one, the anchor latent's [z, n, h/16, w/16] no longer
# matches, and it is dropped with a warning ("keyframe latent does not
# match ... generating without an anchor") -- the clip renders as plain
# text-to-video and the reference image silently does nothing.
H3_SIZE_ALIGN = 32

# Wan's video VAE compresses in 4-frame chunks after a 1-frame first chunk
# (4k+1) -- see MetalWanVae::align_num_frames in vpipe -- so only 4k+1 has a
# latent form at all; a count that misses it is rounded UP, never truncated.
# There is no documented decode floor the way H3 has one (>= 8 latent
# frames), but a handful of frames is not a clip worth generating, so the
# minimum below is a practical floor, not a model limit.
WAN_FRAME_RULE = FrameRule(
    kind="affine",
    step=4,
    offset=1,
    minimum=41,
    note="Wan packs video 4 frames at a time after a 1-frame first chunk, "
         "so only 4k+1 has a latent form; 41 (~1.7s @ 24fps) is a "
         "practical floor for a clip worth generating, not a hard model "
         "minimum.",
)

# Wan's VAE is 8x spatial and the DiT patches 2x on top (H3's VAE is 16x,
# hence its 32 above), so Wan's legal grid is 16 -- see GenerateVideoStage's
# wan branch in vpipe (align_size_(8 * patch_h, 8 * patch_w)).
WAN_SIZE_ALIGN = 16

# H3-Base generates at a 768-pixel short edge by default. The first entry in
# each group is that base canvas, rounded to the model's required multiple of
# 32. The smaller entries are useful local preview canvases. The separate
# H3-Regenerate-2K service is not part of this local backend, so 2K sizes are
# deliberately not presented as native H3-Base output choices.
ASPECT_TABLE: dict[str, list[str]] = {
    "21:9": ["1792x768", "1344x576", "1120x480"],
    "16:9": ["1344x768", "960x544", "832x480"],
    "4:3":  ["1024x768", "768x576", "640x480"],
    "1:1":  ["768x768", "576x576", "480x480"],
    "3:4":  ["768x1024", "576x768", "480x640"],
    "9:16": ["768x1344", "544x960", "480x832"],
}
ALL_RESOLUTIONS = [r for group in ASPECT_TABLE.values() for r in group]
H3_BASE_RESOLUTIONS = [group[0] for group in ASPECT_TABLE.values()]

# The sizes each model's own documentation actually cites. Anything else in
# ALL_RESOLUTIONS is offered but untested.
H3_TESTED = ["960x544", "832x480", "1344x768"]
KREA_TESTED = ["1024x1024"]
# Empty on purpose: no resolution has actually been rendered with this model
# on this machine yet (unlike H3/Krea-2 above, whose lists came from a real
# run). Offered at every size in ALL_RESOLUTIONS, tested at none.
WAN_TESTED: list[str] = []

# LTX-2.5's VAE compresses time in chunks of 8 with a 1-frame first chunk
# (8k+1), so only that count has a latent form; the stage rounds any other
# count UP and says so (see vpipe-ltx-2.5's docs). There is no documented
# decode floor the way H3 has one, so 49 (~2s @ 24fps) is a practical floor
# for a clip worth generating, not a hard model minimum.
LTX_FRAME_RULE = FrameRule(
    kind="affine",
    step=8,
    offset=1,
    minimum=49,
    note="LTX-2.5's VAE compresses time in chunks of 8, so only 8k+1 has a "
         "latent form; 49 (~2s @ 24fps) is a practical floor for a clip "
         "worth generating, not a hard model minimum.",
)

# LTX-2.5's VAE is 32x spatial, same as H3's -- see vpipe-ltx-2.5's docs
# ("the size must be a multiple of 32, this VAE's spatial compression").
LTX_SIZE_ALIGN = 32

# The shipped text-to-video example is 960x544 (chosen to match the MiniMax
# H3 pipeline for comparison); 768x448 and 512x320 are the sizes its own
# memory/image-to-video walkthroughs measure. Anything else in
# ALL_RESOLUTIONS is offered but untested.
LTX_TESTED = ["960x544", "768x448", "512x320"]

# Prepended to the prompt in sketch mode (see the "sketch" local in
# prepare()) — a plain style instruction, not a technical trick, so it goes
# in the same text every other visual instruction already travels through.
# H3 is guidance-distilled (no negative prompt, no CFG scale — see the vpipe
# docs), so it has no lever to push *away* from its photoreal default; text
# alone only ever nudges it, it does not override it. That is what
# _sketchify_ref() is for on the Ref2VA path — an edge-detected reference
# image is a much stronger signal than any wording here, since the model's
# whole job with a reference is to reproduce what it shows. This text still
# matters for a shot with no reference images to sketch (plain FL2VA) and as
# a second push alongside a sketchified reference.
# Wan, unlike H3, is NOT guidance-distilled -- classifier-free guidance is
# only real when a negative prompt is wired in (see generate-video-stage.h's
# iport1 doc: without one, guidance is forced to 1 and the second forward
# pass is skipped, i.e. the guidance_scale config knob does nothing). This
# is the negative prompt Wan's own reference examples ship.
WAN_NEGATIVE_PROMPT = (
    "Bright tones, overexposed, static, blurred details, subtitles, style, "
    "artwork, painting, picture, still, overall gray, worst quality, low "
    "quality, JPEG compression artifacts, ugly, incomplete, extra fingers, "
    "poorly drawn hands, poorly drawn faces, deformed, disfigured, "
    "malformed limbs, fused fingers, cluttered background, three legs, "
    "many people in the background, walking backwards"
)

SKETCH_STYLE_PREFIX = (
    "STYLE: black-and-white hand-drawn pencil storyboard sketch — heavy, "
    "dark graphite contour lines on plain white paper, loose scratchy "
    "linework, flat monotone, absolutely no color, no photographic detail, "
    "no rendered lighting, shading or reflections. A rough animatic "
    "drawing, not a photograph."
)

# Activates Krea-2's in-context reference-edit path (the ComfyUI-Krea2Edit
# node's mechanism) — see _still_spec()'s identity_ref_path handling. Fetched
# once via a plain model-fetch vpipeline into the workspace; not bundled or
# auto-downloaded, same footing as every other model this app links to
# rather than installs. The directory holds three rank variants — v1_2 is
# the publisher's recommended full-rank one, so the path is explicit rather
# than a bare registered name (which would be ambiguous with three files).
KREA2_IDENTITY_EDIT_LORA = (
    "models/conradlocke/krea2-identity-edit/krea2_identity_edit_v1_2.safetensors"
)

# stdout patterns that mean "this run failed even though it will exit 0"
SILENT_FAILURE_PATTERNS = [
    (r"video decode failed", "VAE decode refused the request and skipped"),
    (r"reference rows are not \[", "reference rows were emitted in the wrong shape"),
    (r"audio decode failed", "audio VAE decode failed"),
    (r"the vision tower produced nothing", "reference encoding produced nothing"),
    (r"encode failed", "an encode step failed"),
    (r"could not be found|not found in the model registry", "a model was missing"),
    # Narrow on purpose: a bare "refused" also appears in the benign
    # wired-pool warning ("the box refused to wire 0 MB"), which is graceful
    # degradation, not failure.
    (r"refused the request|refuses at|refusing to run", "a stage refused the request"),
]

# warnings that look alarming and are not failures
BENIGN_PATTERNS = [
    r"wired pool",              # graceful fall back to reclaimable memory
    r"Full Disk Access",
    r"permission not yet granted",
    r"no camera found",
    r"no Sparkle",
    r"PATH missing required dirs",
]

PROGRESS_RE = re.compile(
    r"\[PROGRESS\]\s+(?P<pct>\d+)%\s+of\s+'(?P<phase>[^']+)'\s+completed"
)
LEVEL_RE = re.compile(r"^\[(?P<lvl>INFO|WARN|ERROR|NORMAL|PROGRESS|DEBUG)\]\s*(?P<rest>.*)$")

# rough share of wall clock each phase takes, for a single overall percentage
PHASE_WEIGHTS = {
    "encoding references": 0.10,
    "denoise": 0.75,
    "vae decode": 0.13,
    "quantize": 1.0,
}
PHASE_ORDER = ["encoding references", "denoise", "vae decode"]


class VpipeBackend(Backend):
    id = "vpipe"
    label = "vpipe (Apple Silicon, Metal)"
    # What prepare() writes the per-shot job to. A subclass that reuses
    # prepare()'s shot handling but runs something other than a vpipeline
    # (h3c_backend) names its own file so neither clobbers the other's.
    SPEC_FILE = "shot.vpipeline"

    def __init__(self, binary: Path, workspace: Path,
                 h3_turbo: dict[str, Any] | None = None):
        self.binary = Path(binary)
        self.workspace = Path(workspace)
        self._proc: subprocess.Popen | None = None
        # "vpipeH3Turbo" in server-config.json: a few-step distillation LoRA
        # per H3 partition, {"ref2va": {"lora", "file", "scale", "steps",
        # "videoShift"}, "fl2va": {...}}. See _h3_turbo.
        self.h3_turbo = h3_turbo if isinstance(h3_turbo, dict) else {}

    def _turbo_label(self, model: str) -> str:
        t = self._h3_turbo(model)
        return f" · Turbo LoRA for drafts ({t['steps']} steps)" if t else ""

    def draft_turbo(self) -> int:
        """Steps a Turbo draft of an H3 Ref2VA shot runs at; 0 when off."""
        t = self._h3_turbo("ref2va")
        return int(t["steps"]) if t else 0

    def turbo_draft_full_size(self, model: str) -> bool:
        """A Turbo draft keeps the project's frame size (see prepare)."""
        return bool(self._h3_turbo(model))

    def _h3_turbo(self, model: str) -> dict[str, Any] | None:
        """The Turbo LoRA settings for this H3 partition, or None.

        A distillation is fit to its own step count and sigma grid, so when
        one applies it decides both: the shot's own steps are replaced by the
        adapter's, and video_shift by the one it was trained on. Ignored
        unless the adapter is actually on disk, so a missing download falls
        back to the plain model rather than failing the render.
        """
        t = self.h3_turbo.get(model)
        if not isinstance(t, dict) or not t.get("lora"):
            return None
        # "lora" is vpipe's registry name, which need not match a folder
        # (lightx2v's adapters share one repo dir), so "file" -- the
        # adapter's path under models/ -- is what to look for when given.
        if not self._model_present(str(t.get("file") or t["lora"])):
            return None
        return {
            "lora": str(t["lora"]),
            "scale": float(t.get("scale", 1.0)),
            "steps": int(t.get("steps", 8)),
            "videoShift": float(t.get("videoShift", 12.0)),
        }

    # ------------------------------------------------------------------ #
    # description
    # ------------------------------------------------------------------ #

    def health(self) -> tuple[bool, str]:
        if not self.binary.exists():
            return False, f"vpipe binary not found at {self.binary}"
        if not os.access(self.binary, os.X_OK):
            return False, f"vpipe binary is not executable: {self.binary}"
        if not self.workspace.exists():
            return False, f"workspace not found at {self.workspace}"
        if not (self.workspace / "models").exists():
            return False, (
                f"no models/ under {self.workspace} — vpipe resolves the model "
                "registry relative to its working directory, so this must be "
                "the directory the models were prepared in"
            )
        return True, ""

    def _model_present(self, rel: str) -> bool:
        """Is this model on disk *and* complete?

        The directory existing is not enough: vpipe writes ``<name>.part``
        beside a shard it is still fetching, so a model being downloaded right
        now looks present. Offering it in the UI would hand the user a render
        that fails minutes later, so treat any ``.part`` under the model tree
        as "not ready".
        """
        root = self.workspace / "models" / rel
        if not root.exists():
            return False
        try:
            return not any(root.rglob("*.part"))
        except OSError:
            return False

    def _ltx_plugin_path(self) -> Path:
        """Where the LTX-2.5 plugin .so lives, if it has been dropped in.

        Every ``ltx-2.5-*`` stage type comes from this plugin, not from
        vpipe itself (see vpipe-ltx-2.5's docs) — launching a spec that
        uses one without it loaded fails with ``unknown stage type
        'ltx-2.5-conditioner'``. Unlike a model, there is exactly one file
        to check for, at a fixed name under the workspace the same way
        ``models/`` is.
        """
        return self.workspace / "plugins" / "vpipe-ltx-2.5.so"

    def capabilities(self) -> list[ModelCapability]:
        fl2va = self._model_present("local/MiniMax-H3-FL2VA-8bit")
        ref2va = self._model_present("local/MiniMax-H3-Ref2VA-8bit")
        krea = self._model_present("krea/Krea-2-Turbo")
        lora = self._model_present("mgwr/M87")
        wan_i2v = self._model_present("local/Wan2.2-I2V-A14B-8bit")
        ltx25_model = self._model_present("local/LTX-2.5-distilled-8bit")
        ltx_missing = []
        healthy, message = self.health()
        if not healthy:
            ltx_missing.append(message)
        if not self._ltx_plugin_path().is_file():
            ltx_missing.append(f"Install the vpipe plugin at {self._ltx_plugin_path()}.")
        if not ltx25_model:
            ltx_missing.append("Run the plugin’s prepare-ltx-2.5-8bit.vpipeline in the vpipe workspace.")

        return [
            ModelCapability(
                id="fl2va",
                label="MiniMax H3 · FL2VA — text / frame anchors → video + audio"
                + self._turbo_label("fl2va"),
                kind="video",
                supports_start_anchor=True,
                supports_end_anchor=True,
                supports_style_refs=False,
                supports_audio=True,
                frame_rule=H3_FRAME_RULE,
                resolutions=ALL_RESOLUTIONS,
                tested_resolutions=H3_TESTED,
                size_align=H3_SIZE_ALIGN,
                default_steps=8,
                available=fl2va,
                unavailable_reason=""
                if fl2va
                else "local/MiniMax-H3-FL2VA-8bit not prepared in this workspace",
            ),
            ModelCapability(
                id="ref2va",
                label="MiniMax H3 · Ref2VA — reference images → video + audio"
                + self._turbo_label("ref2va"),
                kind="video",
                # Ref2VA packs references instead of keyframes; the two are
                # mutually exclusive, so it offers no anchors at all.
                supports_start_anchor=False,
                supports_end_anchor=False,
                supports_style_refs=True,
                max_style_refs=9,
                supports_audio=True,
                frame_rule=H3_FRAME_RULE,
                resolutions=ALL_RESOLUTIONS,
                tested_resolutions=H3_TESTED,
                size_align=H3_SIZE_ALIGN,
                default_steps=8,
                available=ref2va,
                unavailable_reason=""
                if ref2va
                else "local/MiniMax-H3-Ref2VA-8bit not prepared in this workspace",
            ),
            ModelCapability(
                id="wan-i2v",
                label="Wan 2.2 · I2V-A14B — start frame → video (silent)",
                kind="video",
                # Wan's I2V conditioning is one clip-shaped tensor; iport6
                # (End frame) is documented as IGNORED by wan outright, not
                # just unwired-by-default, so this template never sends one.
                # supports_start_anchor is true in the same sense FL2VA's is
                # (a per-shot input this engine consumes), but unlike FL2VA
                # it is not optional for Wan -- see prepare()'s wan-i2v
                # check, which rejects a shot with no Start frame outright.
                supports_start_anchor=True,
                supports_end_anchor=False,
                supports_style_refs=False,
                supports_audio=False,
                frame_rule=WAN_FRAME_RULE,
                resolutions=ALL_RESOLUTIONS,
                tested_resolutions=WAN_TESTED,
                size_align=WAN_SIZE_ALIGN,
                # Not distilled -- the checkpoint's own reference examples
                # run ~40 steps at guidance 3.5, a real multiple of H3's 8.
                default_steps=40,
                available=wan_i2v,
                unavailable_reason=""
                if wan_i2v
                else "local/Wan2.2-I2V-A14B-8bit not prepared in this workspace",
            ),
            ModelCapability(
                id="ltx-2.5",
                label="LTX-2.5 · distilled — text / start+end anchors → video + audio (experimental)",
                kind="video",
                # ltx-2.5-conditioner takes text only -- no reference-image
                # list of any kind, so cast portraits, style/shot references
                # and voice cloning never reach this model (see the plugin's
                # own docs: only a text-to-video and an image-to-video
                # pipeline are shipped, no reference-conditioned one). Unlike
                # Wan, a Start frame is optional -- LTX-2.5 has a real
                # text-only mode -- and unlike both FL2VA and Wan, ports 5/6
                # are a genuine HARD anchor: ref_strength defaults to 1.0,
                # meaning the opening/closing frame IS that picture (measured
                # at 31.1 dB against the source at frame 0), not guidance to
                # reproduce approximately the way Ref2VA's references are.
                # "experimental" in the label because this port's own docs
                # call the end-frame anchor (ref_latent1) written but "not
                # run end to end", and the whole plugin has one measured
                # render at the shipped 5s/960x544 geometry, on a 64 GB
                # machine -- unlike H3/Wan above, there is no track record on
                # a 16-24 GB Mac at that size.
                supports_start_anchor=True,
                supports_end_anchor=True,
                supports_style_refs=False,
                supports_audio=True,
                frame_rule=LTX_FRAME_RULE,
                resolutions=ALL_RESOLUTIONS,
                tested_resolutions=LTX_TESTED,
                size_align=LTX_SIZE_ALIGN,
                default_steps=8,
                engine="vpipe",
                available=not ltx_missing,
                unavailable_reason=" ".join(ltx_missing),
            ),
            ModelCapability(
                id="krea2-still",
                label="Krea-2 Turbo — still image (fast prompt preview)",
                kind="image",
                supports_start_anchor=False,
                supports_end_anchor=False,
                supports_style_refs=False,
                supports_audio=False,
                frame_rule=FrameRule(kind="any", minimum=1),
                resolutions=ALL_RESOLUTIONS,
                tested_resolutions=KREA_TESTED,
                default_steps=8,
                available=krea,
                unavailable_reason=""
                if krea
                else "krea/Krea-2-Turbo not downloaded in this workspace"
                + ("" if lora else " (and the mgwr/M87 LoRA is missing)"),
            ),
        ]

    # ------------------------------------------------------------------ #
    # prepare
    # ------------------------------------------------------------------ #

    def prepare(self, shot: dict, project: dict, paths: ShotPaths, *,
                transformer: str | None = None) -> JobSpec:
        from ..h3_inputs import prompt_inputs
        shot = effective_shot(shot, project)
        paths.ensure()
        model, automatic_reason = _effective_video_model(shot, project)
        if shot.get("referenceVideos") and model != "ref2va":
            raise ValueError("Reference videos require the MiniMax H3 video engine. Change Settings → Video or remove the reference videos.")
        # Keep the H3 speech and prompt conventions for text and native
        # frame jobs. The actual transformer controls geometry and ports.
        transformer = transformer or model
        cap = self.capability(transformer)
        if cap is None:
            raise ValueError(f"unknown model: {model}")
        if not cap.available:
            raise ValueError(cap.unavailable_reason or f"{model} is not available")
        # Wan's checkpoint is in_channels=36 -- architecturally image-to-video
        # only, with no text-only mode the way FL2VA/Ref2VA have. Skip this
        # eagerly: without a Start frame, generate-video has no conditioning
        # latent for ref_latent0 and silently no-ops at runtime (0 frames, no
        # denoise, no error) rather than failing, so this has to be caught
        # here or a render just burns ~40s doing nothing and looks "stuck".
        if model == "wan-i2v" and not _ref_source(shot.get("startRef"), paths):
            raise ValueError(
                "Wan 2.2 has no text-only mode -- it requires a Start frame. "
                "Set a Start frame for this shot, or switch its video engine "
                "to Automatic (MiniMax H3) in Settings."
            )
        # Create Stills uses a synthetic Krea-2 image job, but it copies the
        # shot so it can reuse the scene/cast/reference layers. Dialogue is
        # irrelevant to that image preview and must not require a prepared
        # dialogue.wav take or block native speech validation below.
        if (
            cap.kind == "video"
            and shot.get("dialogueSource") == "recording"
            and (shot.get("dialogue") or "").strip()
        ):
            from ..store import speech_fingerprint
            speech = paths.abs_dir / "dialogue.wav"
            if not speech.exists():
                raise ValueError(
                    "Dialogue source is set to a separate recording, but no "
                    "dialogue take exists. Select a healthy speech engine, "
                    "press Generate in the Dialogue panel, preview the take, "
                    "then render again."
                )
            if (shot.get("dialogueSpokenText", "").strip() != shot["dialogue"].strip()
                    or shot.get("dialogueSpokenStyle", "").strip() != shot.get("dialogueStyle", "").strip()
                    or (shot.get("speechFingerprint") and shot["speechFingerprint"] != speech_fingerprint(shot, project))):
                raise ValueError(
                    "Dialogue recording is out of date because the line or "
                    "voice direction changed. Press Generate in the Dialogue "
                    "panel before rendering again."
                )

        # Resolution is a project setting, not a per-shot one: a storyboard
        # produces one video, and mixing frame sizes between shots would just
        # mean rescaling them all back together later. A shot-level value is
        # still honoured as a fallback for boards written before the move.
        res = (
            (project.get("defaults") or {}).get("resolution")
            or shot.get("resolution")
            or cap.resolutions[0]
        )
        width, height = _wh(res)
        draft = bool((project.get("defaults") or {}).get("draft"))
        # Sketch is a draft-only sub-option — it means nothing on its own,
        # since it exists to make an already-fast draft faster still.
        sketch = draft and bool((project.get("defaults") or {}).get("sketch"))
        # Draft trades visual fidelity for speed (a small frame, fewer
        # steps) — it does not mean silent. Dialogue, sound accents and the
        # background bed are exactly what a draft exists to let someone
        # check quickly, alongside the motion, before spending the time on a
        # full-quality render. Sketch is the one exception: it is a silent,
        # motion-only pass (see the frame-count comment below), so there is
        # no dialogue or sound to generate in the first place.
        with_audio = cap.supports_audio and not sketch
        if (
            cap.kind == "video"
            and shot.get("dialogue")
            and shot.get("dialogueSource") == "native"
            and not cap.supports_audio
        ):
            raise ValueError(
                f"H3 native speech requires an audio-capable video engine; {model} "
                "generates silent video. Switch Dialogue source to a separate "
                "recording, or change the project's video engine to Automatic "
                "(MiniMax H3) in Settings."
            )
        # Speech, timed effects and song extraction all see the generated
        # duration. Keep the original requested frame count on the board.
        if cap.kind == "video":
            frames = cap.frame_rule.snap(int(shot.get("frames") or cap.frame_rule.minimum))
            shot = {**shot, "frames": frames}
        prompt = _resolved_prompt(
            prompt_inputs(shot, transformer),
            project,
            with_audio=with_audio,
            model=model,
        )
        if sketch:
            prompt = f"{SKETCH_STYLE_PREFIX} {prompt}"
        # Whether this render asks H3 to speak its own dialogue aloud --
        # cloned from a reference clip, or in a voice H3 judges fits the
        # character and scene when there's no clip to clone (see
        # _speaks_line_aloud) -- the orchestrator needs to know this so it
        # does not also relay a leftover TTS take onto the clip afterwards,
        # which is exactly the "second voice" bug this replaced. False
        # whenever audio is not being generated at all (draft mode), since
        # there is then nothing for H3 to speak into.
        natively_spoken = with_audio and _speaks_line_aloud(shot, project, model)
        steps = cap.default_steps if model == "ltx-2.5" else int(shot.get("steps") or cap.default_steps)
        # Turbo is a draft tool: a final render always runs the full model at
        # the shot's own steps.
        turbo = self._h3_turbo(transformer) if draft else None
        if turbo:
            steps = turbo["steps"]
        seed = int(shot.get("seed") or 0)

        if draft and (sketch or not self.turbo_draft_full_size(transformer)):
            # A draft is the same render at a smaller size: the steps stay
            # the shot's own (which defaults to the project's), so only the
            # resolution decides how rough it is. A Turbo draft is already
            # fast, so it keeps the project's frame size instead.
            width, height, _ = _draft_geometry(
                width, height, steps, cap.size_align
            )
        # Full-size too: most of ASPECT_TABLE is a multiple of 32 already, but
        # 640x368 and 960x720 are not, and an un-snapped size costs the anchor.
        width = _align_up(width, cap.size_align)
        height = _align_up(height, cap.size_align)

        if cap.kind == "image":
            # Two distinct reference mechanisms, not one:
            #
            # 1. Chain continuation ("_chainRef", set only by "Create
            #    Stills" for its mid/end phases) — plain img2img from the
            #    previous phase's own output. A pixel-level continuation,
            #    not an edit, so it stays on the ordinary ref-latent path.
            #
            # 2. Identity reference (this shot's own Start Ref, or the
            #    first selected character's portrait when no anchor is
            #    set) — routed through Krea-2's identity-edit LoRA instead
            #    of plain img2img. Cast appearance is otherwise never
            #    shown to Krea-2 at all, only described in words, which
            #    "Create Stills" showed is not enough on its own.
            #
            # A Start Ref of kind "chain" is excluded from this, though: that's
            # an auto-continuation from whatever the previous shot happened to
            # end on, not a reference anyone chose for this shot's own subject.
            # The identity-edit LoRA doesn't just softly nudge composition —
            # per _still_spec's own docstring, it grounds the prompt in what
            # the reference actually shows, so pointing it at an unrelated
            # inherited frame (e.g. the prior live-action shot's last frame,
            # for a shot that is actually a title card) overrides this shot's
            # own prompt instead of anchoring it. A manually chosen Start Ref
            # is exactly the kind of deliberate per-shot reference this path
            # is for, so only the auto-chained kind is skipped here.
            #
            # Krea-2 takes exactly one reference either way, so only the
            # first candidate found is used, never a blend of several.
            chain_ref_path = _ref_source(shot.get("_chainRef"), paths)
            identity_ref_path = None
            if not chain_ref_path:
                start_ref = shot.get("startRef")
                if not (isinstance(start_ref, dict) and start_ref.get("kind") == "chain"):
                    identity_ref_path = _ref_source(start_ref, paths)
                if not identity_ref_path:
                    wanted = set(shot.get("characterIds") or [])
                    for ch in project.get("characters") or []:
                        if ch.get("id") in wanted and ch.get("image"):
                            identity_ref_path = _ref_source(ch.get("image"), paths)
                            if identity_ref_path:
                                break
            chain_strength = float(shot.get("imgStrength") or 0.6) if chain_ref_path else 0.0
            spec, outputs = self._still_spec(
                shot, paths, prompt, width, height, steps, seed,
                chain_ref_path=chain_ref_path, chain_strength=chain_strength,
                identity_ref_path=identity_ref_path,
            )
            frames_dir = None
            frames = 0
            render_frames = 0
            stretch_factor = 1.0
            save_frames = False
        else:
            # Sketch renders the fewest frames the model can decode at all —
            # real motion from the real model, just far fewer samples of it —
            # then run() stretches the clip back out to this shot's actual
            # length by holding frames, so it drops into the cut at the
            # right duration without costing anything to regenerate.
            render_frames = cap.frame_rule.minimum if sketch else frames
            stretch_factor = (frames / render_frames) if sketch else 1.0
            save_frames = (not draft) or _has_downstream_chain(shot, project)
            if transformer == "ref2va":
                spec, outputs = self._ref2va_spec(
                    shot, project, paths, prompt, width, height, render_frames,
                    steps, seed, draft, save_frames, with_audio, sketch
                )
            elif model == "wan-i2v":
                spec, outputs = self._wan_i2v_spec(
                    shot, paths, prompt, width, height, render_frames, steps,
                    seed, save_frames, sketch
                )
            elif model == "ltx-2.5":
                spec, outputs = self._ltx25_spec(
                    shot, paths, prompt, width, height, render_frames, steps,
                    seed, save_frames, with_audio, sketch
                )
            else:
                spec, outputs = self._fl2va_spec(
                    shot, paths, prompt, width, height, render_frames, steps,
                    seed, draft, save_frames, with_audio, sketch
                )
            frames_dir = paths.abs_frames if save_frames else None

        spec_path = paths.abs_dir / self.SPEC_FILE
        spec_path.write_text(json.dumps(spec, indent=2) + "\n")

        return JobSpec(
            shot_id=shot["id"],
            expected_outputs=outputs,
            frames_dir=frames_dir,
            expected_frames=render_frames if save_frames else 0,
            # Filled in by the orchestrator from this machine's own timings
            # (render_timings.py); a backend has no business guessing it.
            payload={
                "spec_path": str(spec_path),
                "rel_spec": f"{paths.pipe_dir}/{self.SPEC_FILE}",
                "cwd": str(self.workspace),
                "model": transformer,
                "frames": render_frames,
                "width": width,
                "height": height,
                "steps": steps,
                "draft": draft,
                "save_frames": save_frames,
                "nativeDialogueSpoken": natively_spoken,
                "dialogueWarning": dialogue_warning(shot, project, model) if with_audio else "",
                "turbo": bool(turbo),
                "sketch": sketch,
                "sketchStretchFactor": stretch_factor,
            },
            summary=(
                f"{cap.label.split('—')[0].strip()} · {width}x{height}"
                + (f" · {frames}f" if cap.kind == "video" else "")
                + f" · {steps} steps"
                + (" · SKETCH" if sketch else " · DRAFT" if draft else "")
                + (f" · {automatic_reason}" if automatic_reason else "")
            ),
        )

    # -- templates ------------------------------------------------------ #

    def _fl2va_spec(self, shot, paths, prompt, w, h, frames, steps, seed,
                    draft=False, save_frames=True, with_audio=True, sketch=False):
        """Text-to-video, plus optional first/last frame anchors on ports 5/6."""
        stages: list[dict] = [
            _model_select("local/MiniMax-H3-FL2VA-8bit"),
            _text_prompt(prompt),
            {
                "id": "diffusion-conditioner",
                "type": "diffusion-conditioner",
                "iports": [
                    {"src": "text-prompt", "oport": 0},
                    {"src": "", "oport": 0},
                    {"src": "model-select", "oport": 0},
                ],
                "config": {"unload_when_idle": "always"},
            },
            _h3_config(turbo=self._h3_turbo("fl2va") if draft else None),
        ]

        # anchors: a still becomes a latent via load-image -> resample -> vae-encode.
        # lanczos because the anchor is the only place the source picture's
        # detail enters the model; everything after it is latents.
        anchor_ports: dict[int, str] = {}
        for port, key, sid in ((5, "startRef", "start"), (6, "endRef", "end")):
            ref = shot.get(key)
            src = _ref_source(ref, paths)
            if not src:
                continue
            if sketch:
                # A pinned frame is vae-encoded pixel-for-pixel, so a
                # sketchified anchor guarantees that exact frame is a line
                # drawing rather than hoping the text carries it there.
                src = _sketchify_ref(src, paths.abs_dir / "sketch-refs")
            stages += [
                {
                    "id": f"load-{sid}",
                    "type": "load-image",
                    "iports": [],
                    "config": {"url": [src]},
                },
                {
                    "id": f"resample-{sid}",
                    "type": "image-resample",
                    "iports": [{"src": f"load-{sid}", "oport": 0}],
                    "config": {
                        "width": w,
                        "height": h,
                        "fit": "crop",
                        "algorithm": "lanczos",
                    },
                },
                {
                    "id": f"vae-encode-{sid}",
                    "type": "vae-encode",
                    "iports": [
                        {"src": f"resample-{sid}", "oport": 0},
                        {"src": "model-select", "oport": 0},
                    ],
                    "config": {},
                },
            ]
            anchor_ports[port] = f"vae-encode-{sid}"

        iports = _empty_ports(10)
        iports[0] = {"src": "diffusion-conditioner", "oport": 0}
        iports[2] = {"src": "model-select", "oport": 0}
        for port, stage_id in anchor_ports.items():
            iports[port] = {"src": stage_id, "oport": 0}
        iports[9] = {"src": "minimax-h3-model-config", "oport": 0}

        stages.append(_generate_video(iports, w, h, frames, steps, seed))
        # Audio decodes whenever this render is generating audio at all — see
        # the with_audio comment in prepare(): draft trims the picture, not
        # the sound; sketch is the one case that trims both.
        stages += _decode_and_save(paths, audio=with_audio, save_frames=save_frames)
        return {"id": f"shot-{shot['id']}", "stages": stages, "subpipelines": []}, \
               _outputs(paths)

    def _wan_i2v_spec(self, shot, paths, prompt, w, h, frames, steps, seed,
                      save_frames=True, sketch=False):
        """Start frame + text to video, via the Start-frame anchor on port 5.

        Wan's checkpoint is image-to-video only (in_channels=36): port 5
        must be fed or generate-video silently skips (0 frames, no error).
        prepare() rejects a shot with no Start frame before this is ever
        called, so `src` below is guaranteed, not optional -- the `if src`
        guard stays as defense in depth, not the real gate.

        Wan has no End-frame port at all (see the module docstring) and no
        audio, so this is otherwise the FL2VA template with those two
        removed and a negative prompt added -- Wan is not guidance-distilled,
        so without one `generate-video`'s guidance_scale config does nothing
        (see WAN_NEGATIVE_PROMPT).
        """
        stages: list[dict] = [
            _model_select("local/Wan2.2-I2V-A14B-8bit"),
            _text_prompt(prompt),
            {
                "id": "text-prompt-negative",
                "type": "text-prompt",
                "iports": [],
                "config": {"text": WAN_NEGATIVE_PROMPT},
            },
            {
                "id": "diffusion-conditioner",
                "type": "diffusion-conditioner",
                "iports": [
                    {"src": "text-prompt", "oport": 0},
                    {"src": "text-prompt-negative", "oport": 0},
                    {"src": "model-select", "oport": 0},
                ],
                "config": {"unload_when_idle": "always"},
            },
            _wan_config(),
        ]

        iports = _empty_ports(10)
        iports[0] = {"src": "diffusion-conditioner", "oport": 0}
        iports[1] = {"src": "diffusion-conditioner", "oport": 1}
        iports[2] = {"src": "model-select", "oport": 0}

        # Same load -> resample -> vae-encode shape FL2VA uses for its start
        # anchor, except `frames` has to be told to vae-encode too: Wan's
        # conditioning latent is the encoding of the image followed by
        # (frames - 1) blank frames, not of the image alone (see
        # vae-encode-stage's `frames` config doc) -- so it must match
        # generate-video's `frames` exactly, the same "must match" rule
        # Ref2VA's reference encoder follows.
        src = _ref_source(shot.get("startRef"), paths)
        if src:
            if sketch:
                src = _sketchify_ref(src, paths.abs_dir / "sketch-refs")
            stages += [
                {
                    "id": "load-start",
                    "type": "load-image",
                    "iports": [],
                    "config": {"url": [src]},
                },
                {
                    "id": "resample-start",
                    "type": "image-resample",
                    "iports": [{"src": "load-start", "oport": 0}],
                    "config": {
                        "width": w,
                        "height": h,
                        "fit": "crop",
                        "algorithm": "lanczos",
                    },
                },
                {
                    "id": "vae-encode-start",
                    "type": "vae-encode",
                    "iports": [
                        {"src": "resample-start", "oport": 0},
                        {"src": "model-select", "oport": 0},
                    ],
                    "config": {"frames": frames},
                },
            ]
            iports[5] = {"src": "vae-encode-start", "oport": 0}

        iports[9] = {"src": "wan2-model-config", "oport": 0}

        stages.append(_generate_video(iports, w, h, frames, steps, seed))
        stages += _decode_and_save(paths, audio=False, save_frames=save_frames)
        return {"id": f"shot-{shot['id']}", "stages": stages, "subpipelines": []}, \
               _outputs(paths)

    def _ltx25_spec(self, shot, paths, prompt, w, h, frames, steps, seed,
                    save_frames=True, with_audio=True, sketch=False):
        """Text (+ optional start/end frame anchors) to video+audio on the
        LTX-2.5 plugin.

        Structurally the FL2VA template with LTX's own stage types. Two
        edges are specific to this conditioner, per the plugin's own docs:
        it emits two contexts, video on oport 0 (-> generate-video iport 0)
        and audio on oport 2 (-> iport **10**, not adjacent to the others);
        miss the second and the render silently goes video-only rather than
        failing. Anchors are ref_latent0/ref_latent1, exactly FL2VA's ports
        5/6, but held HARD by default (ltx-2.5-model-config's ref_strength
        defaults to 1.0 -- the frame IS that picture -- left unset here
        rather than re-stated, since that default is what makes this engine
        worth choosing over Ref2VA's soft references in the first place).
        There is no reference-image list at all, so a cast portrait or style
        reference never reaches this model regardless of what is attached
        to the shot -- capabilities() reflects that with supports_style_refs
        False, and the caller is expected to have surfaced it before this
        runs.
        """
        stages: list[dict] = [
            _model_select("local/LTX-2.5-distilled-8bit"),
            _text_prompt(prompt),
            {
                "id": "ltx-2.5-conditioner",
                "type": "ltx-2.5-conditioner",
                "iports": [
                    {"src": "text-prompt", "oport": 0},
                    {"src": "", "oport": 0},
                    {"src": "model-select", "oport": 0},
                ],
                "config": {"unload_when_idle": "auto"},
            },
            {
                "id": "ltx-2.5-model-config",
                "type": "ltx-2.5-model-config",
                "iports": [],
                "config": {"audio_seconds": 0.0},
            },
        ]

        # anchors: a still becomes a latent via load-image -> resample ->
        # vae-encode, exactly FL2VA's shape (see its own anchor loop for why
        # lanczos: the anchor is the only place the source picture's detail
        # enters the model, everything after it is latents).
        anchor_ports: dict[int, str] = {}
        for port, key, sid in ((5, "startRef", "start"), (6, "endRef", "end")):
            ref = shot.get(key)
            src = _ref_source(ref, paths)
            if not src:
                continue
            if sketch:
                src = _sketchify_ref(src, paths.abs_dir / "sketch-refs")
            stages += [
                {
                    "id": f"load-{sid}",
                    "type": "load-image",
                    "iports": [],
                    "config": {"url": [src]},
                },
                {
                    "id": f"resample-{sid}",
                    "type": "image-resample",
                    "iports": [{"src": f"load-{sid}", "oport": 0}],
                    "config": {
                        "width": w,
                        "height": h,
                        "fit": "crop",
                        "algorithm": "lanczos",
                    },
                },
                {
                    "id": f"vae-encode-{sid}",
                    "type": "vae-encode",
                    "iports": [
                        {"src": f"resample-{sid}", "oport": 0},
                        {"src": "model-select", "oport": 0},
                    ],
                    "config": {},
                },
            ]
            anchor_ports[port] = f"vae-encode-{sid}"

        iports = _empty_ports(11)
        iports[0] = {"src": "ltx-2.5-conditioner", "oport": 0}
        iports[2] = {"src": "model-select", "oport": 0}
        for port, stage_id in anchor_ports.items():
            iports[port] = {"src": stage_id, "oport": 0}
        iports[9] = {"src": "ltx-2.5-model-config", "oport": 0}
        iports[10] = {"src": "ltx-2.5-conditioner", "oport": 2}

        stages.append(_generate_video(iports, w, h, frames, steps, seed))
        stages += _decode_and_save(paths, audio=with_audio, save_frames=save_frames)
        return {"id": f"shot-{shot['id']}", "stages": stages, "subpipelines": []}, \
               _outputs(paths)

    def _ref2va_spec(self, shot, project, paths, prompt, w, h, frames, steps,
                     seed, draft=False, save_frames=True, with_audio=True,
                     sketch=False):
        """Reference-conditioned video via video-ref-encoder's file list."""
        # Voice/style audio references still go in during a draft — without
        # them H3 has nothing to clone a character's voice from, and a
        # draft is exactly when someone wants to hear whether that voice is
        # right before spending full-quality render time on it. Sketch is
        # silent by design, so there is no voice to clone into and no point
        # sending the reference at all.
        start = shot.get("startRef")
        if isinstance(start, dict) and start.get("kind") == "chain" and not _ref_source(start, paths):
            raise ValueError("Start frame chains from a previous scene that has not been resolved; render its source first")
        refs = _ref2va_references(
            shot, project, paths, include_audio_refs=with_audio, sketch=sketch
        )

        stages: list[dict] = [
            _model_select("local/MiniMax-H3-Ref2VA-8bit"),
            _text_prompt(prompt),
            _h3_config(with_audio_timestep=True,
                       turbo=self._h3_turbo("ref2va") if draft else None),
            {
                "id": "video-ref-encoder",
                "type": "video-ref-encoder",
                "iports": [
                    {"src": "text-prompt", "oport": 0},
                    {"src": "model-select", "oport": 0},
                ],
                "config": {
                    "references": refs,
                    # must match generate-video's frames exactly — a mismatch
                    # is a shape error 50 layers deep
                    "frames": frames,
                    "reference_image_short_edge": 512 if draft else 1024,
                    "unload_when_idle": "auto",
                },
            },
        ]

        iports = _empty_ports(10)
        iports[0] = {"src": "video-ref-encoder", "oport": 0}
        iports[2] = {"src": "model-select", "oport": 0}
        iports[7] = {"src": "video-ref-encoder", "oport": 1}
        iports[8] = {"src": "video-ref-encoder", "oport": 2}
        iports[9] = {"src": "minimax-h3-model-config", "oport": 0}

        stages.append(_generate_video(iports, w, h, frames, steps, seed))
        stages += _decode_and_save(paths, audio=with_audio, save_frames=save_frames)
        return {"id": f"shot-{shot['id']}", "stages": stages, "subpipelines": []}, \
               _outputs(paths)

    def _still_spec(self, shot, paths, prompt, w, h, steps, seed,
                    chain_ref_path=None, chain_strength=0.0,
                    identity_ref_path=None):
        """Krea-2 Turbo single image, in one of three modes.

        Plain text-to-image when neither reference is set.

        ``chain_ref_path`` + ``chain_strength`` (> 0) make this an ordinary
        img2img pass: the reference is vae-encoded and wired onto
        generate-image's ref-latent iport, which for Krea-2 doubles as the
        img2img init (see generate-image-stage.h). This is a pixel-level
        continuation — "Create Stills" uses it to chain mid/end from the
        previous phase's own output instead of three unrelated rolls that
        happen to share a prompt.

        ``identity_ref_path`` instead routes through Krea-2's identity-edit
        LoRA (conradlocke/krea2-identity-edit, fetched into
        models/conradlocke/krea2-identity-edit/): the reference goes to
        *both* generate-image's ref-latent iport (at strength 0 — a clean
        anchor, not an img2img blend, per the model catalogue's own wiring
        note) and diffusion-conditioner's ref_image iport, where Krea-2's
        Qwen3-VL tower grounds the prompt in what the reference actually
        shows. This is what lets a still start from an actual character
        portrait instead of only a text description of one. The two modes
        are mutually exclusive by construction (prepare() never sets both).
        """
        out_rel = f"{paths.pipe_dir}/still.jpeg"
        use_chain = bool(chain_ref_path) and chain_strength > 0.0
        use_identity = bool(identity_ref_path) and not use_chain

        krea2_config = {"lora": "mgwr/M87", "lora_scale": 1.0}
        if use_identity:
            # The identity/few-step slot takes the edit adapter; the style
            # slot keeps the existing aesthetic LoRA active alongside it —
            # the pairing krea2-model-config's own docs describe.
            krea2_config = {
                "lora": KREA2_IDENTITY_EDIT_LORA,
                "lora_scale": 1.0,
                "lora2": "mgwr/M87",
                "lora2_scale": 1.0,
            }

        stages = [
            _model_select("krea/Krea-2-Turbo"),
            _text_prompt(prompt),
            {
                "id": "krea2-model-config",
                "type": "krea2-model-config",
                "iports": [],
                "config": krea2_config,
            },
            {
                "id": "scheduler-select",
                "type": "scheduler-select",
                "iports": [],
                "config": {"steps": steps, "shift": 0.3},
            },
        ]

        cond_ref_iport = {"src": "", "oport": 0}
        if use_identity:
            stages += [
                {
                    "id": "load-identity-ref",
                    "type": "load-image",
                    "iports": [],
                    "config": {"url": [identity_ref_path]},
                },
                {
                    "id": "resample-identity-ref",
                    "type": "image-resample",
                    "iports": [{"src": "load-identity-ref", "oport": 0}],
                    "config": {
                        "width": w,
                        "height": h,
                        "fit": "crop",
                        "algorithm": "lanczos",
                    },
                },
            ]
            cond_ref_iport = {"src": "resample-identity-ref", "oport": 0}

        stages.append({
            "id": "diffusion-conditioner",
            "type": "diffusion-conditioner",
            "iports": [
                {"src": "text-prompt", "oport": 0},
                {"src": "", "oport": 0},
                {"src": "model-select", "oport": 0},
                cond_ref_iport,
                {"src": "", "oport": 0},
                {"src": "krea2-model-config", "oport": 0},
            ],
            "config": {},
        })

        ref_iport = {"src": "", "oport": 0}
        ref_strength = None
        if use_chain:
            # Same load -> resample -> vae-encode shape FL2VA uses for its
            # frame anchors — resampled to this render's own size so the
            # latent geometry matches, the same reason that matters there.
            stages += [
                {
                    "id": "load-still-ref",
                    "type": "load-image",
                    "iports": [],
                    "config": {"url": [chain_ref_path]},
                },
                {
                    "id": "resample-still-ref",
                    "type": "image-resample",
                    "iports": [{"src": "load-still-ref", "oport": 0}],
                    "config": {
                        "width": w,
                        "height": h,
                        "fit": "crop",
                        "algorithm": "lanczos",
                    },
                },
                {
                    "id": "vae-encode-still-ref",
                    "type": "vae-encode",
                    "iports": [
                        {"src": "resample-still-ref", "oport": 0},
                        {"src": "model-select", "oport": 0},
                    ],
                    "config": {},
                },
            ]
            ref_iport = {"src": "vae-encode-still-ref", "oport": 0}
            ref_strength = chain_strength
        elif use_identity:
            stages.append({
                "id": "vae-encode-identity-ref",
                "type": "vae-encode",
                "iports": [
                    {"src": "resample-identity-ref", "oport": 0},
                    {"src": "model-select", "oport": 0},
                ],
                "config": {},
            })
            ref_iport = {"src": "vae-encode-identity-ref", "oport": 0}
            ref_strength = 0.0

        generate_config = {
            "height": h,
            "width": w,
            "steps": steps,
            "seed": seed,
            "i8_gemm": False,
        }
        if ref_strength is not None:
            generate_config["strength"] = ref_strength

        stages += [
            {
                "id": "generate-image",
                "type": "generate-image",
                "iports": [
                    {"src": "diffusion-conditioner", "oport": 0},
                    {"src": "", "oport": 0},
                    {"src": "model-select", "oport": 0},
                    {"src": "", "oport": 0},
                    {"src": "scheduler-select", "oport": 0},
                    ref_iport,
                    {"src": "", "oport": 0},
                    {"src": "krea2-model-config", "oport": 0},
                ],
                "config": generate_config,
            },
            {
                "id": "vae-decode",
                "type": "vae-decode",
                "iports": [
                    {"src": "generate-image", "oport": 0},
                    {"src": "model-select", "oport": 0},
                ],
                "config": {},
            },
            {
                "id": "save-image",
                "type": "save-image",
                "iports": [{"src": "vae-decode", "oport": 0}],
                "config": {"path": out_rel, "quality": 95},
            },
        ]
        return {"id": f"shot-{shot['id']}", "stages": stages, "subpipelines": []}, \
               [paths.abs_dir / "still.jpeg"]

    # ------------------------------------------------------------------ #
    # run
    # ------------------------------------------------------------------ #

    def run(
        self,
        spec: JobSpec,
        on_event: Callable[[ProgressEvent], None],
        should_cancel: Callable[[], bool],
    ) -> RunResult:
        argv = [str(self.binary)]
        # Every ltx-2.5-* stage type comes from the plugin, not vpipe itself
        # -- launching without it fails with "unknown stage type
        # 'ltx-2.5-conditioner'". Scoped to this model only, so every other
        # render's argv and log stay exactly as they were before this engine
        # existed. prepare()'s capabilities() check already refused to offer
        # this model if the plugin was missing, so the path is trusted here.
        if spec.payload.get("model") == "ltx-2.5":
            argv += ["--plugin", str(self._ltx_plugin_path())]
        argv += ["--launch", spec.payload["rel_spec"]]
        result = RunResult(started_at=time.time())

        proc = subprocess.Popen(
            argv,
            cwd=spec.payload["cwd"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        self._proc = proc
        phase_pct: dict[str, float] = {}
        denoise_started_at: float | None = None

        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\n")
                if not line:
                    continue

                m = LEVEL_RE.match(line)
                level = m.group("lvl") if m else "INFO"
                text = m.group("rest") if m else line
                result.log.append((level, text))
                result.log_times.append(time.strftime("%H:%M:%S"))

                pm = PROGRESS_RE.search(line)
                if pm:
                    phase = pm.group("phase")
                    phase_pct[phase] = float(pm.group("pct"))
                    eta = None
                    if phase == "denoise":
                        if denoise_started_at is None:
                            denoise_started_at = time.time()
                        eta = _denoise_eta_seconds(
                            denoise_started_at, phase_pct[phase], time.time()
                        )
                    on_event(
                        ProgressEvent(
                            phase=phase,
                            percent=_overall(phase_pct),
                            detail=text,
                            log_line=text,
                            log_level=level,
                            eta_seconds=eta,
                            phase_percent=phase_pct[phase],
                        )
                    )
                else:
                    on_event(ProgressEvent(percent=_overall(phase_pct),
                                           log_line=text, log_level=level))

                if should_cancel():
                    self._terminate(proc, spec)
                    result.cancelled = True
                    break

            proc.wait(timeout=30)
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            result.error = f"{type(exc).__name__}: {exc}"
            self._terminate(proc, spec)
        finally:
            result.exit_code = proc.returncode
            result.ended_at = time.time()
            self._proc = None

        # Sketch rendered the fewest frames the model can decode, not this
        # shot's actual length — stretch the clip back out now, once, rather
        # than at every later place something reads its duration (assembly,
        # the player, a future dub pass).
        factor = float(spec.payload.get("sketchStretchFactor") or 1.0)
        if (
            not result.cancelled
            and not result.error
            and result.exit_code == 0
            and spec.payload.get("sketch")
            and factor > 1.01
            and spec.expected_outputs
        ):
            _stretch_clip(spec.expected_outputs[0], factor, result.log)

        return result

    def _terminate(self, proc: subprocess.Popen, spec: JobSpec) -> None:
        """Escalate, because vpipe does not always answer the polite signals.

        Observed by hand: SIGTERM and then SIGINT (its documented Ctrl-C path)
        both went unanswered for several seconds. Nothing has been written yet
        at that point in most runs, so a hard kill is safe — and we can check
        that rather than assume it.
        """
        if proc.poll() is not None:
            return
        wrote_anything = any(p.exists() for p in spec.expected_outputs)
        for sig, grace in ((signal.SIGTERM, 5), (signal.SIGINT, 5)):
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=grace if wrote_anything else 2)
                return
            except subprocess.TimeoutExpired:
                continue
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass

    def cancel(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass

    # ------------------------------------------------------------------ #
    # validation
    # ------------------------------------------------------------------ #

    def extra_checks(self, spec: JobSpec, result: RunResult) -> Iterable[Check]:
        # A line already classified as benign is excluded from the
        # silent-failure scan, rather than only being counted separately.
        # Without this the two lists do not interact and a known-harmless
        # warning can still fail the run: "wired pool: the box refused to
        # wire 0 MB" is graceful degradation, and it tripped a pattern
        # looking for a refusal.
        def benign(text: str) -> bool:
            return any(re.search(pat, text, re.I) for pat in BENIGN_PATTERNS)

        joined = "\n".join(text for _lvl, text in result.log if not benign(text))

        hits: list[str] = []
        for pattern, meaning in SILENT_FAILURE_PATTERNS:
            if re.search(pattern, joined, re.IGNORECASE):
                hits.append(meaning)
        yield Check(
            "log scan",
            not hits,
            "; ".join(sorted(set(hits))) if hits else "no silent-failure patterns",
        )

        # Only meaningful for video: a run that never reached the denoise loop
        # did not generate anything, whatever its exit code says.
        if spec.expected_frames:
            saw_denoise = any(
                "denoise" in text and "PROGRESS" in lvl for lvl, text in result.log
            ) or "of 'denoise'" in joined
            yield Check(
                "denoise ran",
                saw_denoise,
                "denoise progress reported" if saw_denoise
                else "no denoise progress ever reported",
            )

        benign_lines = [
            text for lvl, text in result.log if lvl == "WARN" and benign(text)
        ]
        if benign_lines:
            yield Check(
                "warnings classified",
                None,
                f"{len(benign_lines)} benign warning(s) ignored (e.g. wired pool)",
            )


# ---------------------------------------------------------------------------
# stage helpers
# ---------------------------------------------------------------------------

def _model_select(hf_dir: str) -> dict:
    return {
        "id": "model-select",
        "type": "model-select",
        "iports": [],
        "config": {"hf_dir": hf_dir},
    }


def _text_prompt(text: str) -> dict:
    return {
        "id": "text-prompt",
        "type": "text-prompt",
        "iports": [],
        "config": {"text": text},
    }


def _h3_config(with_audio_timestep: bool = False,
               turbo: dict | None = None) -> dict:
    cfg = {
        "video_shift": 12.0,
        "audio_shift": 3.0,
        "condition_timestep": 1.0,
        "audio_seconds": 0.0,
    }
    if with_audio_timestep:
        cfg["condition_audio_timestep"] = 1.0
    if turbo:
        # The shift is part of the adapter, not a preference: lightx2v's
        # 768p distillations were trained on 6, everything else on 12.
        cfg["video_shift"] = turbo["videoShift"]
        cfg["lora"] = turbo["lora"]
        cfg["lora_scale"] = turbo["scale"]
    return {
        "id": "minimax-h3-model-config",
        "type": "minimax-h3-model-config",
        "iports": [],
        "config": cfg,
    }


def _wan_config() -> dict:
    # boundary_ratio deliberately omitted -- unset, generate-video reads it
    # from the checkpoint's own model_index.json (0.9) rather than this
    # stage overriding it; see wan2-model-config-stage's own doc on why an
    # absent key must not be emitted as if it were a choice.
    return {
        "id": "wan2-model-config",
        "type": "wan2-model-config",
        "iports": [],
        "config": {"guidance_scale": 3.5, "guidance_scale_2": 3.5},
    }


def _empty_ports(n: int) -> list[dict]:
    return [{"src": "", "oport": 0} for _ in range(n)]


def _generate_video(iports, w, h, frames, steps, seed) -> dict:
    return {
        "id": "generate-video",
        "type": "generate-video",
        "iports": iports,
        "config": {
            "height": h,
            "width": w,
            "frames": frames,
            "fps": 24,
            "steps": steps,
            "seed": seed,
            # lossy accelerated mode: no-op on M4, alters the picture on M5.
            "i8_gemm": False,
            "unload_when_idle": "always",
        },
    }


def _decode_and_save(paths: ShotPaths, audio: bool,
                     save_frames: bool = True) -> list[dict]:
    stages = [
        {
            "id": "vae-decode",
            "type": "vae-decode",
            "iports": [
                {"src": "generate-video", "oport": 0},
                {"src": "model-select", "oport": 0},
            ],
            "config": {},
        },
        {
            "id": "rgb-to-video",
            "type": "rgb-to-video",
            "iports": [{"src": "vae-decode", "oport": 0}],
            "config": {"fps": 24},
        },
    ]
    if save_frames:
        stages.append({
            "id": "save-frames",
            "type": "save-image",
            "iports": [{"src": "vae-decode", "oport": 0}],
            "config": {
                "path": f"{paths.pipe_frames}/frame-%04d.png",
                "format": "png",
            },
        })
    save_iports = [{"src": "rgb-to-video", "oport": 0}]
    if audio:
        stages.insert(
            0,
            {
                "id": "audio-vae-decode",
                "type": "audio-vae-decode",
                "iports": [
                    {"src": "generate-video", "oport": 1},
                    {"src": "model-select", "oport": 0},
                ],
                "config": {},
            },
        )
        save_iports.append({"src": "audio-vae-decode", "oport": 0})
    stages.append(
        {
            "id": "save-video",
            "type": "save-video",
            "iports": save_iports,
            "config": {
                "output_url": f"{paths.pipe_dir}/clip.mp4",
                "enable_video": True,
                "enable_audio": audio,
            },
        }
    )
    return stages


def _outputs(paths: ShotPaths) -> list[Path]:
    return [paths.abs_dir / "clip.mp4"]


def _stretch_clip(path: Path, factor: float, log: list[tuple[str, str]]) -> None:
    """Hold sketch mode's frames to fill this shot's real duration.

    Sketch renders at 24fps same as any other clip — it just asks for far
    fewer of them (see the frame-count comment in prepare()). ``setpts``
    slows the timeline by ``factor`` and the matching output ``-r`` makes
    ffmpeg fill it back in by holding each rendered frame rather than
    inventing motion between them, which is exactly what a low-sample
    preview should look like: choppy, not smoothed over.

    Best-effort: a clip left at its short, rendered length is still usable
    (just shorter than the shot calls for), so a failure here is a warning
    in the log, not a reason to fail the render.
    """
    if not path.exists():
        return
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        log.append(("WARN", "ffmpeg not on PATH — sketch clip left at its "
                             "rendered length, not stretched to match the "
                             "shot's full duration"))
        return
    tmp = path.with_suffix(".stretch.mp4")
    cmd = [
        ffmpeg, "-y", "-i", str(path),
        "-vf", f"setpts={factor:.6f}*PTS",
        "-r", "24", "-an",
        str(tmp),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)
        tmp.replace(path)
        log.append(("INFO", f"sketch clip held {factor:.2f}x to match this "
                             f"shot's full length"))
    except Exception as exc:  # noqa: BLE001 - surfaced to the UI, not fatal
        log.append(("WARN", f"could not stretch sketch clip to full "
                             f"duration: {exc}"))
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# misc helpers
# ---------------------------------------------------------------------------

def _align_up(v: int, align: int) -> int:
    """Round up to a multiple of `align` — the same direction generate-video
    rounds, so snapping here is a no-op there rather than a second move."""
    if align <= 1:
        return v
    return ((v + align - 1) // align) * align


DRAFT_STEPS = 8


def _draft_geometry(w: int, h: int, steps: int,
                    align: int = 16) -> tuple[int, int, int]:
    """Shrink a request so a draft answers "does the shot work" quickly.

    What is safe to cut, and what is not:

    *   **Pixels** — the big lever. Denoise cost is proportional to frame area,
        so the draft caps the long edge at 384 px and never uses more than
        half-size. Rounded UP to `align`, the multiple the model tiles at.
        Up rather than down because generate-video rounds up: a draft that
        rounded the other way would be re-rounded there, and a start-frame
        anchor encoded at this size would stop matching.
    *   **Steps** — video drafts ignore the count returned here and keep the
        shot's own (a draft only lowers the resolution). Still images at the
        Small size still use it unless they set a fixed count: capped at
        DRAFT_STEPS (8), or the shot's own count if that
        is lower. Drafts used to run at 4, but 8 is truer to the final
        render's motion and composition, and at draft size it still takes
        only a minute or two on an M5 Max.
    *   **Frames — NOT cut.** The whole point of a draft here is checking
        motion, and a shorter clip is a different motion. Length is preserved.
    *   **Seed — NOT changed** (handled by the caller). Same seed keeps the
        draft indicative of the final; it will not be identical, because
        changing the resolution changes the latent geometry, but the framing
        and the move carry over.
    """
    scale = min(0.5, 384.0 / max(w, h))
    dw = _align_up(max(align, round(w * scale)), align)
    dh = _align_up(max(align, round(h * scale)), align)
    return dw, dh, min(steps, DRAFT_STEPS) if steps > 0 else DRAFT_STEPS


def _wh(res: str) -> tuple[int, int]:
    try:
        w, h = res.lower().split("x")
        return int(w), int(h)
    except Exception:  # noqa: BLE001
        return 960, 544


def _has_downstream_chain(shot: dict, project: dict) -> bool:
    shot_id = shot.get("id")
    if not shot_id:
        return False
    for other in project.get("shots") or []:
        for key in ("startRef", "endRef"):
            ref = other.get(key)
            if (
                isinstance(ref, dict)
                and ref.get("kind") == "chain"
                and ref.get("from") == shot_id
            ):
                return True
    return False


def dialogue_warning(shot: dict, project: dict, model: str) -> str:
    """Explain when an explicit native cue will be lost or may run past a cut."""
    from ..length_estimate import dialogue_start, dialogue_seconds, FPS
    at = dialogue_start(shot)
    if not at or not (shot.get("dialogue") or "").strip() or model != "ref2va":
        return ""
    song = song_sync.window(shot, project)
    if not (song or _speaks_line_aloud(shot, project, model) or _clones_voice(shot, project, model)):
        return ""
    clip = song_sync.render_frames(shot, project) / FPS
    if at >= clip:
        return f"The {at:g}s cue falls outside the {clip:.3f}s clip. H3 will use automatic timing."
    first = song_sync.trim_start(shot)
    end = first + song_sync.kept_frames(shot, project) / FPS
    if not first <= at < end:
        return f"The {at:g}s cue falls in trimmed footage. Adjust the cue or trims."
    if song:
        # Vocal speed comes from the uploaded audio, not a speaking-rate estimate.
        if at >= song["seconds"]:
            return "The vocal begins after H3’s 15-second audio reference limit."
        return ""
    spoken, _ = dialogue_seconds(shot, None)
    if spoken > end - at:
        return (f"Only {end - at:.3f}s remain after the {at:g}s cue. The line needs about "
                f"{spoken:.1f}s. Start earlier, shorten the line or extend the scene.")
    return ""


def _resolved_prompt(
    shot: dict,
    project: dict,
    with_audio: bool = True,
    model: str = "",
    fmt: str | None = None,
) -> str:
    """The prompt a shot is rendered with.

    A plain Ref2VA shot can be written in the layout H3 was trained on
    instead (``promptFormat`` in server-config.json, or ``fmt`` here); see
    ``h3_prompt``. Everything below describes the older assembly, which a
    video recreation shot and every other model still use.

    Parts in the order MiniMax H3's own examples use.

    1. the project scene description — subject and style, every shot
    1b. the cast this shot uses — "Name: description", so the shot prompt can
        refer to them by name
    2. this shot's prompt — action, camera and mood, this shot only
    3. the dialogue — spoken outright by H3 itself when Dialogue source is
       "native" (Ref2VA only), cloning the speaker's own voice clip when one
       is attached, or improvising a voice that fits the character and scene
       when it isn't; otherwise a silent lip-movement cue for a separate
       recording to be dubbed in afterwards
    4. the project soundscape — the constant ambient bed, every shot
    5. this shot's sound note — the accents specific to this clip

    All the sound sits at the end, bed before accents, because that is the
    shape H3's shipped examples take ("... the brushwork shimmers as the
    camera closes in. Gentle lapping water, a soft breeze through pines,
    distant birdsong.") and because the model generates the soundtrack in the
    same denoise loop as the picture rather than dubbing it on afterwards —
    so the sound description is conditioning, not metadata.

    Ref2VA already sends the speaking character's voice clip in as a
    soundtrack reference when one is attached (see ``_ref2va_references``) —
    verified to be enough on its own for H3 to reproduce a line accurately.
    Without one, H3 is still asked to speak the line, just without a clip to
    clone from. Native h3.c frame jobs keep the H3 dialogue layout with
    the frame bindings removed. Voice references require Ref2VA.

    Sound parts are dropped for a model with no audio (a still), where they
    would only compete with the visual description.
    """
    shot = effective_shot(shot, project)
    from . import h3_prompt
    if model == "ref2va":
        shot = {**shot, "frames": song_sync.render_frames(shot, project)}
    if h3_prompt.applies(shot, with_audio, model, fmt):
        return h3_prompt.build(shot, project)
    parts = []
    if model in ("fl2va", "ltx-2.5"):
        # FL2VA's and LTX-2.5's image inputs are true first/last-frame
        # anchors rather than members of Ref2VA's <Picture N> list. Put the
        # temporal alignment at the beginning of the prompt, as required by
        # the H3 video guide -- LTX-2.5's own docs ask for the same dense,
        # explicit style of prompt, so there is no reason to withhold it
        # there.
        alignment = []
        if shot.get("startRef"):
            alignment.append("Picture 1 is the Start frame at 0.00 seconds")
        if shot.get("endRef"):
            picture_number = 2 if shot.get("startRef") else 1
            frames = int(shot.get("frames") or 0)
            seconds = max(frames - 1, 0) / 24 if frames else 0
            alignment.append(
                f"Picture {picture_number} is the End frame at {seconds:.2f} seconds"
            )
        if alignment:
            parts.append(
                "How the reference pictures align with the target video — "
                + "; ".join(alignment) + "."
            )
    has_shot_refs = model == "ref2va" and bool(_shot_reference_images(shot))
    if has_shot_refs:
        parts.append(
            "The shot reference image set is the primary visual reference for "
            "this clip's location, framing, lighting and surface details."
        )
        parts.append(
            "Use character portraits for identity and material details only; "
            "do not copy their pose, camera angle, or background."
        )
    if model == "ref2va" and shot.get("referenceVideos"):
        parts.append(
            "Use the reference video for the scene's environment, composition, lighting, camera "
            "and performer placement. Cast portraits supply character identity only; the reference "
            "video and explicit shot instructions determine the setting, framing, costumes and actions."
        )
    parts.append((project.get("sceneDescription") or "").strip())
    render_style = (project.get("renderStyle") or "").strip()
    if render_style:
        parts.append(f"Render style: {render_style}")
    parts.append("Shared scene and Cast details are defaults. Explicit shot instructions take priority for actions, setting, and appearance changes.")

    # A head-only remake must not also condition on Cast wardrobe/body/pose
    # prose. Portraits remain identity references, not composition keyframes.
    reference_appearance = model == "ref2va" and bool(shot.get("referenceVideos"))
    appearance_parts = selected_parts(shot)
    head_only = reference_appearance and appearance_parts == list(HEAD_PARTS)
    partial_appearance = reference_appearance and appearance_parts != list(PARTS)
    for ch in _shot_characters(shot, project):
        name = (ch.get("name") or "").strip()
        if partial_appearance and not appearance_parts:
            continue
        if partial_appearance and not head_only and ch.get("image"):
            parts.append(f"{name}: take {describe(appearance_parts)} from the Cast portrait; all other appearance attributes come from the corresponding reference performer. Preserve the reference's person count, placement and performance.")
            continue
        if head_only and ch.get("image"):
            parts.append(
                f"{name}: preserve face, facial features, hair and head shape from the Cast portrait. "
                "Use the corresponding reference-video performer for body, clothing and performance. "
                "Replace that lead performer's identity only when visible; retain the reference's "
                "person count, framing and background performers."
            )
            continue
        desc = (ch.get("description") or "").strip()
        character = _character_description(name, desc)
        if character:
            parts.append(character)
        if model == "ref2va" and ch.get("image"):
            parts.append(
                f"{name or 'The selected character'}: use the character portrait "
                "and Cast description together to maintain appearance. Use the "
                "portrait for visual identity and the Cast description for "
                "persistent appearance details, clothing, and equipment. Ignore "
                "pose and background in the portrait or Cast description. "
                "Follow the scene prompt for actions, expressions, posture, "
                "camera, environment, and any explicit appearance changes."
                + (" When the shot asks to recreate a reference performer, take clothing, "
                   "accessories, posture, gaze and movement from that performer as directed "
                   "in the shot prompt; the Cast portrait continues to supply the replacement "
                   "character’s identity." if shot.get("referenceVideos") else "")
            )

    bindings = _reference_bindings(shot, project, model)
    start = shot.get("startRef")
    if model == "ref2va" and (shot.get("startRef") or shot.get("endRef")):
        parts.append(
            "The Start frame and End frame references describe the intended "
            "opening and closing composition. Ref2VA uses them as ordered "
            "visual references rather than hard-pinned keyframes; preserve "
            "their identity, layout and continuity while following the shot "
            "action."
        )
    if model == "ref2va" and isinstance(start, dict) and start.get("kind") == "chain":
        parts.append("Continue naturally from the previous scene reference. Preserve its environment, "
                     "lighting, character position and direction of motion at the opening, while "
                     "using the original cast portraits for identity. This is continuity guidance, "
                     "not a fixed first frame.")
    for entry in bindings:
        parts.append(f"{entry['token']}: {entry['name']} reference; use for {entry['role']} only")
    shot_prompt = (shot.get("prompt") or "").strip()
    tags = {e["tag"]: e["token"] for e in bindings if e["tag"]}
    def replace_tag(match):
        tag = match.group(1)
        if tag not in tags:
            # FL2VA has no prompt-addressable reference-image list. A tag can
            # legitimately remain in the prompt when a user switches away
            # from Ref2VA; keep its meaning as ordinary words and let the UI
            # explain that the image is inactive instead of failing prepare.
            if model != "ref2va":
                return tag.replace("-", " ").replace("_", " ")
            raise ValueError(f"Unknown or unsupported reference tag @{tag}")
        return tags[tag]
    parts = [re.sub(r"@([A-Za-z0-9_-]+)", replace_tag, part) for part in parts]
    shot_prompt = re.sub(r"@([A-Za-z0-9_-]+)", replace_tag, shot_prompt)
    parts.append(shot_prompt)
    if reference_appearance and isinstance(shot.get("castIdentityParts"), list):
        parts.append(selection_instruction(shot))
    line = (shot.get("dialogue") or "").strip()
    clones_voice = bool(line) and _clones_voice(shot, project, model)
    speaks_aloud = bool(line) and (clones_voice or _speaks_line_aloud(shot, project, model))
    if with_audio:
        cue = _dialogue_visual_cue(shot, project, clones_voice=clones_voice, speaks_aloud=speaks_aloud)
        if cue:
            parts.append(cue)

    if with_audio:
        if project.get("soundscapeInShots", True):
            parts.append((project.get("soundscape") or "").strip())
        parts.append((shot.get("soundNote") or "").strip())
        if no_music_in_shots(project):
            # The cut gets one continuous soundtrack laid over it afterwards;
            # music H3 improvises per shot would clash with it at every cut.
            parts.append("No music: sound effects and ambience only, the score is added separately.")
        if line and not speaks_aloud:
            parts.append(
                "Generated audio contains ambient sound only: no spoken words, "
                "no voice, and no intelligible dialogue; the voice line is "
                "dubbed separately."
            )
        elif line and speaks_aloud:
            # The shared soundscape may quite reasonably say "no speech" for
            # an otherwise quiet scene. Once native H3 dialogue is selected,
            # that ambient constraint must not cancel the explicit spoken
            # line or its corresponding mouth movement.
            parts.append(
                "Dialogue priority: the selected character must speak the "
                "specified line aloud" +
                (" with the reference clip's voice identity" if clones_voice
                 else " in a voice that fits the character and scene") +
                "; any 'no speech' instruction applies only to background or "
                "unrelated voices."
            )
            # H3 generates the whole soundtrack in one pass, so a short line
            # in a long clip leaves seconds of audio it fills with more
            # talking — improvised, garbled, or words lifted from the voice
            # reference clip (a 7-word line in a 10 s shot came back as a
            # stream of gibberish). Say what the line is NOT,
            # and roughly where it sits, not only what it is.
            parts.append(_only_this_line(shot, project, clones_voice))
            parts.append(_voice_direction(shot, project, clones_voice))
        elif not line:
            if model == "ref2va" and shot.get("followReferenceSinging") and shot.get("referenceVideos"):
                parts.append(
                    "Reference performance priority: follow the reference video's sung vocals and visible "
                    "mouth movements. Align the cast's lip shapes, syllable onsets, sustained vowels, "
                    "phrase endings and pauses with the lyrics and vocal timing in the attached reference "
                    "clip. Match each visible singer to the corresponding replacement character. "
                    "Treat each performer independently: visible mouth movement in the reference takes priority over soundtrack vocals. "
                    "A listening performer keeps their own reference mouth expressions even while another performer or the soundtrack sings. "
                    "During instrumental passages, follow the reference performance without inventing "
                    "singing. No additional spoken dialogue, extra lyrics, ad-libbing or unrelated voices."
                )
            else:
                parts.append(_no_dialogue(shot, project))
    return " ".join(_sentence(p) for p in parts if p)


def _voice_direction(shot: dict, project: dict, clones_voice: bool) -> str:
    """The scene's delivery for the line, said last so it wins.

    A voice clip carries a reading of its own -- calm, upbeat, whatever the
    sample happened to be -- and H3 drifts toward it unless told plainly
    that this scene's direction replaces it.
    """
    style = " ".join((shot.get("dialogueStyle") or "").split()).rstrip(" .")
    # The character's own voice, the same in every scene, comes first; the
    # scene's direction follows and shapes it (tone, volume, pace).
    who = speaker_for(shot, project) or {}
    voice = " ".join((who.get("voiceDescription") or "").split()).rstrip(" .")
    if voice and style:
        style = f"{voice}; in this scene: {style}"
    elif voice:
        style = voice
    if not style:
        return ""
    speaker = _speaker_name(shot, project)
    # The Dialogue tab is where delivery is decided. A word like "whispers"
    # left in the scene's action text otherwise competes with it -- and won
    # over a direction to scream.
    authority = (" How the line sounds comes only from this direction: any "
                 "wording about the voice in the scene action above describes "
                 "the action, not the delivery.")
    override = (" It also overrides the tone, volume and pace of the "
                "reference voice clip." if clones_voice else "")
    return f"Voice direction for {speaker}'s line: {style}.{authority}{override}"


def _no_dialogue(shot: dict, project: dict) -> str:
    """Say so when the shot has no dialogue.

    H3 generates picture and sound together and gives a voice to any face on
    screen unless told otherwise, so a blank dialogue box left to itself comes
    back with murmuring. The guards in ``_only_this_line`` only run when there
    is a line; this is the same instruction for the shot with none.
    """
    shot = effective_shot(shot, project)
    if shot.get("referenceVideos"):
        return (
            "No on-screen dialogue or singing: each performer keeps their mouth closed or "
            "uses only the reference's natural non-singing expressions during their own appearance. "
            "Preserve the reference's person count, visibility and cuts between individual performers. "
            "Music and any recorded vocals are background soundtrack only; visible performers do "
            "not mouth the lyrics or produce additional speech or singing."
        )
    text = (
        "There is no dialogue in this clip: nobody speaks, with no spoken "
        "words, no voices, no murmuring and no vocal sounds of any kind, only "
        "the scene's sound effects and ambience."
    )
    start = shot.get("startRef")
    if isinstance(start, dict) and start.get("kind") == "chain":
        text += (
            " The previous scene's dialogue has already ended: this clip opens "
            "with no speech at all."
        )
    names = [
        (c.get("name") or "").strip()
        for c in _shot_characters(shot, project)
        if (c.get("name") or "").strip()
    ]
    if names:
        who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        text += (
            f" {who} {'is' if len(names) == 1 else 'are'} on screen but silent "
            "for the whole clip: mouth closed."
        )
    return text


def _only_this_line(shot: dict, project: dict, clones_voice: bool) -> str:
    """Keep native speech to the scripted line, once, with no filler."""
    from ..length_estimate import FPS, dialogue_seconds

    speaker = _speaker_name(shot, project)
    text = (
        f"{speaker} speaks only this one line, exactly once, and says nothing "
        "else: no extra words, no repeats, no ad-libbing, and no other voices."
    )
    if clones_voice:
        # "Sets how they sound" let H3 copy the clip's calm reading over an
        # explicit direction to shout.
        text += (
            " The reference voice clip sets only who they sound like (timbre, "
            "pitch and accent), never what they say and never how they say "
            "it: do not copy its tone, volume, pace or mood, and do not "
            "repeat any words from it."
        )
    # A cast member who is on screen but not speaking is still a visible
    # face H3 will happily give a voice to — a silent cast member beside a
    # speaking one came back with mumbling before and after the line that the
    # same shot without them did not have.
    # "No other voices" alone is not enough; name who stays quiet.
    # And a shot chained from the previous one is told to "continue
    # naturally" from it — which H3 also applies to the sound: shots 6 and 7
    # of the same board, both chained from a shot that ended mid-conversation,
    # opened with a burst of speech before the scripted line even started.
    start = shot.get("startRef")
    if isinstance(start, dict) and start.get("kind") == "chain":
        text += (
            " The previous scene's dialogue has already ended: this clip opens "
            f"with no speech at all, and nobody talks until {speaker} starts "
            "the line."
        )
    speaker_obj = speaker_for(shot, project)
    silent = [
        (c.get("name") or "").strip()
        for c in _shot_characters(shot, project)
        if c is not speaker_obj and (c.get("name") or "").strip()
    ]
    if silent:
        who = silent[0] if len(silent) == 1 else ", ".join(silent[:-1]) + " and " + silent[-1]
        text += (
            f" {who} {'is' if len(silent) == 1 else 'are'} on screen but silent "
            "for the whole clip: mouth closed, no speech, no murmuring, no "
            "vocal sounds of any kind."
        )
    clip = int(shot.get("frames") or 0) / FPS
    speech, _ = dialogue_seconds(shot, None)
    if clip and speech:
        text += (
            f" The line takes only about {speech:.0f} seconds of this "
            f"{clip:.0f}-second clip; before and after it there is no speech at "
            "all, only the scene's sound effects and ambience."
            if clip - speech > 1.5 else
            " Apart from the line there is no speech, only the scene's sound "
            "effects and ambience."
        )
    return text


def _effective_video_model(shot: dict, project: dict) -> tuple[str, str]:
    """Choose the logical video engine for the shot.

    H3 uses the Ref2VA prompt and speech conventions. The h3.c backend
    selects its transformer separately in h3_inputs.route, including FL2VA
    for text-only shots and compatible native keyframes.
    """
    requested = (
        shot.get("model")
        or (project.get("defaults") or {}).get("model")
        or "ref2va"
    )
    if requested in ("krea2-still", "wan-i2v", "ltx-2.5"):
        return requested, ""
    return "ref2va", ""


def _ref2va_references(
    shot: dict,
    project: dict,
    paths: ShotPaths,
    include_audio_refs: bool = True,
    sketch: bool = False,
) -> list[str]:
    """Reference order for Ref2VA, strongest shot-local signals first.

    Start/end and other shot-local images come first, then character
    portraits for the shot's cast. Project style refs are not included
    automatically — a shot only sends one if it's also in that shot's own
    reference images.
    """
    images: list[str] = []
    sounds: list[str] = []
    videos: list[str] = []

    def add_image(ref: Any, again: bool = False) -> None:
        src = _ref_source(ref, paths)
        if sketch and src:
            src = _sketchify_ref(src, paths.abs_dir / "sketch-refs")
        if src and (again or src not in images) and len(images) < 9:
            images.append(src)

    def add_sound(ref: Any) -> None:
        src = _ref_source(ref, paths)
        if src and src not in sounds and len(sounds) < 3:
            sounds.append(src)

    # Native frames bypass this helper. Ref2VA takes ordered pictures.
    for entry in _reference_bindings(shot, project, "ref2va"):
        if entry["token"].startswith("<Video"):
            src = _ref_source(entry["ref"], paths)
            if src and src not in videos:
                videos.append(src)
        else:
            add_image(entry["ref"], again=entry["name"] == "End frame")

    # Only the character who actually speaks this shot's line — every other
    # cast member's voice clip would just be a second, unlabelled candidate
    # voice for the same line, which is exactly the kind of ambiguity that
    # caused H3 to blend/duplicate a voice instead of cloning one cleanly.
    # A line sung to the uploaded soundtrack (see song_sync) sends its own
    # stretch of the song instead: that is the clip's audio, and a voice clip
    # beside it would be a second voice competing with the vocal. Only with
    # the trained prompt layout, which is what labels it "fully_copy" -- and
    # only with a picture, the same condition the prompt builder applies.
    from . import h3_prompt
    song = (song_sync.window(shot, project)
            if include_audio_refs and (images or videos)
            and h3_prompt.applies(shot, True, "ref2va") else None)
    if song:
        segment = song_sync.extract(song, paths.data_dir, paths.abs_dir / song_sync.SEGMENT_NAME)
        if segment is None:
            raise ValueError(
                "This scene sings to the soundtrack, but its part of the song could not be "
                "cut from the soundtrack file. Check the file in Settings -> Soundtrack."
            )
        sounds.append(str(segment))
    elif include_audio_refs and shot.get("dialogueSource", "auto") != "recording" and (shot.get("dialogue") or "").strip():
        speaker = speaker_for(shot, project)
        if speaker:
            add_sound(speaker.get("voice"))

    # "audio can never be the only kind": a voice clip with no picture
    # alongside it is not a request Ref2VA accepts, so drop the sound rather
    # than have the encoder refuse the whole thing.
    if sounds and not (images or videos):
        sounds = []

    refs = images + sounds + videos
    if len(refs) > 12:
        raise ValueError("Ref2VA accepts at most 12 references in total; remove unused references")
    return refs


def _reference_bindings(shot: dict, project: dict, model: str) -> list[dict]:
    """One ordered manifest shared by prompt labels and image encoder inputs.

    Every auto-routed shot renders through Ref2VA now (see
    _effective_video_model), so in practice this is always called with
    ``model="ref2va"``. The gate below is kept for the dormant FL2VA path
    (still reachable by calling this directly, e.g. in its own tests):
    FL2VA anchors are wired straight to the model's keyframe ports and are
    not members of a prompt-addressable reference list, so a non-Ref2VA
    model must keep getting an empty manifest here, exactly as before.
    """
    shot = effective_shot(shot, project)
    candidates = []
    if model == "ref2va":
        start = shot.get("startRef")
        if start:
            if isinstance(start, dict) and start.get("kind") == "chain":
                candidates.append((start, "Previous scene",
                                   "opening composition, position, lighting and direction of travel; retain original cast identity"))
            else:
                candidates.append((start, "Start frame", "opening frame and composition"))
        if shot.get("endRef"):
            candidates.append((shot["endRef"], "End frame", "closing frame and composition"))
        # Named by its tag when it has one ("vr-headset reference"), not
        # the generic "Shot reference", which also doubled up as "Shot
        # reference reference" in the prompt.
        candidates.extend((r, (r.get("tag") or "").strip().lstrip("@") if isinstance(r, dict) and r.get("tag") else "Shot",
                           "environment and composition")
                          for r in (shot.get("referenceImages") or []))
        appearance_parts = selected_parts(shot)
        cast_role = describe(appearance_parts) + " identity" if appearance_parts != list(PARTS) or isinstance(shot.get("castIdentityParts"), list) else "character identity"
        candidates.extend((c["image"], c.get("name") or "Character", cast_role)
                          for c in _shot_characters(shot, project)
                          if c.get("image") and (not shot.get("referenceVideos") or appearance_parts))
        # Project style refs are a library, not an automatic input: a shot
        # only sends one if it's been added to that shot's own reference
        # images, same as any other picked image.
    if model == "ref2va":
        video_role = "environment, composition, motion and camera"
        if shot.get("followReferenceSinging"):
            video_role += ", and singing performance"
        candidates.extend((r, "Video", video_role + "; follow the shot prompt for character replacements and other changes")
                          for r in (shot.get("referenceVideos") or []))
    result, seen, tags = [], {}, set()
    counts = {"Picture": 0, "Video": 0}
    video_keys = {r.get("path") if isinstance(r, dict) else r
                  for r in (shot.get("referenceVideos") or [])}
    for ref, name, role in candidates:
        data = ref if isinstance(ref, dict) else {"path": ref}
        key = data.get("path") or data.get("resolved") or ("chain:" + data.get("from", "") if data.get("kind") == "chain" else "")
        if not key:
            continue
        tag = (data.get("tag") or "").strip().lstrip("@")
        # A shot that ends on the picture it starts from sends it twice, once
        # as each frame. Merged into one, H3 was never told how the shot ends.
        both_ends = name == "End frame" and key in seen
        if both_ends:
            first = result[0]       # the Start frame, which keeps the picture's one tag
            if tag and first["tag"] not in ("", tag):
                raise ValueError("Use one reference entry per tagged image")
            if tag and not first["tag"]:
                if not re.fullmatch(r"[A-Za-z0-9_-]+", tag):
                    raise ValueError(f"Reference tags must be unique letters, digits, hyphens or underscores: @{tag}")
                first["tag"] = tag
                tags.add(tag)
            tag = ""
        if tag and (not re.fullmatch(r"[A-Za-z0-9_-]+", tag) or tag in tags):
            raise ValueError(f"Reference tags must be unique letters, digits, hyphens or underscores: @{tag}")
        if key in seen and not both_ends:
            existing = next(entry for entry in result if entry["token"] == seen[key])
            existing["name"] += " / " + name
            existing["role"] += "; " + (data.get("role") or role)
            if tag:
                # The same file can legitimately arrive twice with different
                # roles now that a Start/End frame joins the same candidate
                # list as tagged shot references -- e.g. a Start frame that's
                # also tagged @corridor for the prompt to address directly.
                # One physical image still gets exactly one <Picture N> and
                # exactly one tag; only a genuine conflict (two different
                # tags claiming the same image) is an authoring error.
                if existing["tag"] and existing["tag"] != tag:
                    raise ValueError("Use one reference entry per tagged image")
                if not existing["tag"]:
                    existing["tag"] = tag
                    tags.add(tag)
            continue
        kind = "Video" if key in video_keys else "Picture"
        limit = 3 if kind == "Video" else 9
        if counts[kind] >= limit:
            raise ValueError(f"Ref2VA accepts at most {limit} unique {kind.lower()} references; remove unused references")
        counts[kind] += 1
        token = f"<{kind} {counts[kind]}>"
        seen.setdefault(key, token)
        if tag:
            tags.add(tag)
        result.append(dict(ref=ref, token=token, tag=tag, name=name,
                           role=data.get("role") or role))
    return result


def _shot_reference_images(shot: dict) -> list[Any]:
    """All image references for Ref2VA, including labeled frame references."""
    refs = []
    if shot.get("startRef"):
        refs.append(shot.get("startRef"))
    if shot.get("endRef"):
        refs.append(shot.get("endRef"))
    refs.extend(shot.get("referenceImages") or [])
    return refs


def _clones_voice(shot: dict, project: dict, model: str) -> bool:
    """True when this render can hand H3 the speaking character's own voice
    clip as an audio reference, so it can be asked to actually say the line
    instead of only moving its mouth to it.

    Only Ref2VA takes soundtrack references at all (see
    ``_ref2va_references``) — FL2VA has no mechanism to tell H3 what anyone
    sounds like, so asking it to "speak in their own voice" there would be
    asking it to invent one, not clone one.
    """
    if model != "ref2va" or shot.get("dialogueSource", "auto") == "recording":
        return False
    speaker = speaker_for(shot, project)
    return bool(speaker and (speaker.get("voice") or {}).get("path"))


def _speaks_line_aloud(shot: dict, project: dict, model: str) -> bool:
    """True whenever this render asks H3 to actually voice the dialogue
    aloud itself -- cloned from a reference clip when one is available (see
    ``_clones_voice``), or in a voice H3 judges fits the character and scene
    when it is not -- as opposed to staying silent for a separate recording
    to be dubbed in afterwards.

    Scoped to an explicit "native" choice, not the legacy "auto" value:
    "auto" keeps its long-standing behaviour (a cast voice clone makes it
    Ref2VA-native via ``_clones_voice``; otherwise it falls to a synthesised
    recording), since "auto" was never a promise to speak aloud the way an
    explicit choice is.
    """
    return (
        model == "ref2va"
        and shot.get("dialogueSource") == "native"
        and bool((shot.get("dialogue") or "").strip())
    )


def _dialogue_visual_cue(
    shot: dict, project: dict, clones_voice: bool = False, speaks_aloud: bool = False
) -> str:
    line = " ".join((shot.get("dialogue") or "").split())
    if not line:
        return ""
    speaker = _speaker_name(shot, project)
    # The delivery is not given here: it goes last (see _voice_direction),
    # after everything that mentions the reference clip, so the clip's own
    # tone cannot have the final word on how the line is said.
    if clones_voice:
        return (
            f"{speaker} speaks aloud, with the voice identity of the reference "
            f"clip, saying exactly: \"{line}\""
        )
    if speaks_aloud:
        return (
            f"{speaker} speaks the line aloud, in a voice that fits the "
            f"character and scene, saying exactly: \"{line}\""
        )
    return (
        f"{speaker} speaks the line with natural jaw and lip movement: "
        f"\"{line}\""
    )


def _speaker_name(shot: dict, project: dict) -> str:
    speaker = speaker_for(shot, project)
    if speaker and (speaker.get("name") or "").strip():
        return speaker["name"].strip()
    return "The visible character"


def _sentence(text: str) -> str:
    """End a fragment so the pieces do not run together when joined.

    Without this, "Kira: a wiry pilot" followed by "Kira leans out" reads as
    one run-on clause, which is worse conditioning than two clear ones.
    """
    text = text.strip()
    if text[-1:] in ".!?;:,":
        return text
    if len(text) >= 2 and text[-1] in "\"”'" and text[-2] in ".!?;:,":
        return text
    return text + "."


def _character_description(name: str, desc: str) -> str:
    """Name a cast description once, even if an AI proposal included it."""
    name = (name or "").strip()
    desc = (desc or "").strip()
    if not desc:
        return ""
    if name and desc.lower().startswith(name.lower() + ":"):
        return desc
    return f"{name}: {desc}" if name else desc


def _shot_characters(shot: dict, project: dict) -> list[dict]:
    """The cast members this shot uses, in the board's cast order."""
    wanted = set(shot.get("characterIds") or [])
    if not wanted:
        return []
    return [c for c in (project.get("characters") or []) if c.get("id") in wanted]


def _ref_source(ref: Any, paths: ShotPaths) -> str | None:
    """Absolute path a load-image stage can open.

    Stored reference paths are relative to the data directory, which keeps a
    board portable. They are made absolute here rather than left relative,
    because the data directory is not necessarily under the workspace vpipe
    runs in.
    """
    if not ref:
        return None
    if isinstance(ref, str):
        rel = ref
    elif ref.get("kind") == "chain":
        rel = ref.get("resolved") or ""
    else:
        rel = ref.get("path") or ref.get("resolved") or ""
    if not rel:
        return None
    return rel if Path(rel).is_absolute() else paths.pipe_path(rel)


def _sketchify_ref(src: str, sketch_dir: Path) -> str:
    """An edge-detected, line-art copy of a reference image, for sketch mode.

    A style word in the prompt is a nudge; what a reference image shows is
    close to a mandate — Ref2VA's whole job is reproducing it (see
    SKETCH_STYLE_PREFIX). So handing it a photo and asking in text for a
    sketch fights the mechanism; handing it an actual line drawing does not.

    A blur before edge-detection is what keeps this looking like loose
    pencil strokes rather than a speckle of every JPEG artefact — verified
    by hand against these boards' own reference photos.

    edgedetect's raw output is thin, antialiased hairlines — barely visible
    once handed to the model as a reference, and easy for it to read as
    faint scratches rather than heavy contour lines. One dilation pass
    thickens them; a hard luma threshold afterwards then pushes every
    partially-antialiased edge pixel to fully black or fully white, instead
    of leaving a soft gray line the model can just as easily ignore.
    Verified by hand against these boards' own reference photos: bolder and
    solid-black without turning into a blobby mess (two dilation passes was
    tried and rejected — it starts fusing separate nearby lines together).

    Best-effort: falls back to the original photo if ffmpeg is missing or
    the pass fails, since a photoreal reference still beats no reference.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not Path(src).exists():
        return src
    sketch_dir.mkdir(parents=True, exist_ok=True)
    out = sketch_dir / f"{Path(src).stem}.png"
    cmd = [
        ffmpeg, "-y", "-i", src,
        "-vf", "gblur=sigma=1.8,format=gray,edgedetect=mode=wires:high=0.35:low=0.12,"
               "dilation,lutyuv=y='if(gt(val,20),255,0)',negate",
        "-frames:v", "1", str(out),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30)
        return str(out)
    except Exception:  # noqa: BLE001 - a photo reference is a fine fallback
        return src


_MODEL_GEOMETRY = {
    "ref2va": (H3_FRAME_RULE, H3_SIZE_ALIGN),
    "fl2va": (H3_FRAME_RULE, H3_SIZE_ALIGN),
    "wan-i2v": (WAN_FRAME_RULE, WAN_SIZE_ALIGN),
    "ltx-2.5": (LTX_FRAME_RULE, LTX_SIZE_ALIGN),
}


def estimate_render_seconds(shot: dict, project: dict, timings=None) -> float | None:
    """Predicted wall-clock seconds to render *shot*, for a human (or the
    Storyboard AD assistant) asking "how long will this take".

    Only ever from *timings* -- this machine's own measured renders (see
    render_timings.py) -- at the geometry prepare() would actually run:
    snapped frame count and size, draft and sketch applied. None when no
    render of that model has been timed here yet, for a still, or when the
    shot's reference setup is invalid.
    """
    if timings is None:
        return None
    try:
        model, _ = _effective_video_model(shot, project)
    except ValueError:
        return None
    if model not in _MODEL_GEOMETRY:
        return None
    rule, align = _MODEL_GEOMETRY[model]
    defaults = project.get("defaults") or {}
    w, h = _wh(defaults.get("resolution") or shot.get("resolution") or "960x544")
    # The same fallbacks prepare() uses, so an estimate is looked up at the
    # geometry the render would record.
    frames = rule.snap(int(shot.get("frames") or rule.minimum))
    steps = int(shot.get("steps") or 8)
    if defaults.get("draft"):
        w, h, _ = _draft_geometry(w, h, steps, align)
        if defaults.get("sketch"):
            frames = rule.minimum
    return timings.estimate(model=model, width=_align_up(w, align),
                            height=_align_up(h, align), frames=frames, steps=steps)


def _overall(phase_pct: dict[str, float]) -> float:
    """Blend per-phase percentages into one overall number.

    Phases run in order, so reaching a later one means every earlier one is
    done — that is what keeps the bar from jumping backwards when vpipe moves
    from 'denoise' to 'vae decode' and restarts its own count at 0%.

    Only phases this run *actually has* are counted. Not every pipeline has
    every phase: a plain text-to-video run never encodes references, so
    crediting that phase's weight would start the bar at 10% before any work
    had happened. The weights are renormalised over the phases in play.
    """
    if not phase_pct:
        return 0.0

    seen = [p for p in PHASE_ORDER if p in phase_pct]
    if not seen:
        # a phase we do not model (e.g. 'quantize') — report it directly
        return round(min(99.0, max(phase_pct.values())), 1)

    furthest = max(PHASE_ORDER.index(p) for p in seen)
    # phases that count: those we have seen, plus any still to come
    counted = [
        p for i, p in enumerate(PHASE_ORDER) if p in phase_pct or i > furthest
    ]
    denom = sum(PHASE_WEIGHTS.get(p, 0.0) for p in counted) or 1.0

    total = 0.0
    for i, phase in enumerate(PHASE_ORDER):
        if phase not in counted:
            continue
        weight = PHASE_WEIGHTS.get(phase, 0.0)
        if i < furthest:
            total += weight                                   # finished
        elif i == furthest:
            total += weight * phase_pct[phase] / 100.0        # in progress
    return round(min(99.0, total / denom * 100.0), 1)


def _denoise_eta_seconds(
    denoise_started_at: float, denoise_pct: float, now: float
) -> float | None:
    """Project remaining wall-clock seconds from the pace of denoise itself.

    Denoise is ~75% of a render (see PHASE_WEIGHTS) and ticks its percent at
    a steady cadence, so its own average seconds-per-percent so far predicts
    the rest of the render far better than the blended overall percentage —
    that blend is skewed by the other phases' very different per-percent
    cost (encoding references, before denoise even starts, and vae decode,
    after). None until denoise has reported enough progress to extrapolate
    from.
    """
    if denoise_pct <= 0:
        return None
    seconds_per_pct = (now - denoise_started_at) / denoise_pct
    remaining_denoise = seconds_per_pct * (100.0 - denoise_pct)
    # Phases after denoise scale with the same frame/resolution geometry, so
    # assume they keep the same ratio to denoise that PHASE_WEIGHTS gives them.
    after_denoise_weight = sum(
        w for p, w in PHASE_WEIGHTS.items()
        if p in PHASE_ORDER and PHASE_ORDER.index(p) > PHASE_ORDER.index("denoise")
    )
    remaining_after = remaining_denoise * (after_denoise_weight / PHASE_WEIGHTS["denoise"])
    return max(0.0, remaining_denoise + remaining_after)
