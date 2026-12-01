"""YouTube Data API v3 + YouTube Analytics API v2 integration.

* OAuth 2.0 installed-app credentials with automatic token refresh.
* Channel analytics and public music-trend collection (read-only).
* Resumable, retrying uploads that are ALWAYS `privacyStatus=private`
  with no `publishAt`, plus post-upload privacy verification.
* Duplicate-upload prevention via a per-source tag on uploaded videos.
"""
from __future__ import annotations

import http.client
import json
import logging
import random
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from ..config import settings

log = logging.getLogger("youtube")

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/youtube",  # manage playlists (add each Short to the chosen playlist)
]
PLAYLIST_SCOPE = "https://www.googleapis.com/auth/youtube"
RETRIABLE_STATUS = {429, 500, 502, 503, 504}
RETRIABLE_EXC = (http.client.HTTPException, ConnectionError, TimeoutError, OSError)
SOURCE_TAG_PREFIX = "iksrc"


class YouTubeAuthError(RuntimeError):
    """Raised when OAuth credentials are missing/invalid — needs user action."""


def source_tag(source_video_id: str, clip_start: float | None = None, clip_end: float | None = None) -> str:
    """Hidden tag marking one segment of one source, so a retry never uploads the same segment twice."""
    tag = f"{SOURCE_TAG_PREFIX}{source_video_id}".lower().replace("-", "_")
    if clip_start is not None and clip_end is not None:
        tag += f"s{int(round(clip_start))}e{int(round(clip_end))}"
    return tag


def clean_tags(tags: list[str]) -> list[str]:
    """Keep only plain words (letters and spaces) — no IDs, numbers or codes."""
    out: list[str] = []
    for t in tags:
        t = "".join(ch for ch in str(t).lstrip("#") if ch.isalpha() or ch == " ").strip()
        if t and t.lower() not in {o.lower() for o in out}:
            out.append(t)
    return out


def _expired_token_path() -> Path:
    return settings.google_token_file.with_name("token.expired.json")


def load_credentials(interactive: bool = False, timeout_seconds: int | None = None,
                     on_url: Callable[[str], None] | None = None):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token = settings.google_token_file
    creds = None
    if token.exists():
        creds = Credentials.from_authorized_user_file(str(token))
    if creds and interactive and not set(SCOPES) <= set(creds.scopes or []):
        creds = None  # reconnecting to grant permissions the saved sign-in doesn't have: ask Google again
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save_token(creds)
            log.info("YouTube OAuth access token refreshed")
            return creds
        except RefreshError as e:
            if "invalid_grant" in str(e):
                try:  # the saved sign-in is dead; keep a copy but stop using it
                    token.replace(_expired_token_path())
                except OSError:
                    pass
                log.error("YouTube sign-in expired or was revoked by Google: %s", e)
            if not interactive:
                raise YouTubeAuthError("YouTube sign-in expired — open Settings and click Connect YouTube to sign in again. "
                                       "The failed Short is retried automatically after you reconnect.") from e
    if not interactive:
        raise YouTubeAuthError("YouTube is not connected — open Settings and click Connect YouTube")
    if not settings.google_client_secrets.exists():
        raise YouTubeAuthError(f"OAuth client secrets file missing: {settings.google_client_secrets}")
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(settings.google_client_secrets), SCOPES)
    if on_url:  # let the dashboard show the sign-in link too, in case the browser window didn't come up
        _orig = flow.authorization_url

        def _capture(**kw):
            url, state = _orig(**kw)
            on_url(url)
            return url, state
        flow.authorization_url = _capture
    creds = flow.run_local_server(host="localhost", port=0, open_browser=True, timeout_seconds=timeout_seconds,
                                  authorization_prompt_message="Opening browser for Google authorization...",
                                  success_message="Authorization complete. You can close this tab and return to the dashboard.")
    if creds is None:
        raise YouTubeAuthError("Google authorization timed out or was cancelled")
    _save_token(creds)
    return creds


def check_credentials() -> str:
    """Refresh the saved sign-in now (cheap). Returns 'ok', 'missing' or 'expired'."""
    if not settings.google_token_file.exists():
        return "expired" if _expired_token_path().exists() else "missing"
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        creds = Credentials.from_authorized_user_file(str(settings.google_token_file))
        if creds.refresh_token:
            creds.refresh(Request())
            _save_token(creds)
        return "ok"
    except Exception as e:  # noqa: BLE001
        if "invalid_grant" in str(e):
            try:
                settings.google_token_file.replace(_expired_token_path())
            except OSError:
                pass
            log.error("YouTube sign-in expired or was revoked by Google: %s", e)
            return "expired"
        log.warning("Could not check the YouTube sign-in (will try again later): %s", e)
        return "ok"


