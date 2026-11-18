"""Persistent, user-editable configuration (the dashboard's Setup page).

* Every user-facing setting is declared once in FIELDS (type, group, help).
* Non-secret values are saved in SQLite (`settings` table, key prefix `cfg.`).
* Secrets (API keys, tokens) are saved in the macOS Keychain via `keyring`.
  If the Keychain is unavailable, they fall back to `data/secrets.json`
  (chmod 600, git-ignored).
* Saved values survive restarts and override `.env`. Secrets are write-only
  over the API: the dashboard only learns whether one is set.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from .config import settings

log = logging.getLogger("settings")
KEYRING_SERVICE = "music-shorts-automation"
CFG_PREFIX = "cfg."


@dataclass
class Field:
    key: str
    label: str
    group: str
    type: str = "str"  # str | int | bool | secret | list | color | select | url | text
    help: str = ""
    options: list[str] = field(default_factory=list)
    min: int | None = None
    max: int | None = None
    placeholder: str = ""
    required: bool = False


GROUPS = [
    ("channel", "YouTube channel"),
    ("ai", "Claude (Anthropic)"),
    ("youtube", "YouTube API access"),
    ("instagram", "Instagram Reels"),
    ("branding", "Branding & rendering"),
    ("schedule", "Schedule & limits"),
    ("pipeline", "Source selection"),
]

FIELDS: list[Field] = [
    Field("channel_url", "Channel URL", "channel", "url", "Your YouTube channel with music videos, e.g. https://www.youtube.com/@yourhandle",
          placeholder="https://www.youtube.com/@yourhandle", required=True),
    Field("artist_name", "Artist name", "channel", help="Shown on every Short. Defaults to the channel name.", placeholder="(channel name)"),
    Field("brand_handle", "Handle shown on video", "channel", help="Defaults to the @handle in the channel URL.", placeholder="@yourhandle"),

    Field("anthropic_api_key", "Anthropic API key", "ai", "secret", "From console.anthropic.com → API keys.", required=True),
    Field("claude_model", "Claude model", "ai", help="Current Claude Sonnet model ID.", placeholder="claude-sonnet-5-5"),
    Field("claude_effort", "Effort", "ai", "select", options=["low", "medium", "high"]),
    Field("claude_max_frames", "Frames sent for clip choice", "ai", "int", min=0, max=20),

    Field("youtube_api_key", "YouTube Data API key (optional)", "youtube", "secret",
          "Used for public data (trends, video stats). If empty, the OAuth connection is used."),
    Field("trend_regions", "Trend regions", "youtube", "list", "Comma-separated ISO country codes, e.g. IN,US,GB.", placeholder="US"),

    Field("instagram_enabled", "Publish Reels to Instagram", "instagram", "bool",
          "Instagram has NO private/draft upload: published Reels are visible on your account immediately."),
    Field("instagram_mode", "Publishing mode", "instagram", "select",
          "automatic = publish right after each run; approval = wait for you to click Publish in Video Preview.",
          options=["automatic", "approval"]),
    Field("instagram_access_token", "Instagram access token", "instagram", "secret",
          "Long-lived token for an Instagram professional (Business/Creator) account with the instagram_business_content_publish permission."),
    Field("instagram_user_id", "Instagram user ID", "instagram", help="Leave empty to detect it from the token."),
    Field("instagram_api_host", "API host", "instagram", "select",
          "graph.instagram.com for Instagram Login tokens; graph.facebook.com for Facebook Login (Page-linked) tokens.",
          options=["graph.instagram.com", "graph.facebook.com"]),
    Field("instagram_api_version", "Graph API version", "instagram", placeholder="v23.0"),
    Field("instagram_share_to_feed", "Also show Reel in the profile grid", "instagram", "bool"),

    Field("brand_primary", "Text color", "branding", "color"),
    Field("brand_accent", "Accent color", "branding", "color"),
    Field("brand_secondary", "Secondary color", "branding", "color"),
    Field("font_bold", "Bold font file", "branding", help="Path to a .ttf/.otf file on this Mac."),
    Field("font_regular", "Regular font file", "branding"),
    Field("lyrics_font_name", "Lyrics font name", "branding", help="Installed font family name used for captions."),
    Field("visualizer_style", "Visualizer", "branding", "select", options=["waves", "bars"]),
    Field("render_preset", "Encoder preset", "branding", "select", options=["veryfast", "fast", "medium", "slow"]),

    Field("timezone", "Time zone", "schedule", help="IANA name, e.g. Asia/Kolkata, America/New_York.", required=True),
    Field("slots", "Daily slots", "schedule", "list", "Comma-separated 24h times, e.g. 11:00,19:00.", required=True),
    Field("slot_grace_minutes", "Slot grace (minutes)", "schedule", "int", "Missed slots beyond this are skipped, never caught up.", min=1, max=120),
    Field("max_daily_uploads", "Max uploads per day", "schedule", "int", min=1, max=10),
    Field("notifications_enabled", "macOS failure notifications", "schedule", "bool"),

    Field("max_candidates", "Candidates shown to Claude", "pipeline", "int", min=3, max=50),
    Field("min_source_seconds", "Min source length (s)", "pipeline", "int", min=20, max=3600),
    Field("max_source_seconds", "Max source length (s)", "pipeline", "int", min=60, max=7200),
    Field("exclude_video_ids", "Never use these video IDs", "pipeline", "list",
          "Comma-separated IDs of videos you don't have rights to re-cut."),
]
BY_KEY = {f.key: f for f in FIELDS}
# Values resolved automatically (not shown as inputs, but persisted).
INTERNAL_KEYS = {"channel_id": "str", "channel_title": "str", "instagram_username": "str"}


class SettingsError(ValueError):
    pass


# ----------------------------------------------------------------- secrets
class SecretStore:
    def __init__(self, fallback_path):
        self.fallback_path = fallback_path
        self.backend = "keychain"
        try:
            import keyring
            from keyring.backends.fail import Keyring as FailKeyring

            if isinstance(keyring.get_keyring(), FailKeyring) or os.getenv("SECRET_STORE") == "file":
                raise RuntimeError("no keyring backend")
            self._kr = keyring
        except Exception:
            self._kr = None
            self.backend = "file"

    def _file(self) -> dict:
        try:
            return json.loads(self.fallback_path.read_text())
        except (OSError, ValueError):
            return {}

    def _write_file(self, data: dict) -> None:
        self.fallback_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.fallback_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.chmod(0o600)
        tmp.replace(self.fallback_path)

    def get(self, key: str) -> str | None:
        if self._kr:
            try:
                return self._kr.get_password(KEYRING_SERVICE, key)
            except Exception as e:
                log.warning("Keychain read failed (%s); using file fallback", e)
        return self._file().get(key)

    def set(self, key: str, value: str | None) -> None:
        if self._kr:
            try:
                if value:
                    self._kr.set_password(KEYRING_SERVICE, key, value)
                else:
                    try:
                        self._kr.delete_password(KEYRING_SERVICE, key)
                    except Exception:
                        pass
                return
            except Exception as e:
                log.warning("Keychain write failed (%s); using file fallback", e)
                self.backend = "file"
        data = self._file()
        if value:
            data[key] = value
        else:
            data.pop(key, None)
        self._write_file(data)


# -------------------------------------------------------------- conversion
def _coerce(f_type: str, raw: Any, key: str) -> Any:
    if f_type == "bool":
        return raw if isinstance(raw, bool) else str(raw).strip().lower() in {"1", "true", "yes", "on"}
    if f_type == "int":
        try:
            v = int(raw)
        except (TypeError, ValueError):
            raise SettingsError(f"{key}: must be a whole number")
        f = BY_KEY.get(key)
        if f and ((f.min is not None and v < f.min) or (f.max is not None and v > f.max)):
            raise SettingsError(f"{f.label}: must be between {f.min} and {f.max}")
        return v
    if f_type == "list":
        items = raw if isinstance(raw, list) else str(raw or "").split(",")
        return [str(i).strip() for i in items if str(i).strip()]
    return "" if raw is None else str(raw).strip()


def _validate(key: str, value: Any) -> Any:
    if key == "channel_url" and value:
        value = value.rstrip("/")
        if re.fullmatch(r"@[\w.\-]{3,}", value):
            value = f"https://www.youtube.com/{value}"
        if not re.fullmatch(r"https?://(www\.|m\.)?youtube\.com/(@[\w.\-]+|channel/UC[\w\-]{22}|c/[\w.\-]+|user/[\w.\-]+)", value):
            raise SettingsError("Channel URL must look like https://www.youtube.com/@handle or .../channel/UC…")
        value = re.sub(r"/(videos|shorts|streams|featured)$", "", value)
    if key in ("brand_primary", "brand_accent", "brand_secondary") and value and not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        raise SettingsError(f"{BY_KEY[key].label}: use a #RRGGBB color")
    if key == "timezone" and value:
        try:
            ZoneInfo(value)
        except Exception:
            raise SettingsError(f"Unknown time zone: {value}")
    if key == "slots":
        if not value:
            raise SettingsError("At least one daily slot is required")
        for s in value:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s):
                raise SettingsError(f"Invalid slot time {s!r}; use HH:MM (24h)")
        value = sorted(set(value))
    if key == "trend_regions":
        value = [v.upper() for v in value]
        for v in value:
            if not re.fullmatch(r"[A-Z]{2}", v):
                raise SettingsError(f"Invalid region code {v!r}")
    if key in ("font_bold", "font_regular") and value and not os.path.exists(value):
        raise SettingsError(f"Font file not found: {value}")
    if key == "instagram_api_version" and value and not re.fullmatch(r"v\d+\.\d+", value):
        raise SettingsError("Graph API version must look like v23.0")
    if key == "claude_model" and value and not re.fullmatch(r"[\w.\-]+", value):
        raise SettingsError("Invalid model ID")
    if key == "anthropic_api_key" and value and not value.startswith("sk-ant-"):
        raise SettingsError("Anthropic API keys start with sk-ant-")
    return value


# --------------------------------------------------------------------- store
class SettingsStore:
    def __init__(self, db):
        self.db = db
        self.secrets = SecretStore(settings.data_dir / "secrets.json")

    def load(self) -> None:
        """Apply saved values over .env/defaults. Called at startup."""
        for f in FIELDS:
            if f.type == "secret":
                v = self.secrets.get(f.key)
                if v:
                    setattr(settings, f.key, v)
                continue
            v = self.db.get_setting(CFG_PREFIX + f.key, None)
            if v is not None:
                setattr(settings, f.key, self._to_attr(f.key, v))
        for key in INTERNAL_KEYS:
            v = self.db.get_setting(CFG_PREFIX + key, None)
            if v is not None:
                setattr(settings, key, v)

    @staticmethod
    def _to_attr(key: str, v: Any) -> Any:
        return set(v) if key == "exclude_video_ids" else v

    def values(self) -> dict:
        """Current effective values for the Setup form; secrets are masked."""
        out: dict[str, Any] = {}
        for f in FIELDS:
            cur = getattr(settings, f.key)
            if f.type == "secret":
                out[f.key] = {"set": bool(cur), "hint": ("…" + cur[-4:]) if cur and len(cur) > 12 else ""}
            elif isinstance(cur, set):
                out[f.key] = sorted(cur)
            else:
                out[f.key] = cur
        return out

    def schema(self) -> dict:
        return {"groups": [{"id": g, "label": l} for g, l in GROUPS],
                "fields": [{k: v for k, v in f.__dict__.items()} for f in FIELDS],
                "secret_backend": self.secrets.backend}

    def update(self, changes: dict[str, Any]) -> list[str]:
        """Validate and persist changes. Secrets: None/'' with clear=True deletes."""
        parsed: dict[str, Any] = {}
        for key, raw in changes.items():
            f = BY_KEY.get(key)
            if not f:
                raise SettingsError(f"Unknown setting: {key}")
            if f.type == "secret":
                if raw is None:
                    continue  # unchanged
                parsed[key] = _validate(key, str(raw).strip())
                continue
            parsed[key] = _validate(key, _coerce(f.type if f.type in ("bool", "int", "list") else "str", raw, key))
            if f.required and parsed[key] in ("", [], None):
                raise SettingsError(f"{f.label} is required")
        lo = parsed.get("min_source_seconds", settings.min_source_seconds)
        hi = parsed.get("max_source_seconds", settings.max_source_seconds)
        if lo >= hi:
            raise SettingsError("Min source length must be shorter than max source length")
        if parsed.get("instagram_enabled") and not (parsed.get("instagram_access_token") or settings.instagram_access_token):
            raise SettingsError("Add an Instagram access token before enabling Instagram publishing")

        changed = []
        for key, v in parsed.items():
            f = BY_KEY[key]
            if f.type == "secret":
                self.secrets.set(key, v or None)
            else:
                self.db.set_setting(CFG_PREFIX + key, v)
            if key == "channel_url" and v != settings.channel_url:
                # A different channel invalidates resolved identity.
                self.set_internal("channel_id", "")
                self.set_internal("channel_title", "")
            if key == "instagram_access_token":
                self.set_internal("instagram_username", "")
            setattr(settings, key, self._to_attr(key, v))
            changed.append(key)
        if changed:
            log.info("Settings updated: %s", ", ".join(k if BY_KEY[k].type != "secret" else f"{k} (secret)" for k in changed))
        return changed

    def set_internal(self, key: str, value: Any) -> None:
        self.db.set_setting(CFG_PREFIX + key, value)
        setattr(settings, key, value)
