#!/usr/bin/env bash
# Install Storyboard's song listener: Demucs, which splits a soundtrack into
# vocals, drums, bass, guitar, piano and the rest.
#
#   setup/install-listener.sh        (or: setup/add.sh listener)
#
# Puts a Python environment (PyTorch, Demucs; ~420 MB) in
# vendor/listener/.venv and the Demucs model (~52 MB) in vendor/listener/models.
# The Storyboard AD runs it through server/tools/listen_song.py when it is
# asked where an instrument plays, so a close-up can go on its sound
# (server/listen.py).
#
# Safe to run again: whatever is already in place is kept.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME_DIR="$ROOT/vendor/listener"
VENV="$HOME_DIR/.venv"
MODELS="$HOME_DIR/models"
# Demucs 4.0.1 and the PyTorch it is pinned to have wheels for 3.12.
PYTHON_VERSION="3.12"

if [[ -t 1 ]]; then G=$'\033[32m'; R=$'\033[31m'; N=$'\033[0m'; else G=""; R=""; N=""; fi
ok()  { printf '    %s✓%s %s\n' "$G" "$N" "$1"; }
die() { printf '%sListener setup stopped:%s %s\n' "$R" "$N" "$1" >&2; exit 1; }

if ! command -v uv >/dev/null 2>&1; then
  command -v brew >/dev/null 2>&1 || eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null)" ||
    die "Homebrew is missing — run ./setup.sh first."
  brew install uv
fi
command -v ffmpeg >/dev/null 2>&1 || die "ffmpeg is missing — run ./setup.sh first."

if [[ -x "$VENV/bin/python" ]] &&
   "$VENV/bin/python" -c 'import demucs, torch, numpy' 2>/dev/null; then
  ok "listener environment is already installed"
else
  # uv fetches its own Python 3.12 if this Mac does not have one.
  uv venv --quiet --python "$PYTHON_VERSION" "$VENV" || die "could not create $VENV"
  uv pip install --quiet --python "$VENV/bin/python" -r "$HOME_DIR/requirements.txt" ||
    die "could not install Demucs and PyTorch into $VENV"
  ok "listener environment in $VENV"
fi

# Demucs downloads its model the first time it is asked for it; do that now,
# so the first listen in the app is not also a download.
mkdir -p "$MODELS"
TORCH_HOME="$MODELS" "$VENV/bin/python" -c '
import warnings; warnings.filterwarnings("ignore")
from demucs.pretrained import get_model
get_model("htdemucs_6s")' >/dev/null 2>&1 || die "could not download the Demucs model"
ok "Demucs model in $MODELS"
