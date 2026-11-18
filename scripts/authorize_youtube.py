"""Command-line alternative to the dashboard's "Connect YouTube" button.

Usage:  .venv/bin/python scripts/authorize_youtube.py

Opens a browser for consent and stores the refresh token in GOOGLE_TOKEN_FILE
(default credentials/token.json, chmod 600, git-ignored). Then verifies the
authorized account owns the configured channel.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.settings_store import SettingsStore  # noqa: E402
from app.pipeline.youtube_api import YouTubeService, load_credentials  # noqa: E402


def main() -> int:
    settings.ensure_dirs()
    db = Database(settings.db_path)
    db.init()
    SettingsStore(db).load()  # use the channel saved in Setup
    if not settings.google_client_secrets.exists():
        print(f"Missing OAuth client file: {settings.google_client_secrets}\n"
              "Create a 'Desktop app' OAuth client in Google Cloud Console (APIs: YouTube Data API v3 and "
              "YouTube Analytics API), then upload it in the dashboard (Setup → YouTube API access) or save it there.")
        return 1
    creds = load_credentials(interactive=True)
    ch = YouTubeService(creds=creds).my_channel()
    print(f"Authorized channel: {ch['title']} ({ch['custom_url']}, id {ch['id']})")
    if settings.channel_id and settings.channel_id != ch["id"]:
        print(f"WARNING: this is not your configured channel ({settings.channel_title or settings.channel_id}); "
              "uploads will be refused.")
        return 2
    print(f"Token saved to {settings.google_token_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
