#!/usr/bin/env python3
"""Timestamped YouTube caption retrieval (manual preferred, auto fallback). No Whisper / no video download."""

from __future__ import annotations

import html
import json
import re
import secrets
import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from probe import (
    MAX_DURATION_SECONDS,
    ProbeError,
    extract_youtube_video_id,
    format_duration,
    normalize_youtube_url,
)

# Persist transcript jobs for later chunk fetches.
JOB_TTL_SECONDS = int(__import__("os").environ.get("TRANSCRIPT_JOB_TTL_SECONDS", str(2 * 3600)))
CHUNK_MAX_CHARS = int(__import__("os").environ.get("TRANSCRIPT_CHUNK_MAX_CHARS", "3500"))
PREVIEW_CHARS = 400


@dataclass
class Segment:
    start: float
    end: float
    text: str


@dataclass
class ChunkMeta:
    chunk_number: int
    start: float
    end: float
    char_count: int
    segment_count: int


@dataclass
class PrepareResult:
    job_id: str
    video_id: str
    video_url: str
    title: str
    channel: str
    duration_seconds: int
    duration_readable: str
    language: str
    caption_source: str  # "manual" | "automatic"
    segment_count: int
    transcript_char_count: int
    chunk_count: int
    chunks: list[ChunkMeta]
    preview: str


def cleanup_expired_jobs(jobs_root: Path, ttl_seconds: int = JOB_TTL_SECONDS) -> int:
    """Remove expired transcript job directories. Returns number removed."""
    if not jobs_root.is_dir():
        return 0
    now = time.time()
    removed = 0
    for path in jobs_root.iterdir():
        if not path.is_dir():
            continue
        meta_path = path / "meta.json"
        try:
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                created = float(meta.get("created_ts") or path.stat().st_mtime)
            else:
                created = path.stat().st_mtime
            if now - created > ttl_seconds:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except Exception:
            # If unreadable and old, still try cleanup by mtime
            try:
                if now - path.stat().st_mtime > ttl_seconds:
                    shutil.rmtree(path, ignore_errors=True)
                    removed += 1
            except Exception:
                pass
    return removed


def _ts(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    whole = int(seconds)
    ms = int(round((seconds - whole) * 1000))
    if ms == 1000:
        whole += 1
        ms = 0
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}.{ms:03d}"
    return f"{m:02d}:{s:02d}.{ms:03d}"


def _parse_vtt_timestamp(raw: str) -> float:
    raw = raw.strip().replace(",", ".")
    parts = raw.split(":")
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + float(s)
    if len(parts) == 2:
        m, s = parts
        return int(m) * 60 + float(s)
    return float(parts[0])


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean_caption_text(text: str) -> str:
    text = html.unescape(text or "")
    text = _TAG_RE.sub("", text)
    text = text.replace("\u200b", "").replace("\xa0", " ")
    text = _WS_RE.sub(" ", text).strip()
    return text


def parse_webvtt(content: str) -> list[Segment]:
    """Parse WebVTT into segments."""
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments: list[Segment] = []
    i = 0
    # Skip header
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].strip().upper().startswith("WEBVTT"):
        i += 1
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or line.startswith("NOTE") or line.startswith("STYLE"):
            continue
        # Optional cue identifier
        if "-->" not in line:
            if i < len(lines) and "-->" in lines[i]:
                line = lines[i].strip()
                i += 1
            else:
                continue
        if "-->" not in line:
            continue
        left, right = line.split("-->", 1)
        start = _parse_vtt_timestamp(left)
        end_token = right.strip().split()[0]
        end = _parse_vtt_timestamp(end_token)
        text_lines: list[str] = []
        while i < len(lines) and lines[i].strip():
            text_lines.append(lines[i])
            i += 1
        text = _clean_caption_text(" ".join(text_lines))
        if text:
            segments.append(Segment(start=start, end=end, text=text))
    return segments


