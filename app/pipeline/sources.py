"""Source discovery (metadata only) and authorized downloading with yt-dlp.

Discovery never downloads media. Downloading happens only for the single video
The model selected, and only after verifying it belongs to the configured channel.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import settings

log = logging.getLogger("sources")


class DownloadError(RuntimeError):
    pass


def _iso_duration_to_seconds(d: str | None) -> float | None:
    if not d:
        return None
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d)
    if not m:
        return None
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return float(days * 86400 + h * 3600 + mi * 60 + s)


def _ydl_base_opts() -> dict:
    opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "noprogress": True, "retries": 5,
                            "extractor_retries": 3, "socket_timeout": 30}
    if settings.ytdlp_cookies_from_browser:
        opts["cookiesfrombrowser"] = (settings.ytdlp_cookies_from_browser,)
    return opts


def list_channel_videos(channel_url: str, scan_limit: int = 150) -> dict:
    """Flat (metadata-only) listing of the channel's long-form uploads."""
    import yt_dlp

    url = channel_url.rstrip("/")
    if not url.endswith("/videos"):
        url += "/videos"
    opts = _ydl_base_opts() | {"extract_flat": "in_playlist", "skip_download": True, "playlistend": scan_limit}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        entries.append({
            "video_id": e["id"],
            "title": e.get("title"),
            "duration": e.get("duration"),
            "view_count": e.get("view_count"),
            "live_status": e.get("live_status"),
            "thumbnail": f"https://i.ytimg.com/vi/{e['id']}/hqdefault.jpg",
            "url": f"https://www.youtube.com/watch?v={e['id']}",
        })
    return {"channel_id": info.get("channel_id"), "channel": info.get("channel"),
            "uploader_id": info.get("uploader_id"), "entries": entries}


def video_metadata(video_id: str) -> dict:
    """Full metadata for one video without downloading media."""
    import yt_dlp

    opts = _ydl_base_opts() | {"skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    return {
        "description": (info.get("description") or "")[:3000],
        "upload_date": _fmt_date(info.get("upload_date")),
        "duration": info.get("duration"),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "tags": (info.get("tags") or [])[:20],
        "categories": info.get("categories"),
        "channel_id": info.get("channel_id"),
        "has_subtitles": bool(info.get("subtitles")),
        "has_auto_captions": bool(info.get("automatic_captions")),
        "chapters": [{"start": c.get("start_time"), "title": c.get("title")} for c in (info.get("chapters") or [])][:30],
        "track": info.get("track"),
        "artist": info.get("artist") or info.get("creator"),
    }


def _fmt_date(d: str | None) -> str | None:
    if not d or len(d) != 8:
        return d
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


def enrich_from_data_api(cands: list[dict], details: dict[str, dict]) -> None:
    for c in cands:
        it = details.get(c["video_id"])
        if not it:
            continue
        sn, st, cd = it.get("snippet", {}), it.get("statistics", {}), it.get("contentDetails", {})
        c.update({
            "description": (sn.get("description") or "")[:3000],
            "upload_date": (sn.get("publishedAt") or "")[:10] or None,
            "duration": _iso_duration_to_seconds(cd.get("duration")) or c.get("duration"),
            "view_count": int(st.get("viewCount", 0) or 0),
            "like_count": int(st.get("likeCount", 0) or 0) if "likeCount" in st else None,
            "comment_count": int(st.get("commentCount", 0) or 0) if "commentCount" in st else None,
            "tags": (sn.get("tags") or [])[:20],
            "channel_id": sn.get("channelId"),
            "has_captions": cd.get("caption") == "true",
            "privacy_status": it.get("status", {}).get("privacyStatus"),
            "metadata_source": "YouTube Data API v3",
        })


def download_video(video_id: str, dest_dir: Path, expected_channel_id: str | None) -> dict:
    """Download one authorized video (with captions if available)."""
    import yt_dlp

    dest_dir.mkdir(parents=True, exist_ok=True)
    url = f"https://www.youtube.com/watch?v={video_id}"
    probe_opts = _ydl_base_opts() | {"skip_download": True}
    try:
        with yt_dlp.YoutubeDL(probe_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        raise DownloadError(f"Metadata probe failed: {e}") from e
    if expected_channel_id and info.get("channel_id") != expected_channel_id:
        raise DownloadError(f"Video {video_id} belongs to channel {info.get('channel_id')}, "
                            f"not the configured channel {expected_channel_id}; refusing to download")

    opts = _ydl_base_opts() | {
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",  # ba = the highest-quality audio stream YouTube offers
        "merge_output_format": "mkv",  # mkv keeps the original audio codec untouched (no re-encode at download)
        "outtmpl": str(dest_dir / "source.%(ext)s"),
        # Captions are not downloaded: YouTube rate-limits subtitle requests (HTTP 429) and that
        # aborted otherwise-good media downloads. Lyrics are shown only when captions exist locally.
        "writesubtitles": False,
        "writeautomaticsub": False,
        "sleep_interval": 2,
        "max_sleep_interval": 5,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 4,
        "overwrites": True,
        "ignoreerrors": False,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Exception as e:
        # A subtitle failure must not hide a successful media download.
        if not any(dest_dir.glob("source.mp4")) and not any(dest_dir.glob("source.mkv")) and not any(dest_dir.glob("source.webm")):
            raise DownloadError(f"yt-dlp download failed: {e}") from e
        log.warning("yt-dlp reported an error after media download (likely captions): %s", e)

    media = next((p for p in dest_dir.glob("source.*") if p.suffix in (".mp4", ".mkv", ".webm")), None)
    if not media or media.stat().st_size < 10_000:
        raise DownloadError("Downloaded media file missing or empty")
    subs = sorted(dest_dir.glob("source.*.vtt"))
    manual = set((info.get("subtitles") or {}).keys())
    captions = [{"path": str(p), "lang": p.suffixes[-2].lstrip(".") if len(p.suffixes) >= 2 else "unknown",
                 "kind": "uploaded" if (p.suffixes[-2].lstrip(".") if len(p.suffixes) >= 2 else "") in manual else "auto-generated"}
                for p in subs]
    return {
        "path": str(media),
        "size_bytes": media.stat().st_size,
        "title": info.get("title"),
        "duration": info.get("duration"),
        "channel_id": info.get("channel_id"),
        "description": (info.get("description") or "")[:3000],
        "track": info.get("track"),
        "artist": info.get("artist") or info.get("creator"),
        "captions": captions,
        "chapters": [{"start": c.get("start_time"), "end": c.get("end_time"), "title": c.get("title")}
                     for c in (info.get("chapters") or [])],
        "downloaded_at": datetime.utcnow().isoformat(),
    }


def cleanup_work_dir(dest_dir: Path, keep: tuple[str, ...] = ()) -> None:
    for p in dest_dir.glob("*"):
        if p.name not in keep and p.is_file():
            try:
                os.remove(p)
            except OSError:
                pass
