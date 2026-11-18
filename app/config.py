"""Application configuration.

Precedence (highest first): values saved in the dashboard's Setup page
(SQLite + macOS Keychain, see `settings_store.py`) → `.env` / environment →
built-in defaults. Nothing channel- or user-specific is hardcoded: a fresh
install has no channel, no keys and no branding until the user enters them.
Secrets are never logged or sent to the dashboard.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    try:
        return int(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def _str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    return raw.strip() if raw not in (None, "") else default


def _path(name: str, default: str) -> Path:
    p = Path(_str(name, default)).expanduser()
    return p if p.is_absolute() else (BASE_DIR / p)


@dataclass
class Settings:
    # --- AI -----------------------------------------------------------------
    anthropic_api_key: str = field(default_factory=lambda: _str("ANTHROPIC_API_KEY"))
    # Explicit so a stray ANTHROPIC_BASE_URL in the shell environment is never picked up.
    anthropic_base_url: str = field(default_factory=lambda: _str("ANTHROPIC_API_BASE_URL", "https://api.anthropic.com"))
    claude_model: str = field(default_factory=lambda: _str("CLAUDE_MODEL", "claude-sonnet-5-5"))
    claude_effort: str = field(default_factory=lambda: _str("CLAUDE_EFFORT", "medium"))
    claude_max_tokens: int = field(default_factory=lambda: _int("CLAUDE_MAX_TOKENS", 8000))
    claude_max_frames: int = field(default_factory=lambda: _int("CLAUDE_MAX_FRAMES", 8))

    # --- YouTube / Google -------------------------------------------------------
    channel_url: str = field(default_factory=lambda: _str("YOUTUBE_CHANNEL_URL"))
    channel_id: str = field(default_factory=lambda: _str("YOUTUBE_CHANNEL_ID"))
    channel_title: str = field(default_factory=lambda: _str("YOUTUBE_CHANNEL_TITLE"))  # resolved automatically
    google_client_secrets: Path = field(default_factory=lambda: _path("GOOGLE_CLIENT_SECRETS_FILE", "credentials/client_secret.json"))
    google_token_file: Path = field(default_factory=lambda: _path("GOOGLE_TOKEN_FILE", "credentials/token.json"))
    youtube_api_key: str = field(default_factory=lambda: _str("YOUTUBE_API_KEY"))
    trend_regions: list[str] = field(default_factory=lambda: [r.strip().upper() for r in _str("TREND_REGION_CODES", "IN,US").split(",") if r.strip()])
    youtube_category_id: str = field(default_factory=lambda: _str("YOUTUBE_CATEGORY_ID", "10"))

    # --- Pipeline -----------------------------------------------------------
    dry_run_default: bool = field(default_factory=lambda: _bool("DRY_RUN", True))
    max_candidates: int = field(default_factory=lambda: _int("MAX_CANDIDATES", 25))
    min_source_seconds: int = field(default_factory=lambda: _int("MIN_SOURCE_SECONDS", 45))
    max_source_seconds: int = field(default_factory=lambda: _int("MAX_SOURCE_SECONDS", 1200))
    clip_min_seconds: int = 15
    clip_max_seconds: int = 40
    max_download_attempts: int = field(default_factory=lambda: _int("MAX_DOWNLOAD_ATTEMPTS", 3))
    max_daily_uploads: int = field(default_factory=lambda: _int("MAX_DAILY_UPLOADS", 2))
    exclude_video_ids: set[str] = field(default_factory=lambda: {v.strip() for v in _str("EXCLUDE_VIDEO_IDS").split(",") if v.strip()})
    ytdlp_cookies_from_browser: str = field(default_factory=lambda: _str("YTDLP_COOKIES_FROM_BROWSER"))

    # --- Branding -----------------------------------------------------------
    artist_name: str = field(default_factory=lambda: _str("ARTIST_NAME"))
    brand_handle: str = field(default_factory=lambda: _str("BRAND_HANDLE"))
    brand_primary: str = field(default_factory=lambda: _str("BRAND_PRIMARY_COLOR", "#FFFFFF"))
    brand_accent: str = field(default_factory=lambda: _str("BRAND_ACCENT_COLOR", "#7C5CFF"))
    brand_secondary: str = field(default_factory=lambda: _str("BRAND_SECONDARY_COLOR", "#22D3EE"))
    font_bold: str = field(default_factory=lambda: _str("FONT_BOLD_FILE", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"))
    font_regular: str = field(default_factory=lambda: _str("FONT_REGULAR_FILE", "/System/Library/Fonts/Supplemental/Arial.ttf"))
    lyrics_font_name: str = field(default_factory=lambda: _str("LYRICS_FONT_NAME", "Arial"))
    render_preset: str = field(default_factory=lambda: _str("FFMPEG_PRESET", "medium"))
    visualizer_style: str = field(default_factory=lambda: _str("VISUALIZER_STYLE", "waves"))  # waves | bars

    # --- Instagram (Reels via the Instagram Graph API) ------------------------
    instagram_enabled: bool = field(default_factory=lambda: _bool("INSTAGRAM_ENABLED", False))
    instagram_mode: str = field(default_factory=lambda: _str("INSTAGRAM_MODE", "automatic"))  # automatic | approval
    instagram_access_token: str = field(default_factory=lambda: _str("INSTAGRAM_ACCESS_TOKEN"))
    instagram_user_id: str = field(default_factory=lambda: _str("INSTAGRAM_USER_ID"))
    instagram_username: str = field(default_factory=lambda: _str("INSTAGRAM_USERNAME"))  # resolved automatically
    instagram_api_host: str = field(default_factory=lambda: _str("INSTAGRAM_API_HOST", "graph.instagram.com"))
    instagram_api_version: str = field(default_factory=lambda: _str("INSTAGRAM_API_VERSION", "v23.0"))
    instagram_share_to_feed: bool = field(default_factory=lambda: _bool("INSTAGRAM_SHARE_TO_FEED", True))

    # --- Scheduler ------------------------------------------------------------
    timezone: str = field(default_factory=lambda: _str("TIMEZONE", "Asia/Kolkata"))
    slots: list[str] = field(default_factory=lambda: [s.strip() for s in _str("SCHEDULE_SLOTS", "11:00,19:00").split(",") if s.strip()])
    slot_grace_minutes: int = field(default_factory=lambda: _int("SLOT_GRACE_MINUTES", 10))
    scheduler_autostart: bool = field(default_factory=lambda: _bool("SCHEDULER_AUTOSTART", True))
    notifications_enabled: bool = field(default_factory=lambda: _bool("MACOS_NOTIFICATIONS", True))

    # --- Server / storage ---------------------------------------------------
    host: str = "127.0.0.1"  # never configurable: dashboard stays on localhost
    port: int = field(default_factory=lambda: _int("PORT", 8000))
    data_dir: Path = field(default_factory=lambda: _path("DATA_DIR", "data"))
    log_dir: Path = field(default_factory=lambda: _path("LOG_DIR", "logs"))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "automation.sqlite3"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def output_dir(self) -> Path:
        return self.data_dir / "output"

    @property
    def lock_file(self) -> Path:
        return self.data_dir / "app.lock"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.work_dir, self.output_dir, self.log_dir, self.google_token_file.parent):
            d.mkdir(parents=True, exist_ok=True)

    # --------------------------------------------------------- derived values
    @property
    def is_configured(self) -> bool:
        """Minimum needed to run the pipeline: a channel and a Claude key."""
        return bool(self.channel_url and self.anthropic_api_key)

    @property
    def effective_artist(self) -> str:
        return self.artist_name or self.channel_title or "Unknown artist"

    @property
    def effective_handle(self) -> str:
        if self.brand_handle:
            return self.brand_handle
        import re
        m = re.search(r"youtube\.com/(@[\w.\-]+)", self.channel_url or "")
        return m.group(1) if m else (self.channel_title or "")

    @property
    def instagram_ready(self) -> bool:
        return bool(self.instagram_enabled and self.instagram_access_token)

    def secret_values(self) -> list[str]:
        vals = [self.anthropic_api_key, self.youtube_api_key, self.instagram_access_token]
        return [v for v in vals if v and len(v) >= 6]

    def public_summary(self) -> dict:
        return {
            "anthropic_configured": bool(self.anthropic_api_key),
            "claude_model": self.claude_model,
            "claude_effort": self.claude_effort,
            "google_client_secrets_present": self.google_client_secrets.exists(),
            "youtube_token_present": self.google_token_file.exists(),
            "youtube_api_key_configured": bool(self.youtube_api_key),
            "channel_url": self.channel_url,
            "channel_title": self.channel_title,
            "channel_id": self.channel_id,
            "artist": self.effective_artist,
            "handle": self.effective_handle,
            "configured": self.is_configured,
            "instagram_enabled": self.instagram_enabled,
            "instagram_mode": self.instagram_mode,
            "instagram_token_set": bool(self.instagram_access_token),
            "instagram_username": self.instagram_username,
            "timezone": self.timezone,
            "slots": self.slots,
            "trend_regions": self.trend_regions,
            "clip_range": [self.clip_min_seconds, self.clip_max_seconds],
            "max_daily_uploads": self.max_daily_uploads,
        }


settings = Settings()
