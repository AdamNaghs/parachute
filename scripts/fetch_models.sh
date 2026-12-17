#!/bin/sh
# Download the on-device models into models/ (gitignored). Safe to re-run.
set -e
cd "$(dirname "$0")/.."
mkdir -p models
base=https://github.com/k2-fsa/sherpa-onnx/releases/download
kws=sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01
if [ ! -f "models/$kws/tokens.txt" ]; then
  rm -rf models/.kws.part && mkdir models/.kws.part
  curl -fL "$base/kws-models/$kws.tar.bz2" | tar -xj -C models/.kws.part
  rm -rf "models/$kws" && mv "models/.kws.part/$kws" models/ && rm -rf models/.kws.part
fi
if [ ! -f models/silero_vad.onnx ]; then
  curl -fL -o models/silero_vad.onnx.part "$base/asr-models/silero_vad.onnx"
  mv models/silero_vad.onnx.part models/silero_vad.onnx
fi
ls models "models/$kws"
