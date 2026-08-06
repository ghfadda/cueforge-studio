#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${STUDIO_PYTHON:-python3}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --python) PYTHON_BIN="$2"; shift 2 ;;
    -h|--help) echo "Usage: $0 [--python /path/to/python]"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

UNIT_DIR="$HOME/.config/systemd/user"
CONFIG_DIR="$HOME/.config"
mkdir -p "$UNIT_DIR" "$CONFIG_DIR"
if [[ ! -f "$CONFIG_DIR/stable-audio-studio.env" ]]; then
  cp "$APP_DIR/.env.example" "$CONFIG_DIR/stable-audio-studio.env"
fi

escaped_app="${APP_DIR//|/\\|}"
escaped_python="${PYTHON_BIN//|/\\|}"
sed -e "s|__APP_DIR__|$escaped_app|g" -e "s|__PYTHON__|$escaped_python|g" \
  "$APP_DIR/systemd/stable-audio-studio.service.template" \
  > "$UNIT_DIR/stable-audio-studio.service"

systemctl --user daemon-reload
systemctl --user enable --now stable-audio-studio.service
echo "Service installed. Logs: journalctl --user -u stable-audio-studio.service -f"
