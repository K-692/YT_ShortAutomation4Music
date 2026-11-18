#!/usr/bin/env bash
# Start Music Shorts Automation (dashboard + scheduler) in one process.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  echo "Creating .venv…"
  python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt
fi
# shellcheck disable=SC1091
source .venv/bin/activate

for tool in ffmpeg ffprobe; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "ERROR: $tool not found. Install it with:  brew install ffmpeg" >&2
    exit 1
  fi
done

# Pick up keyring etc. if requirements changed since .venv was created.
if ! python -c "import keyring" 2>/dev/null; then
  pip install -q -r requirements.txt
fi

echo "Starting Music Shorts Automation — dashboard: http://127.0.0.1:${PORT:-8000}  (Ctrl+C to stop)"
echo "First time? Open the dashboard → Setup to add your channel and API keys (saved permanently)."
exec python main.py
