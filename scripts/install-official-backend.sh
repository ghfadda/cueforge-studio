#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${STUDIO_PYTHON:-python3}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --python) PYTHON_BIN="$2"; shift 2 ;;
    -h|--help) echo "Usage: $0 [--python /path/to/comfy/python]"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

"$PYTHON_BIN" -c 'import torch, torchaudio; assert torch.cuda.is_available(), "CUDA torch is required"'

# Do not let stable-audio-tools replace a working CUDA / ComfyUI Torch build.
export PIP_REQUIRE_HASHES=0
"$PYTHON_BIN" -m pip install --no-cache-dir --no-deps "stable-audio-tools==0.0.20"
"$PYTHON_BIN" -m pip install --no-cache-dir \
  "numpy<2" soundfile einops Pillow pytorch_lightning alias-free-torch dill \
  einops-exts huggingface_hub "importlib-resources==5.12.0" nnAudio \
  "PyWavelets==1.4.1" safetensors scipy "sentencepiece==0.1.99" soxr \
  torchsde tqdm transformers v-diffusion-pytorch "vector-quantize-pytorch==1.14.41"

"$PYTHON_BIN" -c 'import torch; from stable_audio_tools import create_model_from_config; print("official backend dependencies ready", torch.__version__, torch.cuda.is_available())'
echo "Next: accept the model licenses, then run scripts/download-official-models.sh."
