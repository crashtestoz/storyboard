"""Board settings the AD may change: the Settings dialog, Settings ->
Soundtrack, the final cut's title and upscale.

The AD writes plain names (``draft``, ``lipSync``, ``titleText``); each one is
checked here and turned into the place on the board the page's own control
writes, so the browser applies it by path and nothing reaches the board that
the control itself could not have put there. Choices that depend on this
machine (which soundtrack engine, voice engine or language model, which audio
file) stay with the user, and so does locking a scene.
"""

from __future__ import annotations

import copy
import math
from typing import Any

from .backends.vpipe_backend import ALL_RESOLUTIONS
from .store import stale_reason
from .upscale import RAW_BLEND_DEFAULT

#: The video engines the page offers (js/app.js effectiveShotModel).
VIDEO_ENGINES = ("ref2va", "krea2-still", "wan-i2v", "ltx-2.5")
#: The page's defaults for a setting that was never set (SOUNDTRACK_DEFAULTS,
#: the title and upscale panels, server/store.py default_board).
DEFAULTS = {
    "duck": True, "duckDb": 12, "duckAttack": 0.15, "duckRelease": 0.5,
    "musicReferenceStrength": 0.5, "soundtrackVolume": 0.15, "titlePosition": "bottom",
    "upscale": "off", "upscaleRawBlend": RAW_BLEND_DEFAULT,
    "soundscapeInShots": True, "stillsSize": "small", "stillsStyle": "global",
}

# name: (path on the board, kind, check)
#   kind "bool"; "enum" with the allowed values; "number" with (low, high);
#   "int" with (low, high); "text" with the longest length; "resolution".
SETTINGS: dict[str, tuple[str, str, Any]] = {
    "resolution": ("defaults.resolution", "resolution", None),
    "videoEngine": ("defaults.model", "enum", VIDEO_ENGINES),
    "steps": ("defaults.steps", "int", (1, 60)),
    "draft": ("defaults.draft", "bool", None),
    "stillsSize": ("defaults.stillsSize", "enum", ("small", "large")),
    "stillsStyle": ("defaults.stillsStyle", "enum", ("global", "colored-pencil", "pencil")),
    "soundscapeInShots": ("soundscapeInShots", "bool", None),
    "soundtrack": ("soundtrack.enabled", "bool", None),
    "soundtrackSource": ("soundtrack.source", "enum", ("generate", "upload")),
    "musicPrompt": ("soundtrack.prompt", "text", 2000),
    "musicSeed": ("soundtrack.seed", "int", (1, 2147483646)),
    "musicReferenceStrength": ("soundtrack.referenceStrength", "number", (0.0, 1.0)),
    "lipSync": ("soundtrack.lipSync", "bool", None),
    "soundtrackVolume": ("assembly.backgroundVolume", "number", (0.0, 2.0)),
    "duck": ("soundtrack.duck", "bool", None),
    "duckDb": ("soundtrack.duckDb", "number", (0.0, 30.0)),
    "duckAttack": ("soundtrack.duckAttack", "number", (0.0, 2.0)),
    "duckRelease": ("soundtrack.duckRelease", "number", (0.0, 5.0)),
    "noMusicInShots": ("soundtrack.noMusicInShots", "bool", None),
    "title": ("assembly.textOverlay.enabled", "bool", None),
    "titleText": ("assembly.textOverlay.text", "text", 80),
    "titleGold": ("assembly.textOverlay.highlight", "text", 80),
    "titlePosition": ("assembly.textOverlay.position", "enum", ("bottom", "top")),
    "export1080": ("assembly.upscale1080", "bool", None),
    "upscale": ("assembly.upscale.target", "enum", ("off", "1080", "1440", "2160")),
    "upscaleMethod": ("assembly.upscale.method", "enum", ("ai", "seedvr2", "resize")),
    # Percent of each scene's own render mixed back into its SeedVR2 clip
    # (server/upscale.py rawBlend): "Mix in the raw render".
    "upscaleRawBlend": ("assembly.upscale.rawBlend", "int", (0, 100)),
}
#: Shown to the AD in the board's "format" entry already.
IN_FORMAT = {"resolution", "videoEngine", "steps", "draft"}


def get_path(board: dict[str, Any], path: str) -> Any:
    node: Any = board
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def set_path(board: dict[str, Any], path: str, value: Any) -> None:
    *parents, last = path.split(".")
    node = board
    for part in parents:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[last] = value