def granted_scopes() -> list[str]:
    try:
        return list(json.loads(settings.google_token_file.read_text()).get("scopes") or [])
    except (OSError, ValueError):
        return []


def can_manage_playlists() -> bool:
    return PLAYLIST_SCOPE in granted_scopes()


def _save_token(creds) -> None:
    path: Path = settings.google_token_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(creds.to_json())
    path.chmod(0o600)


def with_retries(fn: Callable[[], Any], what: str, attempts: int = 5) -> Any:
    """Exponential backoff for rate limits (429/403 quota-rate) and 5xx/network errors."""
    from googleapiclient.errors import HttpError

    for i in range(attempts):
        try:
            return fn()
        except HttpError as e:
            status = getattr(e.resp, "status", 0)
            reason = str(e)
            rate = status == 403 and ("rateLimitExceeded" in reason or "userRateLimitExceeded" in reason)
            if (status in RETRIABLE_STATUS or rate) and i < attempts - 1:
                wait = min(60, (2 ** i) + random.random())
                log.warning("%s: HTTP %s, retrying in %.1fs", what, status, wait)
                time.sleep(wait)
                continue
            raise
        except RETRIABLE_EXC as e:
            if i < attempts - 1:
                wait = min(60, (2 ** i) + random.random())
                log.warning("%s: network error %s, retrying in %.1fs", what, e, wait)
                time.sleep(wait)
                continue
            raise


