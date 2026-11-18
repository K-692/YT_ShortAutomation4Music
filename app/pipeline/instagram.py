"""Instagram Reels publishing via the Instagram Graph API (Content Publishing).

Flow (no public video hosting needed — the file is uploaded from this Mac):
  1. POST /{ig-user-id}/media  media_type=REELS, upload_type=resumable → container id
  2. POST https://rupload.facebook.com/ig-api-upload/{ver}/{container}  (file bytes)
  3. GET  /{container}?fields=status_code  until FINISHED
  4. POST /{ig-user-id}/media_publish  creation_id={container} → media id
  5. GET  /{media-id}?fields=permalink

NOTE: Instagram has no private/draft upload. Publishing makes the Reel live.
Supports tokens from "Instagram API with Instagram Login" (graph.instagram.com,
auto-refreshed) and "Facebook Login" (graph.facebook.com, Page-linked account).
"""
from __future__ import annotations

import logging
import random
import time
from pathlib import Path
from typing import Any, Callable

import httpx

log = logging.getLogger("instagram")
RUPLOAD = "https://rupload.facebook.com/ig-api-upload"
RATE_LIMIT_CODES = {4, 17, 32, 613, 80002}


class InstagramError(RuntimeError):
    def __init__(self, message: str, code: int | None = None, transient: bool = False):
        super().__init__(message)
        self.code = code
        self.transient = transient


