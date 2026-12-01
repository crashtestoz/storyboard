#!/usr/bin/env bash
# Install Storyboard's AI upscaler: Real-ESRGAN x2plus on CoreML.
#
# Used by ./setup.sh, and on its own for an existing install:
#   setup/install-upscaler.sh        (or: setup/add.sh upscaler)
#
# Puts a small Python environment (coremltools, numpy; ~150 MB) in
# vendor/upscaler/.venv and the CoreML model (~33 MB) in vendor/upscaler/weights.
# Storyboard runs it through server/tools/esrgan_stream.py to upscale each
# scene of a 768p board 2x when Settings -> Frame size -> Upscale is set to AI.
#
# Safe to run again: whatever is already in place is kept.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME_DIR="$ROOT/vendor/upscaler"
VENV="$HOME_DIR/.venv"
WEIGHTS="$HOME_DIR/weights"
MODEL="RealESRGAN_x2plus_522_fp16"
# CoreML conversions of xinntao's Real-ESRGAN (BSD-3-Clause), published by
# hanxiao/real-esrgan-coreml (MIT).
MODEL_URL="https://github.com/hanxiao/real-esrgan-coreml/releases/download/v1.0.0/$MODEL.zip"
# coremltools has only a pre-release wheel for Python 3.14.
PYTHON_VERSION="3.12"

if [[ -t 1 ]]; then G=$'\033[32m'; R=$'\033[31m'; N=$'\033[0m'; else G=""; R=""; N=""; fi
ok()  { printf '    %s✓%s %s\n' "$G" "$N" "$1"; }
die() { printf '%sUpscaler setup stopped:%s %s\n' "$R" "$N" "$1" >&2; exit 1; }

if ! command -v uv >/dev/null 2>&1; then
  command -v brew >/dev/null 2>&1 || eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null)" ||
    die "Homebrew is missing — run ./setup.sh first."
  brew install uv
fi

if [[ -x "$VENV/bin/python" ]] &&
   "$VENV/bin/python" -c 'import coremltools, numpy' 2>/dev/null; then
  ok "upscaler environment is already installed"
else
  # uv fetches its own Python 3.12 if this Mac does not have one.
  uv venv --quiet --python "$PYTHON_VERSION" "$VENV" || die "could not create $VENV"
  uv pip install --quiet --python "$VENV/bin/python" -r "$HOME_DIR/requirements.txt" ||
    die "could not install coremltools and numpy into $VENV"
  ok "upscaler environment in $VENV"
fi

if [[ -d "$WEIGHTS/$MODEL.mlpackage" ]]; then
  ok "upscaler model is already downloaded"
else
  mkdir -p "$WEIGHTS"
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  curl -fL --progress-bar "$MODEL_URL" -o "$TMP/$MODEL.zip" || die "could not download $MODEL_URL"
  ditto -x -k "$TMP/$MODEL.zip" "$TMP/unzipped" || die "could not unpack $MODEL.zip"
  [[ -d "$TMP/unzipped/$MODEL.mlpackage" ]] || die "$MODEL.zip did not contain $MODEL.mlpackage"
  mv "$TMP/unzipped/$MODEL.mlpackage" "$WEIGHTS/"
  ok "upscaler model in $WEIGHTS"
fi

"$VENV/bin/python" - "$WEIGHTS/$MODEL.mlpackage" <<'PY' || die "the upscaler model did not load"
import sys
import coremltools as ct
ct.models.MLModel(sys.argv[1], compute_units=ct.ComputeUnit.CPU_AND_GPU)
PY
ok "the AI upscaler is ready"
