#!/usr/bin/env python3
"""YouTube URL probe — metadata + thumbnail only (no video download / transcription)."""

from __future__ import annotations

import base64
import json
import re
import secrets
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

MAX_DURATION_SECONDS = 20 * 60  # 20 minutes


class ProbeError(Exception):
    """User-facing probe failure with a stable error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class ProbeResult:
    job_id: str
    video_url: str
    video_id: str
    title: str
    channel: str
    duration_seconds: int
    duration_readable: str
    captions_available: bool
    caption_languages: list[str]
    thumbnail_b64: str
    thumbnail_mime: str
    thumbnail_path: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def extract_youtube_video_id(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        raise ProbeError("missing_url", "A public YouTube video URL is required.")

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]

    allowed = {"youtube.com", "youtu.be", "m.youtube.com", "music.youtube.com"}
    if host not in allowed and not host.endswith(".youtube.com"):
        raise ProbeError(
            "unsupported_site",
            f"Unsupported site '{host or 'unknown'}'. Only public YouTube video URLs are accepted in this milestone.",
        )

    path = parsed.path or ""
    qs = parse_qs(parsed.query)

    # Reject playlists / feeds early when URL is clearly not a single watch page.
    if "/playlist" in path or path.rstrip("/").endswith("/playlists"):
        raise ProbeError("playlist_not_supported", "Playlists are not supported in this milestone. Provide a single video URL.")
    if "list=" in parsed.query and "v=" not in parsed.query and "youtu.be" not in host:
        # playlist-only URL
        raise ProbeError("playlist_not_supported", "Playlists are not supported in this milestone. Provide a single video URL.")

    video_id = ""
    if host in {"youtu.be", "www.youtu.be"}:
        video_id = path.strip("/").split("/")[0]
    elif "/shorts/" in path:
        video_id = path.split("/shorts/")[1].split("/")[0]
    elif "/embed/" in path:
        video_id = path.split("/embed/")[1].split("/")[0]
    elif "/live/" in path:
        raise ProbeError("livestream_not_supported", "Livestream URLs are not supported in this milestone.")
    elif "v" in qs:
        video_id = qs["v"][0]
    elif path.startswith("/watch"):
        video_id = (qs.get("v") or [""])[0]

    if not video_id or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ProbeError(
            "invalid_youtube_url",
            "Could not parse a YouTube video ID. Use a normal watch URL such as https://www.youtube.com/watch?v=VIDEO_ID",
        )

    return video_id


def normalize_youtube_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _caption_languages(info: dict[str, Any]) -> list[str]:
    langs: set[str] = set()
    for key in ("subtitles", "automatic_captions"):
        block = info.get(key) or {}
        if isinstance(block, dict):
            for lang in block.keys():
                if lang and lang != "live_chat":
                    langs.add(str(lang))
    return sorted(langs)


def _detect_image_mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def _download_thumbnail(urls: list[str], dest: Path) -> tuple[bytes, str]:
    import urllib.error
    import urllib.request

    last_err = "no thumbnail URLs"
    best: tuple[bytes, str] | None = None
    best_rank = -1
    for url in urls:
        if not url:
            continue
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "calen-video-reader/0.2"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if not data:
                last_err = "empty thumbnail body"
                continue
            mime = _detect_image_mime(data)
            if mime == "application/octet-stream":
                if ctype.startswith("image/"):
                    mime = ctype
                else:
                    last_err = f"unrecognized image bytes from {url}"
                    continue
            rank = 2 if mime in {"image/jpeg", "image/png"} else 1 if mime == "image/gif" else 0
            if rank > best_rank:
                best = (data, mime)
                best_rank = rank
            if rank >= 2:
                break
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            continue
    if best is None:
        raise ProbeError("thumbnail_fetch_failed", f"Could not download video thumbnail: {last_err}")
    dest.write_bytes(best[0])
    return best


def probe_youtube_url(url: str, jobs_root: Path) -> ProbeResult:
    """Probe a single public YouTube video. Creates a temp job dir and cleans it up."""
    video_id = extract_youtube_video_id(url)
    normalized = normalize_youtube_url(video_id)
    job_id = secrets.token_urlsafe(12)
    jobs_root.mkdir(parents=True, exist_ok=True)
    job_dir = Path(tempfile.mkdtemp(prefix=f"job-{job_id}-", dir=str(jobs_root)))

    try:
        try:
            import yt_dlp  # type: ignore
        except ImportError as exc:
            raise ProbeError("dependency_missing", "yt-dlp is not installed in the server image.") from exc

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": False,
            "writesubtitles": False,
            "writeautomaticsub": False,
            # Metadata only — never download media streams.
            "socket_timeout": 30,
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(normalized, download=False)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            low = msg.lower()
            if "private" in low:
                raise ProbeError("private_video", "This video is private and cannot be probed.") from exc
            if "age" in low or "confirm your age" in low or "inappropriate" in low:
                raise ProbeError("age_restricted", "Age-restricted videos are not supported in this milestone.") from exc
            if "live event" in low or "is live" in low or "premiere" in low:
                raise ProbeError("livestream_not_supported", "Livestreams / premieres are not supported in this milestone.") from exc
            raise ProbeError("probe_failed", f"Failed to probe YouTube URL: {msg}") from exc

        if not isinstance(info, dict):
            raise ProbeError("probe_failed", "YouTube returned unexpected metadata.")

        # Playlist / multi-entry rejection
        if info.get("_type") == "playlist" or info.get("entries") is not None:
            raise ProbeError("playlist_not_supported", "Playlists are not supported in this milestone.")

        if info.get("is_live") is True or info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
            raise ProbeError("livestream_not_supported", "Livestreams are not supported in this milestone.")

        availability = str(info.get("availability") or "").lower()
        if availability in {"private", "premium_private"}:
            raise ProbeError("private_video", "This video is private and cannot be probed.")
        if availability in {"needs_auth", "subscriber_only", "premium_only"}:
            raise ProbeError("private_video", f"This video is not publicly available ({availability}).")

        age_limit = info.get("age_limit")
        try:
            if age_limit is not None and int(age_limit) >= 18:
                raise ProbeError("age_restricted", "Age-restricted videos are not supported in this milestone.")
        except (TypeError, ValueError):
            pass

        duration = info.get("duration")
        if duration is None:
            raise ProbeError("duration_unknown", "Could not determine video duration; refusing to proceed.")
        try:
            duration_seconds = int(duration)
        except (TypeError, ValueError) as exc:
            raise ProbeError("duration_unknown", "Could not parse video duration.") from exc

        if duration_seconds <= 0:
            raise ProbeError("duration_unknown", "Video duration is missing or zero.")
        if duration_seconds > MAX_DURATION_SECONDS:
            raise ProbeError(
                "duration_too_long",
                f"Video is {format_duration(duration_seconds)} ({duration_seconds}s); "
                f"maximum allowed in this milestone is {format_duration(MAX_DURATION_SECONDS)} "
                f"({MAX_DURATION_SECONDS}s).",
            )

        title = str(info.get("title") or "").strip() or "(untitled)"
        channel = str(info.get("channel") or info.get("uploader") or info.get("creator") or "").strip() or "(unknown)"
        caption_langs = _caption_languages(info)
        captions_available = len(caption_langs) > 0

        thumb_urls: list[str] = []
        if info.get("thumbnail"):
            thumb_urls.append(str(info["thumbnail"]))
        for t in info.get("thumbnails") or []:
            if isinstance(t, dict) and t.get("url"):
                thumb_urls.append(str(t["url"]))
        # Prefer higher-res first: yt-dlp usually lists ascending; reverse unique
        ordered: list[str] = []
        for u in reversed(thumb_urls):
            if u not in ordered:
                ordered.append(u)
        for u in (
            f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
            f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
        ):
            if u not in ordered:
                ordered.append(u)

        thumb_file = job_dir / "thumbnail.bin"
        thumb_bytes, thumb_mime = _download_thumbnail(ordered, thumb_file)
        # Prefer standard image/jpeg or image/png for MCP clients
        if thumb_mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            raise ProbeError("thumbnail_fetch_failed", f"Thumbnail MIME type unsupported: {thumb_mime}")

        # Persist a small JSON sidecar for debugging (still cleaned up with job dir)
        (job_dir / "probe.json").write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "video_id": video_id,
                    "title": title,
                    "probed_at": datetime.now(timezone.utc).isoformat(),
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        return ProbeResult(
            job_id=job_id,
            video_url=normalized,
            video_id=video_id,
            title=title,
            channel=channel,
            duration_seconds=duration_seconds,
            duration_readable=format_duration(duration_seconds),
            captions_available=captions_available,
            caption_languages=caption_langs,
            thumbnail_b64=base64.b64encode(thumb_bytes).decode("ascii"),
            thumbnail_mime=thumb_mime,
            thumbnail_path=str(thumb_file),
            extras={
                "webpage_url": str(info.get("webpage_url") or normalized),
                "availability": availability or "public",
            },
        )
    finally:
        # Safe cleanup: remove the temporary per-job directory after probe completes.
        shutil.rmtree(job_dir, ignore_errors=True)


def probe_result_to_mcp_content(result: ProbeResult) -> list[dict[str, Any]]:
    visual_only_warning = (
        "No transcript captions are available. Visual evidence can be analyzed, but spoken "
        "dialogue and other audio content are not analyzed."
    )
    summary = {
        "job_id": result.job_id,
        "video_url": result.video_url,
        "video_id": result.video_id,
        "title": result.title,
        "channel": result.channel,
        "duration_seconds": result.duration_seconds,
        "duration_readable": result.duration_readable,
        "captions_available": result.captions_available,
        "caption_languages": result.caption_languages,
        "thumbnail_mime": result.thumbnail_mime,
        "notes": "Metadata + thumbnail only; no video download, frames, or transcription in this milestone.",
    }
    if not result.captions_available:
        summary.update(
            {
                "analysis_mode": "visual_only_available",
                "spoken_dialogue_analyzed": False,
                "recommended_next_step": {
                    "tool": "video_reader_prepare_frames",
                    "arguments": {
                        "url": result.video_url,
                        "frame_mode": "combined",
                    },
                },
                "warning": visual_only_warning,
            }
        )
    text = (
        f"Probed YouTube video `{result.video_id}`\n"
        f"Title: {result.title}\n"
        f"Channel: {result.channel}\n"
        f"Duration: {result.duration_readable} ({result.duration_seconds}s)\n"
        f"Captions: {'yes' if result.captions_available else 'no'}"
        + (f" ({', '.join(result.caption_languages)})" if result.caption_languages else "")
        + f"\nJob ID: {result.job_id}\n"
        + f"URL: {result.video_url}\n\n"
        + (f"Warning: {visual_only_warning}\n\n" if not result.captions_available else "")
        + f"{json.dumps(summary, ensure_ascii=False, indent=2)}"
    )
    return [
        {"type": "text", "text": text},
        {
            "type": "image",
            "mimeType": result.thumbnail_mime,
            "data": result.thumbnail_b64,
        },
    ]


def probe_error_to_mcp_content(exc: ProbeError) -> list[dict[str, Any]]:
    payload = {
        "ok": False,
        "error_code": exc.code,
        "error": exc.message,
        "supported": {
            "sites": ["youtube.com", "youtu.be"],
            "max_duration_seconds": MAX_DURATION_SECONDS,
            "rejects": [
                "playlists",
                "livestreams",
                "private videos",
                "age-restricted videos",
                "non-YouTube sites",
                "videos longer than 20 minutes",
            ],
        },
    }
    return [
        {
            "type": "text",
            "text": f"video_reader_probe_url failed [{exc.code}]: {exc.message}\n\n"
            + json.dumps(payload, ensure_ascii=False, indent=2),
        }
    ]
