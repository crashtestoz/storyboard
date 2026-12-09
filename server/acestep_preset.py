"""ACE-Step 1.5 preset files written by the Storyboard AD (``write_acestep_preset``).

The AD supplies only what a song is about: caption, lyrics, BPM, key, time
signature, length, language and what to avoid. Everything else comes from
``TEMPLATE``, the settings of the GWEN song presets that produced the takes the
user kept (text2music, 8 turbo steps, LM "thinking" on, and LM Codes Strength
``audio_cover_strength`` 1.0: below that ACE skips lyric lines). The result
loads in ACE-Step's UI as a preset JSON.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

TEMPLATE: dict[str, Any] = {
    "task_type": "text2music",
    "instruction": "Fill the audio semantic mask based on the given conditions:",
    "reference_audio": None, "src_audio": None,
    "caption": "", "global_caption": "", "lyrics": "", "instrumental": False,
    "vocal_language": "en", "bpm": 120, "keyscale": "", "timesignature": "4", "duration": 180,
    "enable_normalization": True, "normalization_db": -1,
    "fade_in_duration": 0.0, "fade_out_duration": 0.0, "latent_shift": 0, "latent_rescale": 1,
    "inference_steps": 8, "seed": "-1", "guidance_scale": 7, "use_adg": False,
    "cfg_interval_start": 0, "cfg_interval_end": 1, "shift": 3,
    "infer_method": "ode", "sampler_mode": "euler",
    "velocity_norm_threshold": 0, "velocity_ema_factor": 0,
    "dcw_enabled": True, "dcw_mode": "double", "dcw_scaler": 0.02, "dcw_high_scaler": 0.06, "dcw_wavelet": "haar",
    "repainting_start": 0, "repainting_end": -1, "chunk_mask_mode": "auto",
    "repaint_latent_crossfade_frames": 10, "repaint_wav_crossfade_sec": 0.0,
    "repaint_mode": "balanced", "repaint_strength": 0.5, "retake_seed": None, "retake_variance": 0.0,
    "flow_edit_morph": False, "flow_edit_source_caption": "", "flow_edit_source_lyrics": "",
    "flow_edit_n_min": 0.0, "flow_edit_n_max": 1.0, "flow_edit_n_avg": 1,
    "audio_cover_strength": 1.0, "cover_noise_strength": 0,
    "thinking": True, "lm_temperature": 0.85, "lm_cfg_scale": 2, "lm_top_k": 0, "lm_top_p": 0.9,
    "lm_negative_prompt": "",
    "use_cot_metas": True, "use_cot_caption": False, "use_cot_lyrics": False, "use_cot_language": True,
    "use_constrained_decoding": True,
    "cot_bpm": None, "cot_keyscale": "", "cot_timesignature": "", "cot_duration": None,
    "cot_vocal_language": "unknown", "cot_caption": "", "cot_lyrics": "",
    "lora_loaded": False, "use_lora": False, "lora_scale": 1.0, "lora_weights_hash": "",
    "audio_format": "mp3", "mp3_bitrate": "128k", "mp3_sample_rate": 48000, "batch_size": 2,
}

#: Always appended to the LM negative prompt: what made earlier takes unusable.
QUALITY_NEGATIVE = ("Off-key or out-of-tune singing, strained high notes, wobbly held notes, "
                    "flat monotone vocal, one-note melody.")
_KEY = re.compile(r"([A-G])([#b]?)\s*(major|minor)", re.IGNORECASE)
TIME_SIGNATURES = {"2", "3", "4", "6"}
#: Seconds per sung line below which ACE starts skipping or cramming lines
#: (the kept GWEN takes ran 4.3-5.3 s a line, intro and outro included).
TIGHT_SECONDS_PER_LINE = 4.0


def clean_lyrics(text: str) -> str:
    """Lyrics as ACE reads them: plain lines and [Section] tags, no Markdown."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"(\*\*|__|\*|`)", "", line).strip()
        line = re.sub(r"^#+\s*", "", line)
        if re.fullmatch(r"-{3,}|={3,}", line):
            continue
        lines.append(line)
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return out + "\n" if out else ""


def sung_lines(lyrics: str) -> list[str]:
    return [l for l in lyrics.splitlines() if l.strip() and not l.strip().startswith("[")]


def _number(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if low <= n <= high else None


def build(fields: dict[str, Any]) -> tuple[dict[str, Any] | None, str, list[str]]:
    """(preset, one-line summary, notes for the user) from the AD's fields.

    The preset is None, with the reason in notes, when a required field is
    missing or unusable.
    """
    notes: list[str] = []
    caption = fields.get("caption")
    instrumental = fields.get("instrumental") is True
    lyrics = clean_lyrics(fields.get("lyrics")) if isinstance(fields.get("lyrics"), str) else ""
    if not isinstance(caption, str) or len(caption.strip()) < 20:
        return None, "", ["An ACE-Step preset needs a caption describing the music; none was written."]
    if not instrumental and not sung_lines(lyrics):
        return None, "", ["An ACE-Step preset needs lyrics (or instrumental: true); none were written."]
    preset = copy.deepcopy(TEMPLATE)
    preset["caption"] = " ".join(caption.split())
    preset["lyrics"] = "[Instrumental]\n" if instrumental and not lyrics else lyrics
    preset["instrumental"] = instrumental
    bpm = _number(fields.get("bpm"), 40, 240)
    if bpm is not None:
        preset["bpm"] = int(round(bpm))
    duration = _number(fields.get("duration"), 10, 600)
    if duration is not None:
        preset["duration"] = int(round(duration))
    key = _KEY.fullmatch((fields.get("keyscale") or "").strip()) if isinstance(fields.get("keyscale"), str) else None
    if key:
        preset["keyscale"] = f"{key.group(1).upper()}{key.group(2)} {key.group(3).lower()}"
    ts = str(fields.get("timesignature") or "").split("/")[0].strip()
    if ts in TIME_SIGNATURES:
        preset["timesignature"] = ts
    language = fields.get("vocalLanguage")
    if isinstance(language, str) and re.fullmatch(r"[a-z]{2}", language.strip().lower()):
        preset["vocal_language"] = language.strip().lower()
    negative = " ".join(fields["negativePrompt"].split()) if isinstance(fields.get("negativePrompt"), str) else ""
    if QUALITY_NEGATIVE not in negative:
        negative = f"{negative} {QUALITY_NEGATIVE}".strip()
    preset["lm_negative_prompt"] = negative

    lines = sung_lines(preset["lyrics"]) if not instrumental else []
    if lines:
        per_line = preset["duration"] / len(lines)
        if per_line < TIGHT_SECONDS_PER_LINE:
            notes.append(f"{len(lines)} sung lines in {preset['duration']} s is about {per_line:.1f} s a line; "
                         f"ACE-Step tends to skip or cram lines below {TIGHT_SECONDS_PER_LINE:g} s, so about "
                         f"{int(preset['duration'] // 5)} lines fit, or a longer duration.")
        if not any(l.strip().startswith("[") for l in preset["lyrics"].splitlines()):
            notes.append("The lyrics have no [Verse]/[Chorus] section tags; ACE-Step follows the song's shape better with them.")
    summary = (f"ACE-Step preset: {preset['bpm']} BPM, {preset['keyscale'] or 'key chosen by ACE'}, "
               f"{preset['timesignature']} beats a bar, {preset['duration']} s, "
               + ("instrumental" if instrumental else f"{len(lines)} sung lines"))
    return preset, summary, notes


def to_text(preset: dict[str, Any]) -> str:
    return json.dumps(preset, indent=2, ensure_ascii=False) + "\n"
