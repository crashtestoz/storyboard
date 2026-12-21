"""Assembly filter plugins defined as JSON recipes for FFmpeg."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Any

BUILTINS = Path(__file__).with_name("video_filter_plugins")
USER_DIRECTORY = "_video_filters"
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_OPTIONS = {
    "eq": {"brightness": (-1, 1), "contrast": (0, 3), "saturation": (0, 3), "gamma": (0.1, 3)},
    "gblur": {"sigma": (0, 4)},
    "unsharp": {"luma_amount": (-2, 2)},
    "noise": {"c0s": (0, 100), "c0f": {"t", "u", "t+u", "a+t", "p+t"}},
    "film_wear": {"strength": (0, 100)},
}
_AMOUNT_OPTIONS = {("noise", "c0s"), ("film_wear", "strength")}


def _amount(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 100:
        raise ValueError("Filter amount must be a whole number from 0 to 100")
    return value


def _read(path: Path) -> dict:
    if path.stat().st_size > 16_384:
        raise ValueError("Filter recipes must be 16 KB or smaller")
    spec = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or spec.get("schema") != 1:
        raise ValueError("Filter recipes require schema 1")
    if not isinstance(spec.get("label"), str) or not 1 <= len(spec["label"].strip()) <= 80:
        raise ValueError("Filter recipes need a label between 1 and 80 characters")
    amount = spec.get("amount")
    if amount is not None:
        if not isinstance(amount, dict) or not isinstance(amount.get("label"), str) or not amount["label"].strip():
            raise ValueError("Filter amount needs a label")
        _amount(amount.get("default"))
    _chain(spec, amount["default"] if amount is not None else None)
    return spec


def _chain(spec: dict, amount: int | None) -> str:
    stages = spec.get("stages")
    if not isinstance(stages, list) or not 1 <= len(stages) <= 8:
        raise ValueError("Filter recipes need between 1 and 8 stages")
    chain = []
    for stage in stages:
        name = stage.get("filter") if isinstance(stage, dict) else None
        if not isinstance(name, str) or name not in _OPTIONS:
            raise ValueError(f"Unsupported video filter {name!r}")
        options = stage.get("options")
        if not isinstance(options, dict) or not options or options.keys() - _OPTIONS[name].keys():
            raise ValueError(f"Unsupported options for video filter {name}")
        amount_scale = stage.get("amountScale", 1)
        if type(amount_scale) not in (int, float) or not 0 <= amount_scale <= 1:
            raise ValueError("Filter amountScale must be between 0 and 1")
        amount_exponent = stage.get("amountExponent", 1)
        if type(amount_exponent) not in (int, float) or not 1 <= amount_exponent <= 4:
            raise ValueError("Filter amountExponent must be between 1 and 4")
        args = {}
        for key, value in options.items():
            rule = _OPTIONS[name][key]
            if value == "$amount":
                if amount is None or (name, key) not in _AMOUNT_OPTIONS:
                    raise ValueError("$amount can control luminance grain or film wear")
                value = round(amount * (amount / 100) ** (amount_exponent - 1) * amount_scale)
            if isinstance(rule, set):
                valid = isinstance(value, str) and value in rule
            else:
                valid = type(value) in (int, float) and rule[0] <= value <= rule[1]
                if (name, key) in _AMOUNT_OPTIONS:
                    valid = valid and type(value) is int
            if not valid:
                raise ValueError(f"Invalid value for {name}.{key}")
            args[key] = value
        if name == "film_wear":
            chain.extend(_film_wear(args["strength"]))
        else:
            chain.append(name + "=" + ":".join(f"{key}={value}" for key, value in args.items()))
    return ",".join(chain)


def _film_wear(strength: int) -> list[str]:
    """Create intermittent vertical scratches and short-lived dust at export size."""
    if not strength:
        return []
    rng = random.Random(413)
    opacity = 0.36 * (strength / 100) ** 0.48
    boxes = []
    for i, start in enumerate((0.18, 0.51, 0.55, 1.24, 1.86, 2.38, 2.97, 3.38)):
        # Keep most wear out of the centre of the frame.
        x = rng.uniform(0.09, 0.20) if i % 2 == 0 else rng.uniform(0.76, 0.91)
        y = rng.uniform(-0.035, 0.12)
        height = rng.uniform(0.78, 1.07)
        width = rng.uniform(0.00060, 0.00135)
        period = rng.uniform(3.8, 8.0)
        duration = rng.uniform(0.28, 0.85)
        colour = "black" if rng.random() < 0.25 else "white"
        alpha = opacity * rng.uniform(0.55, 1.25)
        enable = f"lt(mod(t+{period - start:.4f},{period:.4f}),{duration:.4f})"
        boxes.append(f"drawbox=x=iw*{x:.5f}:y=ih*{y:.5f}:w='clip(iw*{width:.5f},1,2)':"
                     f"h=ih*{height:.5f}:color={colour}@{alpha:.4f}:t=fill:enable='{enable}'")
    # Each shape is made from (x, y, width, height) pixel runs within a 5×5 area.
    speck_shapes = (
        ((0, 0, 1, 1),),
        ((0, 0, 2, 1),),
        ((0, 0, 1, 2), (1, 2, 1, 3)),
        ((1, 0, 1, 2), (0, 2, 1, 2), (1, 4, 1, 1)),
        ((0, 0, 3, 1), (2, 1, 2, 1), (4, 2, 1, 1)),
        ((3, 0, 2, 1), (1, 1, 3, 1), (0, 2, 2, 1)),
        ((0, 0, 1, 1), (1, 1, 2, 2), (3, 3, 1, 1)),
    )
    for _ in range(24):
        x, y = rng.uniform(0.02, 0.98), rng.uniform(0.03, 0.97)
        shape = rng.choice(speck_shapes)
        period = rng.randrange(33, 101)
        phase = rng.randrange(period)
        alpha = min(0.85, opacity * rng.uniform(2.8, 4.1))
        for dx, dy, width, height in shape:
            boxes.append(f"drawbox=x=iw*{x:.5f}+{dx}:y=ih*{y:.5f}+{dy}:w={width}:h={height}:"
                         f"color=white@{alpha:.4f}:t=fill:"
                         f"enable='lt(mod(n+{phase},{period}),2)'")
    return boxes


def catalog(data_dir: Path) -> list[dict]:
    """Return the metadata of installed recipes for the filter picker."""
    filters = {}
    for directory in (BUILTINS, data_dir / USER_DIRECTORY):
        for path in sorted(directory.glob("*.json")):
            if not _ID.fullmatch(path.stem) or path.stem in filters:
                continue
            try:
                spec = _read(path)
            except (OSError, ValueError):
                continue
            filters[path.stem] = {"id": path.stem, "label": spec["label"], "amount": spec.get("amount")}
    return list(filters.values())


def resolve(selection: Any, data_dir: Path) -> str:
    """Resolve a saved selection to a checked FFmpeg chain, or an empty string."""
    if selection is None:
        return ""
    plugin_id = selection.get("id") if isinstance(selection, dict) else None
    if not isinstance(plugin_id, str) or not _ID.fullmatch(plugin_id):
        raise ValueError("Choose a valid assembly filter")
    for directory in (BUILTINS, data_dir / USER_DIRECTORY):
        path = directory / (plugin_id + ".json")
        if path.is_file():
            try:
                spec = _read(path)
                amount = spec.get("amount")
                return _chain(spec, _amount(selection.get("amount", amount["default"])) if amount else None)
            except (OSError, ValueError) as exc:
                raise ValueError(f"Assembly filter {plugin_id}: {exc}") from exc
    raise ValueError(f"Assembly filter {plugin_id} is not installed")