class YouTubeService:
    def __init__(self, creds=None, data_api=None, analytics_api=None, public_api=None):
        self._creds = creds
        self._data = data_api
        self._analytics = analytics_api
        self._public = public_api

    # ---------------------------------------------------------------- clients
    def _credentials(self):
        if self._creds is None:
            self._creds = load_credentials(interactive=False)
        return self._creds

    @property
    def data(self):
        if self._data is None:
            from googleapiclient.discovery import build
            self._data = build("youtube", "v3", credentials=self._credentials(), cache_discovery=False)
        return self._data

    @property
    def analytics(self):
        if self._analytics is None:
            from googleapiclient.discovery import build
            self._analytics = build("youtubeAnalytics", "v2", credentials=self._credentials(), cache_discovery=False)
        return self._analytics

    @property
    def public(self):
        """Data API client for public reads: API key if configured, else OAuth."""
        if self._public is None:
            if settings.youtube_api_key:
                from googleapiclient.discovery import build
                self._public = build("youtube", "v3", developerKey=settings.youtube_api_key, cache_discovery=False)
            else:
                self._public = self.data
        return self._public

    @staticmethod
    def oauth_available() -> bool:
        return settings.google_token_file.exists()

    def public_available(self) -> bool:
        return bool(settings.youtube_api_key) or self.oauth_available() or self._public is not None

    # ---------------------------------------------------------------- channel
    def my_channel(self) -> dict:
        resp = with_retries(lambda: self.data.channels().list(part="id,snippet,contentDetails,statistics", mine=True).execute(),
                            "channels.list")
        items = resp.get("items", [])
        if not items:
            raise YouTubeAuthError("Authorized Google account has no YouTube channel")
        it = items[0]
        return {
            "id": it["id"],
            "title": it["snippet"].get("title"),
            "custom_url": it["snippet"].get("customUrl"),
            "uploads_playlist": it.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads"),
            "statistics": it.get("statistics", {}),
        }

    def video_details(self, video_ids: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for i in range(0, len(video_ids), 50):
            chunk = video_ids[i:i + 50]
            resp = with_retries(lambda: self.public.videos().list(
                part="snippet,contentDetails,statistics,status", id=",".join(chunk), maxResults=50).execute(),
                "videos.list")
            for it in resp.get("items", []):
                out[it["id"]] = it
        return out

    # -------------------------------------------------------------- analytics
    def channel_analytics(self, days: int = 365) -> dict:
        end = date.today()
        start = end - timedelta(days=days)
        per_video = with_retries(lambda: self.analytics.reports().query(
            ids="channel==MINE", startDate=start.isoformat(), endDate=end.isoformat(),
            metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,likes,shares,subscribersGained",
            dimensions="video", sort="-views", maxResults=200).execute(), "analytics.video")
        totals = with_retries(lambda: self.analytics.reports().query(
            ids="channel==MINE", startDate=start.isoformat(), endDate=end.isoformat(),
            metrics="views,estimatedMinutesWatched,averageViewDuration,subscribersGained").execute(), "analytics.totals")
        try:
            traffic = with_retries(lambda: self.analytics.reports().query(
                ids="channel==MINE", startDate=start.isoformat(), endDate=end.isoformat(),
                metrics="views", dimensions="creatorContentType", sort="-views").execute(), "analytics.contentType")
        except Exception as e:  # dimension may be unavailable for some channels
            log.info("Content-type analytics unavailable: %s", e)
            traffic = None

        def rows(report):
            if not report:
                return []
            heads = [h["name"] for h in report.get("columnHeaders", [])]
            return [dict(zip(heads, r)) for r in report.get("rows", []) or []]

        return {
            "period": {"start": start.isoformat(), "end": end.isoformat()},
            "totals": (rows(totals) or [{}])[0],
            "per_video": {r["video"]: {k: v for k, v in r.items() if k != "video"} for r in rows(per_video)},
            "by_content_type": rows(traffic),
            "source": "YouTube Analytics API v2 (channel==MINE)",
        }

    # ----------------------------------------------------------------- trends
    def music_trends(self, regions: list[str], max_results: int = 20) -> dict:
        out: dict[str, Any] = {"source": "YouTube Data API v3 videos.list chart=mostPopular, videoCategoryId=10 (Music)",
                               "regions": {}}
        for region in regions:
            try:
                resp = with_retries(lambda: self.public.videos().list(
                    part="snippet,statistics,contentDetails", chart="mostPopular", regionCode=region,
                    videoCategoryId="10", maxResults=max_results).execute(), f"trends.{region}")
            except Exception as e:
                out["regions"][region] = {"error": str(e)[:300]}
                continue
            items = []
            for it in resp.get("items", []):
                sn, st = it.get("snippet", {}), it.get("statistics", {})
                items.append({
                    "title": sn.get("title"),
                    "channel": sn.get("channelTitle"),
                    "published_at": sn.get("publishedAt"),
                    "tags": (sn.get("tags") or [])[:10],
                    "view_count": int(st.get("viewCount", 0) or 0),
                    "like_count": int(st.get("likeCount", 0) or 0),
                    "duration": it.get("contentDetails", {}).get("duration"),
                })
            out["regions"][region] = {"items": items}
        return out

    # ----------------------------------------------------------------- upload
    def find_existing_upload(self, source_video_id: str, uploads_playlist: str | None = None, scan: int = 100,
                             clip_start: float | None = None, clip_end: float | None = None,
                             title: str | None = None) -> str | None:
        """Return the ID of an already-uploaded Short for this segment (same exact title, or the marker tag
        older versions of the app added), so a retry after a crash never uploads twice."""
        if not uploads_playlist:
            uploads_playlist = self.my_channel()["uploads_playlist"]
        tag = source_tag(source_video_id, clip_start, clip_end)
        ids: list[str] = []
        page = None
        while len(ids) < scan:
            resp = with_retries(lambda: self.data.playlistItems().list(
                part="contentDetails", playlistId=uploads_playlist, maxResults=50, pageToken=page).execute(),
                "playlistItems.list")
            ids += [i["contentDetails"]["videoId"] for i in resp.get("items", [])]
            page = resp.get("nextPageToken")
            if not page:
                break
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            resp = with_retries(lambda: self.data.videos().list(part="snippet", id=",".join(chunk)).execute(),
                                "videos.list(dup-check)")
            for it in resp.get("items", []):
                sn = it.get("snippet", {})
                tags = [t.lower() for t in sn.get("tags", []) or []]
                if tag in tags or (title and sn.get("title", "").strip() == title.strip()[:100]):
                    return it["id"]
        return None

    @staticmethod
    def build_upload_body(title: str, description: str, tags: list[str], source_video_id: str,
                          clip_start: float | None = None, clip_end: float | None = None) -> dict:
        body = {
            "snippet": {
                "title": title[:100],
                "description": description[:5000],
                "tags": clean_tags(tags)[:30],
                "categoryId": settings.youtube_category_id,
            },
            "status": {
                "privacyStatus": settings.youtube_privacy if settings.youtube_privacy == "public" else "private",
                "selfDeclaredMadeForKids": False,
                "embeddable": True,
            },
        }
        assert "publishAt" not in body["status"] and body["status"]["privacyStatus"] in ("private", "public")
        return body

    def upload_video(self, file_path: Path, body: dict, progress_cb: Callable[[float], None] | None = None) -> str:
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload

        st = body.get("status", {})
        if st.get("privacyStatus") not in ("private", "public") or "publishAt" in st:
            raise ValueError("Refusing upload: privacyStatus must be 'private' or 'public' with no publishAt")
        if st["privacyStatus"] != ("public" if settings.youtube_privacy == "public" else "private"):
            raise ValueError("Refusing upload: privacy does not match the 'Who can see uploaded Shorts' setting")
        media = MediaFileUpload(str(file_path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        request = self.data.videos().insert(part="snippet,status", body=body, media_body=media, notifySubscribers=False)
        response = None
        retry = 0
        while response is None:
            try:
                status, response = request.next_chunk()
                if status and progress_cb:
                    progress_cb(status.progress())
            except HttpError as e:
                if e.resp.status in RETRIABLE_STATUS and retry < 8:
                    retry += 1
                    wait = min(64, 2 ** retry) + random.random()
                    log.warning("Upload chunk HTTP %s; resuming in %.1fs (attempt %d)", e.resp.status, wait, retry)
                    time.sleep(wait)
                    continue
                raise
            except RETRIABLE_EXC as e:
                if retry < 8:
                    retry += 1
                    wait = min(64, 2 ** retry) + random.random()
                    log.warning("Upload network error %s; resuming in %.1fs (attempt %d)", e, wait, retry)
                    time.sleep(wait)
                    continue
                raise
        if "id" not in response:
            raise RuntimeError(f"Unexpected upload response: {json.dumps(response)[:300]}")
        return response["id"]

    # -------------------------------------------------------------- playlists
    def my_playlists(self) -> list[dict]:
        """Every playlist on the connected channel (live names, so renames show up)."""
        out, page = [], None
        while True:
            resp = with_retries(lambda: self.data.playlists().list(
                part="snippet,contentDetails", mine=True, maxResults=50, pageToken=page).execute(), "playlists.list")
            out += [{"id": it["id"], "title": it["snippet"].get("title", ""),
                     "count": it.get("contentDetails", {}).get("itemCount")} for it in resp.get("items", [])]
            page = resp.get("nextPageToken")
            if not page or len(out) >= 500:
                return out

    def resolve_playlist(self, wanted: str) -> dict | None:
        """The configured playlist, matched by ID first, then by name (case and spacing ignored)."""
        wanted = (wanted or "").strip()
        if not wanted:
            return None
        lists = self.my_playlists()
        norm = lambda t: " ".join(t.lower().split())
        return next((p for p in lists if p["id"] == wanted), None) or \
            next((p for p in lists if norm(p["title"]) == norm(wanted)), None)

    def add_to_playlist(self, playlist_id: str, video_id: str) -> bool:
        """Add the video unless it is already there. Returns True if it was added now."""
        have = with_retries(lambda: self.data.playlistItems().list(
            part="id", playlistId=playlist_id, videoId=video_id, maxResults=1).execute(), "playlistItems.list")
        if have.get("items"):
            return False
        body = {"snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}
        with_retries(lambda: self.data.playlistItems().insert(part="snippet", body=body).execute(), "playlistItems.insert")
        return True

    def verify_privacy(self, video_id: str) -> dict:
        resp = with_retries(lambda: self.data.videos().list(part="status", id=video_id).execute(), "videos.list(status)")
        items = resp.get("items", [])
        if not items:
            return {"found": False}
        st = items[0]["status"]
        return {"found": True, "privacyStatus": st.get("privacyStatus"), "publishAt": st.get("publishAt"),
                "uploadStatus": st.get("uploadStatus")}

    def set_privacy(self, video_id: str, privacy: str) -> None:
        with_retries(lambda: self.data.videos().update(
            part="status", body={"id": video_id, "status": {"privacyStatus": privacy}}).execute(), "videos.update")


def save_client_secrets(raw: str) -> dict:
    """Validate and store an OAuth client JSON downloaded from Google Cloud Console."""
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise ValueError("Not a valid JSON file") from e
    section = data.get("installed") or data.get("web")
    if not section or not section.get("client_id") or not section.get("client_secret"):
        raise ValueError("This is not a Google OAuth client file (expected an 'installed' Desktop-app client)")
    if "installed" not in data:
        raise ValueError("Use an OAuth client of type 'Desktop app' (the file must contain an 'installed' section)")
    path: Path = settings.google_client_secrets
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    return {"client_id_suffix": section["client_id"][-24:], "project_id": section.get("project_id")}


def disconnect() -> None:
    """Forget the stored OAuth token (the user can reconnect from the dashboard)."""
    settings.google_token_file.unlink(missing_ok=True)
