#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIBS_DIR="$ROOT_DIR/android/app/libs"
MODELS_DIR="$ROOT_DIR/android/app/src/main/assets/models"
MOONSHINE_DIR="$MODELS_DIR/moonshine"

mkdir -p "$LIBS_DIR" "$MODELS_DIR" "$MOONSHINE_DIR"

AAR_PATH="$LIBS_DIR/sherpa-onnx-2.0.3.aar"
if [ ! -s "$AAR_PATH" ]; then
  echo "Downloading sherpa-onnx-2.0.3.aar..."
  curl -fL --retry 4 --retry-delay 2 -o "$AAR_PATH" \
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/v2.0.3/sherpa-onnx-2.0.3.aar"
fi

VAD_PATH="$MODELS_DIR/silero_vad_v5.onnx"
if [ ! -s "$VAD_PATH" ]; then
  echo "Downloading silero_vad_v5.onnx..."
  curl -fL --retry 4 --retry-delay 2 -o "$VAD_PATH" \
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad_v5.onnx"
fi

if [ ! -s "$MOONSHINE_DIR/encoder_model.ort" ] || [ ! -s "$MOONSHINE_DIR/decoder_model_merged.ort" ] || [ ! -s "$MOONSHINE_DIR/tokens.txt" ]; then
  echo "Downloading sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27..."
  TMP_ARCHIVE="$(mktemp -u /tmp/moonshine.XXXXXX.tar.bz2)"
  TMP_EXTRACT="$(mktemp -d /tmp/moonshine.XXXXXX)"
  trap 'rm -rf "$TMP_ARCHIVE" "$TMP_EXTRACT"' EXIT
  curl -fL --retry 4 --retry-delay 2 -o "$TMP_ARCHIVE" \
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27.tar.bz2"
  tar -xjf "$TMP_ARCHIVE" -C "$TMP_EXTRACT"
  cp "$TMP_EXTRACT/sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27/encoder_model.ort" "$MOONSHINE_DIR/"
  cp "$TMP_EXTRACT/sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27/decoder_model_merged.ort" "$MOONSHINE_DIR/"
  cp "$TMP_EXTRACT/sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27/tokens.txt" "$MOONSHINE_DIR/"
fi

echo "Android offline bundle ready:"
ls -lh "$LIBS_DIR" "$MODELS_DIR" "$MOONSHINE_DIR"