class InstagramClient:
    def __init__(self, access_token: str, user_id: str = "", host: str = "graph.instagram.com",
                 version: str = "v23.0", http: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep):
        if not access_token:
            raise InstagramError("Instagram access token is not configured (Setup → Instagram Reels)")
        self.token = access_token
        self.user_id = user_id
        self.host = host
        self.version = version
        self.http = http or httpx.Client(timeout=httpx.Timeout(60, read=600))
        self.sleep = sleep

    @property
    def base(self) -> str:
        return f"https://{self.host}/{self.version}"

    # ----------------------------------------------------------------- core
    def _request(self, method: str, url: str, *, params: dict | None = None, data: dict | None = None,
                 attempts: int = 5, **kw) -> dict:
        params = dict(params or {})
        if "rupload" not in url:
            params["access_token"] = self.token
        for i in range(attempts):
            try:
                resp = self.http.request(method, url, params=params, data=data, **kw)
            except (httpx.TransportError, httpx.TimeoutException) as e:
                if i < attempts - 1:
                    self._backoff(i, f"network error {type(e).__name__}")
                    continue
                raise InstagramError(f"Network error talking to Instagram: {type(e).__name__}", transient=True) from e
            try:
                body = resp.json()
            except ValueError:
                body = {"raw": resp.text[:300]}
            if resp.status_code < 400 and "error" not in body:
                return body
            err = body.get("error", {}) if isinstance(body, dict) else {}
            code = err.get("code")
            msg = err.get("error_user_msg") or err.get("message") or f"HTTP {resp.status_code}"
            transient = resp.status_code >= 500 or resp.status_code == 429 or code in RATE_LIMIT_CODES or err.get("is_transient")
            if transient and i < attempts - 1:
                self._backoff(i, f"Instagram {resp.status_code} code={code}")
                continue
            if code == 190:
                raise InstagramError("Instagram access token is invalid or expired — paste a new one in Setup", code)
            raise InstagramError(f"Instagram API error: {msg} (code {code})", code, transient=bool(transient))
        raise InstagramError("Instagram request failed after retries", transient=True)

    def _backoff(self, i: int, why: str) -> None:
        wait = min(60, 2 ** (i + 1)) + random.random()
        log.warning("%s; retrying in %.0fs", why, wait)
        self.sleep(wait)

    # -------------------------------------------------------------- account
    def account(self) -> dict:
        """Resolve the Instagram professional account (id + username)."""
        if self.user_id:
            info = self._request("GET", f"{self.base}/{self.user_id}", params={"fields": "username"})
            return {"user_id": self.user_id, "username": info.get("username")}
        if self.host != "graph.instagram.com":
            raise InstagramError("Instagram user ID is required with graph.facebook.com tokens")
        info = self._request("GET", f"{self.base}/me", params={"fields": "user_id,username"})
        self.user_id = str(info.get("user_id") or info.get("id"))
        return {"user_id": self.user_id, "username": info.get("username")}

    def refresh_token(self) -> dict | None:
        """Extend a long-lived Instagram Login token (valid 60 days). Returns the new token data."""
        if self.host != "graph.instagram.com":
            return None
        data = self._request("GET", "https://graph.instagram.com/refresh_access_token",
                             params={"grant_type": "ig_refresh_token"}, attempts=3)
        if data.get("access_token"):
            self.token = data["access_token"]
            return data
        return None

    def publishing_quota(self) -> dict:
        data = self._request("GET", f"{self.base}/{self.user_id}/content_publishing_limit",
                             params={"fields": "quota_usage,config"}, attempts=3)
        item = (data.get("data") or [{}])[0]
        return {"used": item.get("quota_usage"), "limit": (item.get("config") or {}).get("quota_total")}

    # -------------------------------------------------------------- publish
    def create_container(self, caption: str, share_to_feed: bool = True) -> str:
        data = self._request("POST", f"{self.base}/{self.user_id}/media", data={
            "media_type": "REELS", "upload_type": "resumable", "caption": caption[:2200],
            "share_to_feed": "true" if share_to_feed else "false"})
        if not data.get("id"):
            raise InstagramError(f"No container id returned: {data}")
        return data["id"]

    def upload_file(self, container_id: str, path: Path) -> None:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            payload = fh.read()
        self._request("POST", f"{RUPLOAD}/{self.version}/{container_id}", attempts=4, content=payload,
                      headers={"Authorization": f"OAuth {self.token}", "offset": "0", "file_size": str(size),
                               "Content-Type": "application/octet-stream"})

    def container_status(self, container_id: str) -> dict:
        return self._request("GET", f"{self.base}/{container_id}", params={"fields": "status_code,status"})

    def wait_until_ready(self, container_id: str, timeout_s: int = 900, poll_s: float = 6.0,
                         cancel_check: Callable[[], bool] | None = None) -> None:
        deadline = time.monotonic() + timeout_s
        while True:
            st = self.container_status(container_id)
            code = st.get("status_code")
            if code in ("FINISHED", "PUBLISHED"):
                return
            if code in ("ERROR", "EXPIRED"):
                raise InstagramError(f"Instagram could not process the video ({code}): {st.get('status', '')}")
            if time.monotonic() > deadline:
                raise InstagramError("Timed out waiting for Instagram to process the video", transient=True)
            if cancel_check and cancel_check():
                raise InstagramError("Cancelled while Instagram was processing", transient=True)
            self.sleep(poll_s)

    def publish(self, container_id: str) -> str:
        data = self._request("POST", f"{self.base}/{self.user_id}/media_publish", data={"creation_id": container_id})
        if not data.get("id"):
            raise InstagramError(f"No media id returned: {data}")
        return data["id"]

    def permalink(self, media_id: str) -> str | None:
        try:
            return self._request("GET", f"{self.base}/{media_id}", params={"fields": "permalink"}, attempts=2).get("permalink")
        except InstagramError:
            return None


def build_caption(metadata: dict) -> str:
    """Claude's Instagram caption (YouTube uploads are private, so no video link is added)."""
    caption = (metadata.get("instagram_caption") or "").strip()
    if not caption:
        caption = metadata.get("recommended_title", "") + "\n\n" + " ".join(metadata.get("hashtags", [])[:15])
    return caption[:2200]


def client_from_settings(http: Any = None, sleep: Callable[[float], None] = time.sleep) -> InstagramClient:
    from ..config import settings
    return InstagramClient(settings.instagram_access_token, settings.instagram_user_id, settings.instagram_api_host,
                           settings.instagram_api_version, http=http, sleep=sleep)
