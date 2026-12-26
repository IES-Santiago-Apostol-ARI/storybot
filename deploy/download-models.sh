#!/bin/bash
#
# Download Piper TTS models for StoryBot
#
# This script downloads the Spanish voice model for text-to-speech.
# The model files are approximately 77MB total.
#
# Idempotent: each file is checked on its own and only the missing or invalid
# one is downloaded. Downloads go to <dest>.part and are moved into place only
# after validation, so an HTTP error or a cut transfer never leaves a final
# file behind.
#
set -e

MODELS_DIR="${1:-${HOME}/.local/share/piper}"
mkdir -p "$MODELS_DIR"

# Spanish voice (es_ES-sharvard-medium)
VOICE="es_ES-sharvard-medium"
BASE_URL="https://huggingface.co/rhasspy/piper-voices/resolve/main/es/es_ES/sharvard/medium"

# Minimum size of the .onnx model (real file: 76733615 bytes). Overridable for
# tests.
MIN_ONNX_BYTES="${MIN_ONNX_BYTES:-76700000}"

echo "================================================"
echo "StoryBot Piper TTS Model Download"
echo "================================================"
echo "Voice: $VOICE"
echo "Target directory: $MODELS_DIR"
echo ""

# A .onnx is valid when it is at least MIN_ONNX_BYTES big.
onnx_valid() {
    local f="$1"
    [ -f "$f" ] || return 1
    local size
    size="$(stat -c%s "$f" 2>/dev/null || echo 0)"
    [ "$size" -ge "$MIN_ONNX_BYTES" ]
}

# A .onnx.json is valid when python3 can parse it as JSON (output discarded).
json_valid() {
    local f="$1"
    [ -f "$f" ] || return 1
    python3 -m json.tool "$f" > /dev/null 2>&1
}

# fetch_file <url> <dest> <validator>: download to <dest>.part, validate, and
# only then move into place. A failed or invalid download leaves no final file.
fetch_file() {
    local url="$1" dest="$2" validator="$3"
    echo "Downloading $(basename "$dest")..."
    if ! curl -fL -o "$dest.part" "$url"; then
        rm -f "$dest.part"
        echo "ERROR: download of $(basename "$dest") failed (HTTP error or cut transfer)." >&2
        return 1
    fi
    if ! "$validator" "$dest.part"; then
        rm -f "$dest.part"
        echo "ERROR: downloaded $(basename "$dest") is not valid — discarded." >&2
        return 1
    fi
    mv "$dest.part" "$dest"
}

# Check each file separately and download only the missing or invalid one.
if onnx_valid "$MODELS_DIR/$VOICE.onnx"; then
    echo "Model file already valid: $VOICE.onnx"
else
    fetch_file "$BASE_URL/$VOICE.onnx" "$MODELS_DIR/$VOICE.onnx" onnx_valid
fi

if json_valid "$MODELS_DIR/$VOICE.onnx.json"; then
    echo "Model file already valid: $VOICE.onnx.json"
else
    fetch_file "$BASE_URL/$VOICE.onnx.json" "$MODELS_DIR/$VOICE.onnx.json" json_valid
fi

echo ""
echo "================================================"
echo "Download complete!"
echo "================================================"
echo ""
echo "Files in place:"
ls -lh "$MODELS_DIR/$VOICE".*
echo ""
echo "Model location: $MODELS_DIR"
echo "Voice name: $VOICE"
echo ""
echo "To use this model in StoryBot:"
echo "  1. Ensure the model path is configured in app/config.py"
echo "  2. The TTS service will load it at startup"
echo ""