def current(board: dict[str, Any]) -> dict[str, Any]:
    """Every setting's value as the page shows it, for the AD's context."""
    out = {}
    for name, (path, _, _) in SETTINGS.items():
        if name in IN_FORMAT:
            continue
        value = get_path(board, path)
        if value is None:
            value = DEFAULTS.get(name)
        if value is None or value == "":
            continue
        out[name] = value
    return out


def _check(name: str, value: Any) -> tuple[bool, Any]:
    _, kind, rule = SETTINGS[name]
    if kind == "bool":
        return type(value) is bool, value
    if kind == "enum":
        value = str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) else value
        return value in rule, value
    if kind == "resolution":
        return isinstance(value, str) and value in ALL_RESOLUTIONS, value
    if kind == "text":
        return isinstance(value, str) and len(value) <= rule, value.strip() if isinstance(value, str) else value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return False, value
    low, high = rule
    if kind == "int":
        return float(value).is_integer() and low <= value <= high, int(value)
    return low <= value <= high, round(float(value), 3)


def _short_edge(resolution: Any) -> int:
    try:
        return min(int(n) for n in str(resolution).split("x"))
    except ValueError:
        return 0


def clean(raw: Any, board: dict[str, Any], notes: list[str] | None = None) -> dict[str, Any] | None:
    """A checked ``update_settings`` action, or None when nothing in it can
    be applied. Each value the page could not have set is left out with a
    note saying why."""
    settings = raw.get("settings") if isinstance(raw, dict) else None
    if not isinstance(settings, dict):
        return None
    say = notes.append if notes is not None else (lambda _: None)
    kept: dict[str, Any] = {}
    for name, value in settings.items():
        if name not in SETTINGS:
            say(f"The setting {name} was left out: it is not one the AD can change.")
            continue
        ok, value = _check(name, value)
        if not ok:
            say(f"The setting {name} was left out: {value!r} is not a value it takes.")
            continue
        kept[name] = value

    resolution = kept.get("resolution", get_path(board, "defaults.resolution"))
    target = kept.get("upscale")
    if target not in (None, "off") and _short_edge(resolution) < 768:
        kept.pop("upscale")
        say(f"Upscaling was left out: it needs the 768p frame size or larger, and this board is {resolution}.")
    method = kept.get("upscaleMethod", get_path(board, "assembly.upscale.method"))
    if method == "seedvr2" and kept.get("upscale") == "2160":
        kept["upscale"] = "1440"
        say("SeedVR2 upscales to 2K at most, so the upscale was set to 2K (1440p) instead of 4K.")
    if "upscaleRawBlend" in kept and method not in (None, "seedvr2"):
        say("Mixing in the raw render only takes effect with the SeedVR2 upscale method; "
            f"this board uses {method}, so the amount is kept for when it uses SeedVR2.")
    if kept.get("export1080") and _short_edge(resolution) >= 768:
        kept.pop("export1080")
        say("Exporting at 1080p was left out: on a 768p board use the upscale setting instead.")

    if not kept:
        return None
    paths = {SETTINGS[name][0]: value for name, value in kept.items()}
    action = {"tool": "update_settings", "settings": kept, "set": paths}
    outdated = outdates(board, paths)
    if outdated:
        action["outdates"] = outdated
        say(f"Applying these settings makes {len(outdated)} rendered "
            f"scene{'s' if len(outdated) != 1 else ''} out of date: "
            f"{_numbers(outdated)} would render again.")
    return action


def apply(board: dict[str, Any], paths: dict[str, Any]) -> dict[str, Any]:
    """A copy of *board* with the settings applied, as the page applies them."""
    after = copy.deepcopy(board)
    for path, value in paths.items():
        set_path(after, path, value)
    return after


def outdates(board: dict[str, Any], paths: dict[str, Any]) -> list[int]:
    """Scene numbers rendered and current now that the settings would make
    out of date (stale_reason, the check the page's stale marks come from)."""
    after = apply(board, paths)
    out = []
    for n, (before, later) in enumerate(zip(board.get("shots") or [], after.get("shots") or []), 1):
        if not before.get("outputs") or before.get("locked"):
            continue
        if not stale_reason(before, board) and stale_reason(later, after):
            out.append(n)
    return out


def _numbers(numbers: list[int]) -> str:
    if len(numbers) > 6:
        return f"scenes {', '.join(map(str, numbers[:5]))} and {len(numbers) - 5} more"
    if len(numbers) == 1:
        return f"scene {numbers[0]}"
    return "scenes " + ", ".join(map(str, numbers[:-1])) + f" and {numbers[-1]}"
