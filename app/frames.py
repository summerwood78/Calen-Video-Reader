#!/usr/bin/env python3
"""YouTube frame extraction: download ≤720p video, select frames, batch as MCP ImageContent."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from jobs import (
    STORAGE_LIMIT_BYTES,
    JobMeta,
    assert_storage_available,
    cleanup_expired_jobs,
    dir_byte_size,
    load_meta,
    mark_failed,
    release_heavy,
    require_job,
    resolve_job_dir,
    save_meta,
    touch_new_job,
    try_acquire_heavy,
    validate_job_id,
)
from probe import (
    MAX_DURATION_SECONDS,
    ProbeError,
    format_duration,
)
from transcript import _fetch_validated_info, _ts

MAX_FRAMES = 48
TARGET_MIN_FRAMES = 12
TARGET_MAX_FRAMES = 30
BATCH_SIZE = 5
LONG_EDGE = 1280
JPEG_QUALITY = 80
PHRASE_PATTERNS = [
    r"\bclick here\b",
    r"\bclick on\b",
    r"\bselect this\b",
    r"\bselect the\b",
    r"\btype this\b",
    r"\benter this\b",
    r"\bopen settings\b",
    r"\bgo to\b",
    r"\byou should see\b",
    r"\bturn on\b",
    r"\bturn off\b",
    r"\benable\b",
    r"\bdisable\b",
    r"\bchoose\b",
    r"\bpress\b",
    r"\blook at\b",
    r"\bas you can see\b",
]
PHRASE_RE = re.compile("|".join(PHRASE_PATTERNS), re.IGNORECASE)


@dataclass
class FrameRecord:
    index: int
    timestamp: float
    timestamp_readable: str
    reason: str
    source_method: str
    filename: str
    mime_type: str
    on_demand: bool = False
    phash: str = ""


def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def ffmpeg_available() -> bool:
    try:
        r = _run(["ffmpeg", "-version"], timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def average_hash(image_path: Path, size: int = 8) -> str:
    """Simple average hash using Pillow (no upscaling)."""
    from PIL import Image

    with Image.open(image_path) as im:
        im = im.convert("L").resize((size, size), Image.Resampling.BILINEAR)
        pixels = list(im.getdata())
    avg = sum(pixels) / len(pixels)
    bits = "".join("1" if p >= avg else "0" for p in pixels)
    # hex
    return f"{int(bits, 2):0{size * size // 4}x}"


def hamming(a: str, b: str) -> int:
    """Bit Hamming distance between two hex average-hash strings."""
    if len(a) != len(b):
        return 64
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return sum(x != y for x, y in zip(a, b))


def resize_frame(src: Path, dest: Path, long_edge: int = LONG_EDGE) -> str:
    from PIL import Image

    with Image.open(src) as im:
        w, h = im.size
        scale = min(1.0, float(long_edge) / float(max(w, h)))
        if scale < 1.0:
            nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        # Prefer JPEG
        dest = dest.with_suffix(".jpg")
        rgb = im.convert("RGB")
        rgb.save(dest, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        return "image/jpeg"


def select_timestamps(
    duration: float,
    frame_mode: str,
    transcript_segments: list[dict[str, Any]] | None,
) -> list[tuple[float, str, str]]:
    """Return list of (timestamp, reason, source_method)."""
    duration = max(0.1, float(duration))
    selected: list[tuple[float, str, str]] = []

    def add(ts: float, reason: str, method: str) -> None:
        ts = max(0.0, min(max(0.0, duration - 0.35), ts))
        selected.append((round(ts, 3), reason, method))

    # Interval safety frames
    if frame_mode in {"interval", "combined", "smart"}:
        # Aim for ~1 frame / 8–15s depending on length
        interval = max(3.0, min(15.0, duration / 12.0))
        t = 0.0
        while t < duration:
            add(t, f"interval every ~{interval:.1f}s", "interval")
            t += interval
        add(max(0.0, duration - 0.5), "end safety frame", "interval")

    # Scene-change candidates via ffmpeg are filled later; placeholder density
    if frame_mode in {"smart", "combined"}:
        # evenly spaced scene candidates (actual scene detect in extract)
        for i in range(8):
            add(duration * (i + 0.5) / 8.0, "scene-change candidate", "scene_change")

    # Transcript phrase cues
    if frame_mode in {"smart", "combined"} and transcript_segments:
        for seg in transcript_segments:
            text = str(seg.get("text") or "")
            if PHRASE_RE.search(text):
                start = float(seg.get("start") or 0.0)
                add(start, f"transcript phrase: {text[:80]}", "transcript_phrase")
                add(min(max(0.0, duration - 0.35), start + 1.0), f"phrase follow-up: {text[:60]}", "transcript_phrase")

    # Always include start
    add(0.0, "start frame", "fallback")

    # Deduplicate timestamps within 0.4s keeping priority: phrase > scene > interval > fallback
    priority = {"transcript_phrase": 0, "scene_change": 1, "interval": 2, "fallback": 3}
    selected.sort(key=lambda x: (x[0], priority.get(x[2], 9)))
    merged: list[tuple[float, str, str]] = []
    for item in selected:
        if merged and abs(merged[-1][0] - item[0]) < 0.45:
            # keep higher priority (lower number)
            if priority.get(item[2], 9) < priority.get(merged[-1][2], 9):
                merged[-1] = item
            continue
        merged.append(item)

    # Cap to TARGET_MAX then MAX_FRAMES
    if len(merged) > TARGET_MAX_FRAMES:
        # Keep phrase + evenly sample the rest
        phrases = [m for m in merged if m[2] == "transcript_phrase"]
        others = [m for m in merged if m[2] != "transcript_phrase"]
        need = max(0, TARGET_MAX_FRAMES - len(phrases))
        if need and others:
            step = max(1, len(others) / need)
            sampled = [others[int(i * step)] for i in range(need)]
        else:
            sampled = []
        merged = sorted(phrases + sampled, key=lambda x: x[0])[:TARGET_MAX_FRAMES]

    if len(merged) > MAX_FRAMES:
        merged = merged[:MAX_FRAMES]

    if len(merged) < TARGET_MIN_FRAMES and duration > 1:
        # Fill with evenly spaced fallbacks
        n = TARGET_MIN_FRAMES - len(merged)
        for i in range(n):
            add(duration * (i + 1) / (n + 1), "fill to minimum", "fallback")
        selected = merged + [s for s in selected if s not in merged]
        # re-merge briefly
        selected.sort(key=lambda x: x[0])
        merged = []
        for item in selected:
            if merged and abs(merged[-1][0] - item[0]) < 0.45:
                continue
            merged.append(item)
            if len(merged) >= TARGET_MIN_FRAMES:
                # allow continue to keep phrases already present
                pass
        merged = merged[:MAX_FRAMES]

    return merged


def detect_scene_timestamps(video_path: Path, duration: float, limit: int = 16) -> list[float]:
    """Use ffmpeg scene filter to find cut points."""
    # Output scene scores to stdout via showinfo is messy; use fps+select
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "frame=pkt_pts_time:frame_tags=lavfi.scene_score",
        "-of",
        "csv=p=0",
        "-f",
        "lavfi",
        f"movie={video_path},select=gt(scene\\,0.25)",
    ]
    # Alternative simpler approach: extract at 1fps and we'll phash later.
    # Scene detect via ffmpeg filter writing timestamps:
    out_txt = video_path.parent / "scenes.txt"
    filt = "select='gt(scene,0.3)',showinfo"
    cmd2 = [
        "ffmpeg",
        "-hide_banner",
        "-i",
        str(video_path),
        "-vf",
        filt,
        "-f",
        "null",
        "-",
    ]
    try:
        r = _run(cmd2, timeout=300)
        times: list[float] = []
        for line in (r.stderr or "").splitlines():
            if "pts_time:" in line:
                m = re.search(r"pts_time:([0-9.]+)", line)
                if m:
                    times.append(float(m.group(1)))
        times = [t for t in times if 0 <= t <= duration]
        # unique ~0.5s
        uniq: list[float] = []
        for t in times:
            if not uniq or abs(uniq[-1] - t) >= 0.5:
                uniq.append(t)
        return uniq[:limit]
    except Exception:
        return []


def download_video_720p(url: str, dest: Path) -> Path:
    """Download best video ≤720p (video-only preferred)."""
    import yt_dlp  # type: ignore

    dest.parent.mkdir(parents=True, exist_ok=True)
    outtmpl = str(dest.with_suffix("")) + ".%(ext)s"
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "bestvideo[height<=720][ext=mp4]/bestvideo[height<=720]/best[height<=720]/best",
        "outtmpl": outtmpl,
        "socket_timeout": 30,
        "retries": 3,
        # no audio needed
        "postprocessors": [],
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if isinstance(info, dict) and info.get("requested_downloads"):
            path = Path(info["requested_downloads"][0]["filepath"])
        else:
            # find file
            matches = list(dest.parent.glob(dest.stem + ".*"))
            matches = [m for m in matches if m.suffix.lower() in {".mp4", ".webm", ".mkv", ".mov"}]
            if not matches:
                raise ProbeError("download_failed", "Video download completed but file not found.")
            path = matches[0]
    final = dest.with_suffix(path.suffix)
    if path.resolve() != final.resolve():
        path.replace(final)
    return final


def extract_frame_at(video_path: Path, timestamp: float, out_path: Path) -> Path:
    """Extract one frame; retries earlier timestamps when near EOF."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".raw.png")
    final = out_path.with_suffix(".jpg")
    # Metadata duration can slightly exceed the last decodable frame.
    candidates = [max(0.0, float(timestamp))]
    for delta in (0.25, 0.5, 1.0, 2.0):
        earlier = max(0.0, float(timestamp) - delta)
        if earlier not in candidates:
            candidates.append(earlier)
    if 0.0 not in candidates:
        candidates.append(0.0)

    last_err = ""
    for ts in candidates:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-y",
            str(tmp),
        ]
        r = _run(cmd, timeout=60)
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            resize_frame(tmp, final)
            try:
                tmp.unlink()
            except OSError:
                pass
            if final.exists():
                return final
            last_err = f"Resized frame missing at t={ts:.3f}"
        else:
            last_err = (r.stderr or "").strip()[-200:] or f"ffmpeg rc={r.returncode} at t={ts:.3f}"
    raise ProbeError(
        "frame_extract_failed",
        f"FFmpeg failed near t={float(timestamp):.3f}: {last_err}",
    )