def parse_srv3_xml(content: str) -> list[Segment]:
    """Parse YouTube srv3 / timedtext XML."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return []
    segments: list[Segment] = []
    for node in root.iter("p"):
        try:
            start_ms = int(node.attrib.get("t", "0"))
            dur_ms = int(node.attrib.get("d", "0"))
        except ValueError:
            continue
        texts: list[str] = []
        if node.text:
            texts.append(node.text)
        for child in node:
            if child.text:
                texts.append(child.text)
            if child.tail:
                texts.append(child.tail)
        text = _clean_caption_text("".join(texts))
        if not text:
            continue
        start = start_ms / 1000.0
        end = start + max(dur_ms, 0) / 1000.0
        segments.append(Segment(start=start, end=end, text=text))
    return segments


def parse_json3(content: str) -> list[Segment]:
    """Parse YouTube json3 caption events."""
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return []
    events = data.get("events") or []
    segments: list[Segment] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        segs = ev.get("segs")
        if not segs:
            continue
        parts = []
        for s in segs:
            if isinstance(s, dict) and s.get("utf8"):
                parts.append(str(s["utf8"]))
        text = _clean_caption_text("".join(parts).replace("\n", " "))
        if not text:
            continue
        start_ms = int(ev.get("tStartMs") or 0)
        dur_ms = int(ev.get("dDurationMs") or 0)
        start = start_ms / 1000.0
        end = start + max(dur_ms, 0) / 1000.0
        segments.append(Segment(start=start, end=end, text=text))
    return segments


def dedupe_rolling_captions(segments: list[Segment]) -> list[Segment]:
    """Collapse YouTube auto-caption rollups that grow the same line."""
    out: list[Segment] = []
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        if not out:
            out.append(Segment(start=seg.start, end=seg.end, text=text))
            continue
        prev = out[-1]
        if text == prev.text:
            prev.end = max(prev.end, seg.end)
            continue
        # Rolling: new text extends previous
        if text.startswith(prev.text) and len(text) > len(prev.text):
            prev.text = text
            prev.end = max(prev.end, seg.end)
            continue
        # Rolling: previous already contains new (stale shorter cue)
        if prev.text.startswith(text) and len(prev.text) > len(text):
            prev.end = max(prev.end, seg.end)
            continue
        # Near-duplicate ignoring punctuation/case
        norm_a = re.sub(r"[^\w\s]", "", text.lower())
        norm_b = re.sub(r"[^\w\s]", "", prev.text.lower())
        if norm_a == norm_b:
            prev.end = max(prev.end, seg.end)
            continue
        out.append(Segment(start=seg.start, end=seg.end, text=text))
    return out


def split_into_chunks(segments: list[Segment], max_chars: int = CHUNK_MAX_CHARS) -> list[list[Segment]]:
    if not segments:
        return []
    chunks: list[list[Segment]] = []
    current: list[Segment] = []
    current_chars = 0
    for seg in segments:
        line_len = len(seg.text) + 20  # timestamp overhead
        if current and current_chars + line_len > max_chars:
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(seg)
        current_chars += line_len
    if current:
        chunks.append(current)
    return chunks


def format_segments_timestamped(segments: list[Segment]) -> str:
    lines = []
    for seg in segments:
        lines.append(f"[{_ts(seg.start)} – {_ts(seg.end)}] {seg.text}")
    return "\n".join(lines)


def _pick_caption_track(
    info: dict[str, Any], preferred: str
) -> tuple[str, str, list[dict[str, Any]]]:
    """Return (language, source, formats_list). Prefer manual over automatic."""
    preferred = (preferred or "en").strip() or "en"
    preferred_base = preferred.split("-")[0].lower()

    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    if not isinstance(manual, dict):
        manual = {}
    if not isinstance(auto, dict):
        auto = {}

    def score_lang(lang: str) -> int:
        lang_l = lang.lower()
        base = lang_l.split("-")[0]
        if lang_l == preferred.lower():
            return 300
        if base == preferred_base:
            return 200
        if preferred_base == "en" and base == "en":
            return 150
        return 0

    def best_from(block: dict[str, Any], source: str) -> tuple[str, str, list[dict[str, Any]]] | None:
        candidates: list[tuple[int, str, list[dict[str, Any]]]] = []
        for lang, formats in block.items():
            if not lang or lang == "live_chat":
                continue
            if not isinstance(formats, list) or not formats:
                continue
            sc = score_lang(str(lang))
            candidates.append((sc, str(lang), formats))
        if not candidates:
            return None
        # Prefer matching preferred language; else first available
        candidates.sort(key=lambda x: (-x[0], x[1]))
        if candidates[0][0] > 0:
            lang, formats = candidates[0][1], candidates[0][2]
            return lang, source, formats
        # No preferred match — take first alphabetical for stability when preferred missing
        lang, formats = candidates[0][1], candidates[0][2]
        return lang, source, formats

    picked = best_from(manual, "manual")
    if picked and score_lang(picked[0]) > 0:
        return picked
    # Prefer any manual over auto even if language differs? Spec says preferred language
    # with manual when available. If preferred not in manual, try preferred in auto,
    # then any manual, then any auto.
    auto_pref = best_from(auto, "automatic")
    if auto_pref and score_lang(auto_pref[0]) > 0:
        return auto_pref
    if picked:
        return picked
    if auto_pref:
        return auto_pref
    raise ProbeError(
        "captions_unavailable",
        "No captions (manual or automatic) are available for this video.",
    )


def _prefer_format(formats: list[dict[str, Any]]) -> dict[str, Any]:
    order = {"vtt": 0, "srv3": 1, "ttml": 2, "srv1": 3, "srv2": 4, "json3": 5}
    def key(fmt: dict[str, Any]) -> tuple[int, str]:
        ext = str(fmt.get("ext") or "").lower()
        return (order.get(ext, 99), ext)
    usable = [f for f in formats if f.get("url")]
    if not usable:
        raise ProbeError("captions_unavailable", "Caption track has no downloadable URL.")
    usable.sort(key=key)
    return usable[0]


def _download_text(url: str) -> str:
    import urllib.request

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "calen-video-reader/0.3"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
    for enc in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_caption_payload(content: str, ext: str) -> list[Segment]:
    ext = (ext or "").lower()
    if ext == "vtt" or content.lstrip().startswith("WEBVTT"):
        return parse_webvtt(content)
    if ext == "json3" or (content.lstrip().startswith("{") and '"events"' in content[:200]):
        return parse_json3(content)
    if ext in {"srv3", "ttml", "srv1", "srv2"} or content.lstrip().startswith("<"):
        segs = parse_srv3_xml(content)
        if segs:
            return segs
        # Some TTML still parse as XML with different tags — try VTT fallback
    segs = parse_webvtt(content)
    if segs:
        return segs
    segs = parse_json3(content)
    if segs:
        return segs
    raise ProbeError("caption_parse_failed", f"Could not parse caption format '{ext}'.")


def _fetch_validated_info(url: str) -> tuple[str, str, dict[str, Any]]:
    """Same validation rules as video_reader_probe_url (without thumbnail)."""
    video_id = extract_youtube_video_id(url)
    normalized = normalize_youtube_url(video_id)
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
    return video_id, normalized, info


def prepare_transcript(url: str, language: str, jobs_root: Path) -> PrepareResult:
    cleanup_expired_jobs(jobs_root)
    video_id, normalized, info = _fetch_validated_info(url)
    title = str(info.get("title") or "").strip() or "(untitled)"
    channel = str(info.get("channel") or info.get("uploader") or info.get("creator") or "").strip() or "(unknown)"
    duration_seconds = int(info["duration"])

    lang, source, formats = _pick_caption_track(info, language)
    fmt = _prefer_format(formats)
    ext = str(fmt.get("ext") or "vtt")
    content = _download_text(str(fmt["url"]))
    segments = dedupe_rolling_captions(_parse_caption_payload(content, ext))
    if not segments:
        raise ProbeError("captions_empty", "Captions downloaded but contained no usable text.")

    chunks = split_into_chunks(segments, CHUNK_MAX_CHARS)
    job_id = secrets.token_urlsafe(12)
    jobs_root.mkdir(parents=True, exist_ok=True)
    job_dir = jobs_root / f"tx-{job_id}"
    if job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "chunks").mkdir(parents=True, exist_ok=True)

    chunk_metas: list[ChunkMeta] = []
    for idx, chunk_segs in enumerate(chunks, start=1):
        text = format_segments_timestamped(chunk_segs)
        meta = ChunkMeta(
            chunk_number=idx,
            start=chunk_segs[0].start,
            end=chunk_segs[-1].end,
            char_count=len(text),
            segment_count=len(chunk_segs),
        )
        chunk_metas.append(meta)
        (job_dir / "chunks" / f"chunk_{idx:04d}.json").write_text(
            json.dumps(
                {
                    "chunk_number": idx,
                    "start": meta.start,
                    "end": meta.end,
                    "start_ts": _ts(meta.start),
                    "end_ts": _ts(meta.end),
                    "text": text,
                    "segments": [asdict(s) for s in chunk_segs],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    full_text = format_segments_timestamped(segments)
    preview = full_text[:PREVIEW_CHARS]
    if len(full_text) > PREVIEW_CHARS:
        preview += "…"

    meta = {
        "job_id": job_id,
        "kind": "transcript",
        "state": "transcript_ready",
        "current_stage": "transcript_ready",
        "completed_stages": ["transcript_ready"],
        "transcript_available": True,
        "transcript_chunk_count": len(chunks),
        "created_ts": time.time(),
        "updated_ts": time.time(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "expires_ts": time.time() + JOB_TTL_SECONDS,
        "video_id": video_id,
        "video_url": normalized,
        "title": title,
        "channel": channel,
        "duration_seconds": duration_seconds,
        "language": lang,
        "caption_source": source,
        "segment_count": len(segments),
        "transcript_char_count": len(full_text),
        "chunk_count": len(chunks),
        "chunks": [asdict(c) for c in chunk_metas],
        "preview": preview,
    }
    (job_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (job_dir / "segments.json").write_text(
        json.dumps([asdict(s) for s in segments], ensure_ascii=False),
        encoding="utf-8",
    )

    return PrepareResult(
        job_id=job_id,
        video_id=video_id,
        video_url=normalized,
        title=title,
        channel=channel,
        duration_seconds=duration_seconds,
        duration_readable=format_duration(duration_seconds),
        language=lang,
        caption_source=source,
        segment_count=len(segments),
        transcript_char_count=len(full_text),
        chunk_count=len(chunks),
        chunks=chunk_metas,
        preview=preview,
    )


def _job_dir(jobs_root: Path, job_id: str) -> Path:
    from jobs import resolve_job_dir

    return resolve_job_dir(jobs_root, job_id, create=False)


def get_transcript_chunk(job_id: str, chunk_number: int, jobs_root: Path) -> dict[str, Any]:
    cleanup_expired_jobs(jobs_root)
    job_dir = _job_dir(jobs_root, job_id)
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        raise ProbeError("job_not_found", f"No transcript job found for job_id '{job_id}' (missing or cleaned up).")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ProbeError("job_corrupt", "Transcript job metadata is unreadable.") from exc

    expires = float(meta.get("expires_ts") or 0)
    if expires and time.time() > expires:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise ProbeError("job_expired", f"Transcript job '{job_id}' has expired and was removed.")

    try:
        chunk_number = int(chunk_number)
    except (TypeError, ValueError) as exc:
        raise ProbeError("invalid_chunk", "chunk_number must be an integer starting at 1.") from exc
    total = int(meta.get("chunk_count") or 0)
    if chunk_number < 1 or chunk_number > total:
        raise ProbeError(
            "invalid_chunk",
            f"chunk_number {chunk_number} is out of range; this job has {total} chunk(s).",
        )

    chunk_path = job_dir / "chunks" / f"chunk_{chunk_number:04d}.json"
    if not chunk_path.is_file():
        raise ProbeError("chunk_missing", f"Chunk {chunk_number} file is missing for job '{job_id}'.")
    chunk = json.loads(chunk_path.read_text(encoding="utf-8"))
    return {
        "job_id": job_id,
        "title": meta.get("title"),
        "language": meta.get("language"),
        "caption_source": meta.get("caption_source"),
        "chunk_number": chunk_number,
        "chunk_count": total,
        "start": chunk.get("start"),
        "end": chunk.get("end"),
        "start_ts": chunk.get("start_ts"),
        "end_ts": chunk.get("end_ts"),
        "text": chunk.get("text") or "",
    }


def prepare_result_to_mcp_content(result: PrepareResult) -> list[dict[str, Any]]:
    chunk_ranges = [
        {
            "chunk_number": c.chunk_number,
            "start_ts": _ts(c.start),
            "end_ts": _ts(c.end),
            "start": c.start,
            "end": c.end,
            "char_count": c.char_count,
        }
        for c in result.chunks
    ]
    summary = {
        "job_id": result.job_id,
        "title": result.title,
        "channel": result.channel,
        "video_url": result.video_url,
        "video_id": result.video_id,
        "language": result.language,
        "caption_source": result.caption_source,
        "duration_seconds": result.duration_seconds,
        "duration_readable": result.duration_readable,
        "segment_count": result.segment_count,
        "transcript_char_count": result.transcript_char_count,
        "chunk_count": result.chunk_count,
        "chunk_ranges": chunk_ranges,
        "preview": result.preview,
        "job_ttl_seconds": JOB_TTL_SECONDS,
        "notes": "YouTube captions only (manual preferred, automatic fallback). No Whisper / no video download.",
    }
    text = (
        f"Prepared transcript job `{result.job_id}`\n"
        f"Title: {result.title}\n"
        f"Language: {result.language} ({result.caption_source})\n"
        f"Duration: {result.duration_readable}\n"
        f"Segments: {result.segment_count} | Chars: {result.transcript_char_count} | Chunks: {result.chunk_count}\n"
        f"Use video_reader_get_transcript_chunk with job_id and chunk_number (1..{result.chunk_count}).\n\n"
        f"Preview:\n{result.preview}\n\n"
        f"{json.dumps(summary, ensure_ascii=False, indent=2)}"
    )
    return [{"type": "text", "text": text}]


def chunk_result_to_mcp_content(data: dict[str, Any]) -> list[dict[str, Any]]:
    text = (
        f"Transcript chunk {data['chunk_number']}/{data['chunk_count']} — {data.get('title')}\n"
        f"Time: {data.get('start_ts')} – {data.get('end_ts')}\n"
        f"Language: {data.get('language')} ({data.get('caption_source')})\n\n"
        f"{data.get('text')}"
    )
    return [{"type": "text", "text": text}]


def transcript_error_to_mcp_content(tool: str, exc: ProbeError) -> list[dict[str, Any]]:
    payload = {"ok": False, "error_code": exc.code, "error": exc.message, "tool": tool}
    return [
        {
            "type": "text",
            "text": f"{tool} failed [{exc.code}]: {exc.message}\n\n"
            + json.dumps(payload, ensure_ascii=False, indent=2),
        }
    ]
