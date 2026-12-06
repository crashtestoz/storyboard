#!/usr/bin/env bash
# Install SeedVR2, the AI video upscaler (ByteDance Seed, Apache-2.0), for
# Settings -> Frame size -> Upscale -> "AI video upscale (SeedVR2)".
#
#   setup/install-seedvr2.sh        (or: setup/add.sh seedvr2)
#
# Puts numz/ComfyUI-SeedVR2_VideoUpscaler's command-line runner in
# vendor/seedvr2/repo, a Python environment with PyTorch in vendor/seedvr2/.venv
# (~1.5 GB) and the 3B model in fp16 with its VAE in vendor/seedvr2/models
# (~7.3 GB). Storyboard runs it through server/upscale.py, one scene at a time.
#
# Weights already downloaded elsewhere (the same two files from
# huggingface.co/numz/SeedVR2_comfyUI) can be linked instead of downloaded:
#   SEEDVR2_WEIGHTS=/path/to/folder setup/install-seedvr2.sh
#
# Needs an Apple Silicon Mac with a lot of memory: a 5-second clip at 2K uses
# about 115 GB at its peak. Safe to run again: whatever is in place is kept.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME_DIR="$ROOT/vendor/seedvr2"
VENV="$HOME_DIR/.venv"
REPO="$HOME_DIR/repo"
MODELS="$HOME_DIR/models/SEEDVR2"
REPO_URL="https://github.com/numz/ComfyUI-SeedVR2_VideoUpscaler.git"
REPO_COMMIT="f7362118d67db1045f4374428a0f5c814c7d0b7a"
HF_REPO="numz/SeedVR2_comfyUI"
FILES=(seedvr2_ema_3b_fp16.safetensors ema_vae_fp16.safetensors)
PYTHON_VERSION="3.12"

if [[ -t 1 ]]; then G=$'\033[32m'; R=$'\033[31m'; N=$'\033[0m'; else G=""; R=""; N=""; fi
ok()  { printf '    %s✓%s %s\n' "$G" "$N" "$1"; }
die() { printf '%sSeedVR2 setup stopped:%s %s\n' "$R" "$N" "$1" >&2; exit 1; }

[[ "$(uname -m)" == "arm64" ]] || die "SeedVR2 here needs an Apple Silicon Mac."
if ! command -v uv >/dev/null 2>&1; then
  command -v brew >/dev/null 2>&1 || eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null)" ||
    die "Homebrew is missing — run ./setup.sh first."
  brew install uv
fi
command -v git >/dev/null 2>&1 || die "git is missing (xcode-select --install)."

if [[ -d "$REPO/.git" ]] && [[ "$(git -C "$REPO" rev-parse HEAD)" == "$REPO_COMMIT" ]]; then
  ok "SeedVR2 runner is already in place"
else
  rm -rf "$REPO"
  git clone --quiet "$REPO_URL" "$REPO" || die "could not clone $REPO_URL"
  git -C "$REPO" checkout --quiet "$REPO_COMMIT" || die "could not check out $REPO_COMMIT"
  ok "SeedVR2 runner in $REPO"
fi

if [[ -x "$VENV/bin/python" ]] &&
   "$VENV/bin/python" -c 'import torch, diffusers, omegaconf, rotary_embedding_torch' 2>/dev/null; then
  ok "SeedVR2 environment is already installed"
else
  uv venv --quiet --python "$PYTHON_VERSION" "$VENV" || die "could not create $VENV"
  uv pip install --quiet --python "$VENV/bin/python" -r "$HOME_DIR/requirements.txt" ||
    die "could not install PyTorch and SeedVR2's packages into $VENV"
  ok "SeedVR2 environment in $VENV"
fi

mkdir -p "$MODELS"
for f in "${FILES[@]}"; do
  if [[ -s "$MODELS/$f" ]]; then
    ok "$f is already in place"
  elif [[ -n "${SEEDVR2_WEIGHTS:-}" && -e "$SEEDVR2_WEIGHTS/$f" ]]; then
    src="$(cd "$(dirname "$SEEDVR2_WEIGHTS/$f")" && pwd -P)/$(basename "$SEEDVR2_WEIGHTS/$f")"
    src="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$src")"
    ln -f "$src" "$MODELS/$f" 2>/dev/null || cp "$src" "$MODELS/$f"
    ok "$f linked from $SEEDVR2_WEIGHTS"
  else
    "$VENV/bin/python" - "$HF_REPO" "$f" "$MODELS" <<'PY' || die "could not download $f from huggingface.co/$HF_REPO"
import sys
from huggingface_hub import hf_hub_download
hf_hub_download(sys.argv[1], sys.argv[2], local_dir=sys.argv[3])
PY
    ok "$f downloaded"
  fi
done

"$VENV/bin/python" -c 'import torch; assert torch.backends.mps.is_available(), "no MPS"' ||
  die "PyTorch cannot use this Mac's GPU (MPS)"
ok "SeedVR2 is ready"