def load_transcript_segments(job_dir: Path) -> list[dict[str, Any]]:
    seg_path = job_dir / "segments.json"
    if not seg_path.is_file():
        return []
    try:
        data = json.loads(seg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _batch_frames(records: list[FrameRecord], batch_size: int = BATCH_SIZE) -> list[list[FrameRecord]]:
    return [records[i : i + batch_size] for i in range(0, len(records), batch_size)]


def run_frame_extraction(jobs_root: Path, job_id: str) -> JobMeta:
    """Heavy path: download + extract. Caller must hold heavy lock."""
    job_dir, meta = require_job(jobs_root, job_id)
    try:
        if not ffmpeg_available():
            raise ProbeError("ffmpeg_missing", "FFmpeg is not available in the container.")

        meta.state = "downloading_video"
        meta.current_stage = "downloading_video"
        meta.progress_percent = 5
        save_meta(job_dir, meta)

        assert_storage_available(jobs_root, estimated_add=200 * 1024 * 1024)
        source = job_dir / "source.mp4"
        # may already exist
        if not source.exists():
            # find any source.*
            existing = list(job_dir.glob("source.*"))
            if existing:
                source = existing[0]
            else:
                video_url = meta.video_url
                if not video_url:
                    raise ProbeError("missing_url", "Job has no video_url for download.")
                source = download_video_720p(video_url, source)

        meta.source_video_path = str(source.name)
        meta.source_video_available = True
        meta.completed_stages = list(dict.fromkeys(meta.completed_stages + ["downloading_video"]))
        meta.state = "extracting_frames"
        meta.current_stage = "extracting_frames"
        meta.progress_percent = 35
        save_meta(job_dir, meta)

        duration = float(meta.duration_seconds or 0)
        if duration <= 0:
            # probe duration via ffprobe
            r = _run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(source),
                ],
                timeout=30,
            )
            duration = float((r.stdout or "0").strip() or 0)
            meta.duration_seconds = int(duration)

        frame_mode = meta.frame_mode or "combined"
        segments = load_transcript_segments(job_dir)
        picks = select_timestamps(duration, frame_mode, segments)

        # Merge real scene cuts
        if frame_mode in {"smart", "combined"}:
            scenes = detect_scene_timestamps(source, duration)
            for t in scenes:
                picks.append((round(t, 3), "ffmpeg scene change", "scene_change"))
            # re-dedupe by time
            picks.sort(key=lambda x: x[0])
            dedup: list[tuple[float, str, str]] = []
            for p in picks:
                if dedup and abs(dedup[-1][0] - p[0]) < 0.45:
                    continue
                dedup.append(p)
            picks = dedup[:MAX_FRAMES]

        frames_dir = job_dir / "frames"
        frames_dir.mkdir(exist_ok=True)
        records: list[FrameRecord] = []
        hashes: list[str] = []
        duplicates = 0

        for i, (ts, reason, method) in enumerate(picks, start=1):
            raw_name = f"frame_{i:04d}"
            out = frames_dir / f"{raw_name}.jpg"
            try:
                final = extract_frame_at(source, ts, out)
            except ProbeError:
                continue
            ph = average_hash(final)
            # drop near-duplicates (hamming <= 5) unless transcript_phrase
            if method != "transcript_phrase":
                if any(hamming(ph, h) <= 5 for h in hashes):
                    duplicates += 1
                    try:
                        final.unlink()
                    except OSError:
                        pass
                    continue
            hashes.append(ph)
            rec = FrameRecord(
                index=len(records) + 1,
                timestamp=ts,
                timestamp_readable=_ts(ts),
                reason=reason,
                source_method=method,
                filename=final.name,
                mime_type="image/jpeg",
                phash=ph,
            )
            records.append(rec)
            meta.progress_percent = 35 + int(55 * len(records) / max(1, len(picks)))
            if len(records) % 3 == 0:
                save_meta(job_dir, meta)

        # Ensure minimum frames if over-deduped
        if len(records) < min(TARGET_MIN_FRAMES, max(1, int(duration // 10))):
            for ts in [0.0, duration * 0.25, duration * 0.5, duration * 0.75, max(0.0, duration - 0.5)]:
                if len(records) >= TARGET_MIN_FRAMES:
                    break
                if any(abs(r.timestamp - ts) < 0.5 for r in records):
                    continue
                idx = len(records) + 1
                out = frames_dir / f"frame_{idx:04d}.jpg"
                try:
                    final = extract_frame_at(source, ts, out)
                    ph = average_hash(final)
                    records.append(
                        FrameRecord(
                            index=idx,
                            timestamp=round(ts, 3),
                            timestamp_readable=_ts(ts),
                            reason="post-dedupe fill",
                            source_method="fallback",
                            filename=final.name,
                            mime_type="image/jpeg",
                            phash=ph,
                        )
                    )
                except Exception:
                    continue

        # Reindex
        for i, rec in enumerate(records, start=1):
            rec.index = i

        batches = _batch_frames(records, BATCH_SIZE)
        batch_meta = []
        for bi, batch in enumerate(batches, start=1):
            batch_meta.append(
                {
                    "batch_number": bi,
                    "start": batch[0].timestamp,
                    "end": batch[-1].timestamp,
                    "start_ts": batch[0].timestamp_readable,
                    "end_ts": batch[-1].timestamp_readable,
                    "frame_indices": [f.index for f in batch],
                    "frame_count": len(batch),
                }
            )

        (job_dir / "frames.json").write_text(
            json.dumps([asdict(r) for r in records], indent=2),
            encoding="utf-8",
        )
        (job_dir / "frame_batches.json").write_text(json.dumps(batch_meta, indent=2), encoding="utf-8")

        meta.frames_available = True
        meta.frame_count = len(records)
        meta.frame_batch_count = len(batches)
        meta.duplicates_removed = duplicates
        meta.state = "frames_ready"
        meta.current_stage = "frames_ready"
        meta.completed_stages = list(
            dict.fromkeys(meta.completed_stages + ["extracting_frames", "frames_ready"])
        )
        meta.progress_percent = 100
        meta.extras["frame_batches"] = batch_meta
        meta.extras["selected_timestamps"] = [
            {"timestamp": r.timestamp, "timestamp_readable": r.timestamp_readable, "reason": r.reason, "source_method": r.source_method}
            for r in records
        ]
        save_meta(job_dir, meta)
        return meta
    except ProbeError as exc:
        mark_failed(job_dir, meta, exc.code, exc.message)
        raise
    except Exception as exc:  # noqa: BLE001
        mark_failed(job_dir, meta, "frame_extract_failed", str(exc))
        raise ProbeError("frame_extract_failed", str(exc)) from exc


def prepare_frames_summary(meta: JobMeta) -> list[dict[str, Any]]:
    selected = meta.extras.get("selected_timestamps") or []
    batches = meta.extras.get("frame_batches") or []
    transcript_available = bool(meta.transcript_available or meta.transcript_chunk_count)
    visual_only_warning = (
        "No transcript captions are available. Visual evidence can be analyzed, but spoken "
        "dialogue and other audio content are not analyzed."
    )
    summary = {
        "job_id": meta.job_id,
        "title": meta.title,
        "video_id": meta.video_id,
        "duration_seconds": meta.duration_seconds,
        "duration_readable": format_duration(meta.duration_seconds),
        "state": meta.state,
        "frame_mode": meta.frame_mode,
        "total_selected_frames": meta.frame_count,
        "total_frame_batches": meta.frame_batch_count,
        "selected_timestamps": selected,
        "batch_ranges": [
            {
                "batch_number": b.get("batch_number"),
                "start_ts": b.get("start_ts"),
                "end_ts": b.get("end_ts"),
                "frame_count": b.get("frame_count"),
            }
            for b in batches
        ],
        "duplicates_removed": meta.duplicates_removed,
        "expires_at": meta.to_dict().get("expires_at"),
        "notes": "Call video_reader_get_frame_batch for ImageContent. Poll video_reader_get_job_status if state=processing.",
    }
    if not transcript_available:
        summary.update(
            {
                "analysis_mode": "visual_only",
                "spoken_dialogue_analyzed": False,
                "warning": visual_only_warning,
            }
        )
    text = (
        f"Frame preparation for job `{meta.job_id}` — state={meta.state}\n"
        f"Title: {meta.title}\n"
        f"Frames: {meta.frame_count} in {meta.frame_batch_count} batches "
        f"(duplicates removed: {meta.duplicates_removed})\n\n"
        + (f"Warning: {visual_only_warning}\n\n" if not transcript_available else "")
        + f"{json.dumps(summary, ensure_ascii=False, indent=2)}"
    )
    return [{"type": "text", "text": text}]


def get_frame_batch_content(jobs_root: Path, job_id: str, batch_number: int) -> list[dict[str, Any]]:
    job_dir, meta = require_job(jobs_root, job_id)
    if meta.state in {"queued", "probing", "downloading_video", "extracting_frames", "processing"}:
        raise ProbeError("processing_not_finished", f"Frame extraction not finished (state={meta.state}).")
    if meta.state == "failed":
        raise ProbeError(meta.failure_code or "failed_extraction", meta.failure_message or "Extraction failed.")
    if not meta.frames_available:
        raise ProbeError("frames_unavailable", "No frames available for this job.")

    batches = json.loads((job_dir / "frame_batches.json").read_text(encoding="utf-8"))
    frames = json.loads((job_dir / "frames.json").read_text(encoding="utf-8"))
    by_idx = {int(f["index"]): f for f in frames}
    try:
        batch_number = int(batch_number)
    except (TypeError, ValueError) as exc:
        raise ProbeError("invalid_batch", "batch_number must be an integer >= 1.") from exc
    if batch_number < 1 or batch_number > len(batches):
        raise ProbeError("invalid_batch", f"batch_number out of range 1..{len(batches)}.")
    batch = batches[batch_number - 1]
    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": json.dumps(
                {
                    "job_id": job_id,
                    "title": meta.title,
                    "batch_number": batch_number,
                    "batch_count": len(batches),
                    "start_ts": batch.get("start_ts"),
                    "end_ts": batch.get("end_ts"),
                    "frames": [
                        {
                            "index": i,
                            "timestamp": by_idx[i]["timestamp"],
                            "timestamp_readable": by_idx[i]["timestamp_readable"],
                            "reason": by_idx[i]["reason"],
                            "source_method": by_idx[i]["source_method"],
                        }
                        for i in batch["frame_indices"]
                        if i in by_idx
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
        }
    ]
    for i in batch["frame_indices"]:
        fr = by_idx[i]
        path = job_dir / "frames" / fr["filename"]
        if not path.is_file():
            continue
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        content.append(
            {
                "type": "text",
                "text": f"Frame {fr['index']} @ {fr['timestamp_readable']} — {fr['reason']} ({fr['source_method']})",
            }
        )
        content.append({"type": "image", "mimeType": fr.get("mime_type") or "image/jpeg", "data": data})
    return content


def get_frames_near_timestamp(
    jobs_root: Path,
    job_id: str,
    timestamp_seconds: float,
    window_seconds: float = 5.0,
    frame_count: int = 5,
) -> list[dict[str, Any]]:
    job_dir, meta = require_job(jobs_root, job_id)
    if not meta.source_video_available:
        # try locate
        sources = list(job_dir.glob("source.*"))
        if not sources:
            raise ProbeError(
                "source_video_missing",
                "Temporary source video has expired or been cleaned up; cannot extract on-demand frames.",
            )
        source = sources[0]
    else:
        source = job_dir / meta.source_video_path
        if not source.is_file():
            sources = list(job_dir.glob("source.*"))
            if not sources:
                raise ProbeError(
                    "source_video_missing",
                    "Temporary source video has expired or been cleaned up; cannot extract on-demand frames.",
                )
            source = sources[0]

    duration = float(meta.duration_seconds or 0) or 1.0
    window_seconds = max(1.0, min(30.0, float(window_seconds)))
    frame_count = max(1, min(10, int(frame_count)))
    center = max(0.0, min(duration, float(timestamp_seconds)))
    start = max(0.0, center - window_seconds)
    end = min(duration, center + window_seconds)
    if end <= start:
        end = min(duration, start + 1.0)
    times = []
    if frame_count == 1:
        times = [center]
    else:
        for i in range(frame_count):
            times.append(start + (end - start) * i / (frame_count - 1))

    frames_dir = job_dir / "frames"
    frames_dir.mkdir(exist_ok=True)
    existing = []
    if (job_dir / "frames.json").is_file():
        existing = json.loads((job_dir / "frames.json").read_text(encoding="utf-8"))
    next_index = max([int(f.get("index") or 0) for f in existing] or [0]) + 1

    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": json.dumps(
                {
                    "job_id": job_id,
                    "title": meta.title,
                    "center_timestamp": center,
                    "window_seconds": window_seconds,
                    "requested_count": frame_count,
                    "label": "on_demand",
                },
                indent=2,
            ),
        }
    ]
    hashes: list[str] = []
    kept = 0
    new_records = []
    for t in times:
        out = frames_dir / f"ondemand_{next_index:04d}.jpg"
        try:
            final = extract_frame_at(source, t, out)
            ph = average_hash(final)
            if any(hamming(ph, h) <= 4 for h in hashes):
                # try slight offset
                kept_local = False
                for delta in (0.35, -0.35, 0.7, -0.7):
                    t2 = max(0.0, min(max(0.0, duration - 0.35), t + delta))
                    final = extract_frame_at(source, t2, out)
                    ph = average_hash(final)
                    if all(hamming(ph, h) > 4 for h in hashes):
                        t = t2
                        kept_local = True
                        break
                if not kept_local:
                    try:
                        final.unlink()
                    except OSError:
                        pass
                    continue
            hashes.append(ph)
            rec = {
                "index": next_index,
                "timestamp": round(t, 3),
                "timestamp_readable": _ts(t),
                "reason": f"on_demand near {center:.2f}s",
                "source_method": "on_demand",
                "filename": final.name,
                "mime_type": "image/jpeg",
                "on_demand": True,
                "phash": ph,
            }
            new_records.append(rec)
            content.append(
                {
                    "type": "text",
                    "text": f"On-demand frame {next_index} @ {_ts(t)} — near {center:.2f}s",
                }
            )
            content.append(
                {
                    "type": "image",
                    "mimeType": "image/jpeg",
                    "data": base64.b64encode(final.read_bytes()).decode("ascii"),
                }
            )
            next_index += 1
            kept += 1
        except Exception:
            continue

    if kept == 0:
        raise ProbeError("frame_extract_failed", "Could not extract on-demand frames near the requested timestamp.")

    existing.extend(new_records)
    (job_dir / "frames.json").write_text(json.dumps(existing, indent=2), encoding="utf-8")
    meta.frame_count = len(existing)
    meta.frames_available = True
    save_meta(job_dir, meta)
    return content
