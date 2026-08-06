#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${STUDIO_PYTHON:-python3}"
MODEL="small-sfx"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --python) PYTHON_BIN="$2"; shift 2 ;;
    medium|small-music|small-sfx) MODEL="$1"; shift ;;
    -h|--help) echo "Usage: $0 [medium|small-music|small-sfx] [--python /path/to/python]"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

HF_BIN="${HF_BIN:-$(dirname "$PYTHON_BIN")/hf}"
if [[ ! -x "$HF_BIN" ]]; then
  HF_BIN="$(command -v hf || true)"
fi
case "$MODEL" in
  medium) REPO="stabilityai/stable-audio-3-medium" ;;
  small-music) REPO="stabilityai/stable-audio-3-small-music" ;;
  small-sfx) REPO="stabilityai/stable-audio-3-small-sfx" ;;
  *) echo "Usage: $0 [medium|small-music|small-sfx]" >&2; exit 2 ;;
esac

if [[ -z "$HF_BIN" ]]; then
  echo "Hugging Face CLI not found. Install huggingface_hub in the selected Python environment." >&2
  exit 1
fi

echo "Confirm you accepted access for https://huggingface.co/$REPO and https://huggingface.co/google/t5gemma-b-b-ul2"
"$HF_BIN" auth whoami >/dev/null || "$HF_BIN" auth login

export HF_HUB_ETAG_TIMEOUT="${HF_HUB_ETAG_TIMEOUT:-120}"
export HF_HUB_DOWNLOAD_TIMEOUT="${HF_HUB_DOWNLOAD_TIMEOUT:-1200}"
export HF_HUB_DISABLE_XET="${HF_HUB_DISABLE_XET:-1}"

"$HF_BIN" download "$REPO" --max-workers 1
"$HF_BIN" download google/t5gemma-b-b-ul2 --max-workers 1
echo "Downloaded official Stable Audio 3 assets for $REPO."
