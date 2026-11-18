#!/usr/bin/env bash
# Start the IamKrish Shorts Automation (dashboard + scheduler) in one process.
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

if [ ! -f .env ]; then
  echo "No .env found — copying .env.example (DRY_RUN=true). Add your ANTHROPIC_API_KEY to .env."
  cp .env.example .env
fi

echo "Starting Shorts Automation — dashboard: http://127.0.0.1:${PORT:-8000}  (Ctrl+C to stop)"
exec python main.py
