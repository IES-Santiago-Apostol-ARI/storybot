#!/usr/bin/env bash
# install_whisper.sh — Reproducible setup of whisper.cpp for audio transcription
# Target: Jetson Orin Nano Super 8GB, aarch64 (also fine on an x86 dev machine)
#
# Builds whisper.cpp CPU-only at ~/whisper.cpp (the app runs whisper-cli with
# --no-gpu, so CUDA flags would have no effect), downloads the multilingual
# "small" model. Nothing is written to content/config.json: the app finds this
# standard location by itself (app/services/transcriber.py), so the install
# survives an OTA update's `git reset --hard`.
#
# Usage:
#   bash deploy/install_whisper.sh        (as the user that runs storybot)
# deploy/install.sh calls it as the install user. Needs no root; ffmpeg, which
# the app uses to convert uploads to 16 kHz mono WAV, is installed by install.sh.
# Idempotent: every step is skipped when its result is already in place.
set -euo pipefail

WHISPER_DIR="$HOME/whisper.cpp"
WHISPER_BIN="$WHISPER_DIR/build/bin/whisper-cli"
WHISPER_MODEL_NAME="small"
WHISPER_MODEL="$WHISPER_DIR/models/ggml-$WHISPER_MODEL_NAME.bin"

# ── Step 1: Source ──────────────────────────────────────────────────────────
echo ""
echo "Step 1: whisper.cpp source"
# "Already built" = the binary exists and its --help mentions --model.
whisper_bin_works() {
  [[ -x "$WHISPER_BIN" ]] || return 1
  local help
  help="$("$WHISPER_BIN" --help 2>&1 || true)"
  [[ "$help" == *--model* ]]
}
# Clone into $WHISPER_DIR.tmp and move into place. A .tmp left behind by an
# interrupted run would make git clone fail forever (the destination exists
# and is not empty), so it is removed first.
clone_fresh() {
  rm -rf "$WHISPER_DIR.tmp"
  git clone --depth 1 https://github.com/ggml-org/whisper.cpp.git "$WHISPER_DIR.tmp"
  mv "$WHISPER_DIR.tmp" "$WHISPER_DIR"
}
move_aside_broken() {
  rm -rf "$WHISPER_DIR.broken"
  mv "$WHISPER_DIR" "$WHISPER_DIR.broken"
}
if [[ -d "$WHISPER_DIR/.git" ]]; then
  # A clone whose git metadata is broken (e.g. an interrupted clone) makes
  # every later step fail: move it aside and clone again — but only when the
  # built binary does not work either.
  if ! git -C "$WHISPER_DIR" rev-parse --verify 'HEAD^{commit}' &>/dev/null \
     && ! whisper_bin_works; then
    echo "  ⚠  $WHISPER_DIR is a broken clone — moving it aside and re-cloning."
    move_aside_broken
    clone_fresh
  else
    echo "  ↷ $WHISPER_DIR exists."
  fi
elif [[ -d "$WHISPER_DIR" ]]; then
  # Exists without .git: a plain mv would put the fresh clone INSIDE it.
  echo "  ⚠  $WHISPER_DIR exists without .git — moving it aside and re-cloning."
  move_aside_broken
  clone_fresh
else
  clone_fresh
  echo "  ✓ Cloned whisper.cpp."
fi

# ── Step 2: Build (CPU only) ────────────────────────────────────────────────
echo ""
echo "Step 2: Build whisper-cli"
if whisper_bin_works; then
  echo "  ↷ $WHISPER_BIN exists."
else
  if [[ -x "$WHISPER_BIN" ]]; then
    # A binary that does not run (interrupted build) is deleted and rebuilt.
    echo "  ⚠  $WHISPER_BIN does not work — removing it and rebuilding."
    rm -f "$WHISPER_BIN"
  fi
  cmake -B "$WHISPER_DIR/build" -S "$WHISPER_DIR" -DCMAKE_BUILD_TYPE=Release
  cmake --build "$WHISPER_DIR/build" --config Release -j"$(nproc)"
  echo "  ✓ Build complete."
fi

# ── Step 3: Model ───────────────────────────────────────────────────────────
echo ""
echo "Step 3: Download the '$WHISPER_MODEL_NAME' model (~466 MB)"
# Minimum size of the real "small" model: 487601967 bytes. A 400 MB cutoff
# accepted half-downloaded files as good.
MODEL_SIZE=$(stat -c%s "$WHISPER_MODEL" 2>/dev/null || echo 0)
if [[ "$MODEL_SIZE" -gt 487000000 ]]; then
  echo "  ↷ $WHISPER_MODEL exists ($((MODEL_SIZE / 1024 / 1024)) MB)."
else
  # A partial file from an interrupted download would be mistaken for the model.
  rm -f "$WHISPER_MODEL"
  bash "$WHISPER_DIR/models/download-ggml-model.sh" "$WHISPER_MODEL_NAME"
  echo "  ✓ Model downloaded."
fi

# ── Verify ──────────────────────────────────────────────────────────────────
echo ""
if command -v ffmpeg &>/dev/null; then
  echo "  ✓ ffmpeg found."
else
  echo "  ⚠  ffmpeg not found — transcription stays off until: sudo apt install ffmpeg"
fi
"$WHISPER_BIN" --help >/dev/null 2>&1 && echo "  ✓ whisper-cli runs."

echo ""
echo "✓  whisper.cpp setup complete."
