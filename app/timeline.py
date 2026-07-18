#!/usr/bin/env python3
"""Compact evidence-linked timeline for an existing Video Reader job."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from jobs import require_job
from probe import ProbeError, format_duration

DEFAULT_MAX_ENTRIES = 12
DEFAULT_CAPTION_CHARS = 180
DEFAULT_GAP_THRESHOLD = 15.0
MAX_FRAMES_PER_ENTRY = 2
MAX_EVIDENCE_GAPS = 8


def _ts(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    total = int(round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _read_json(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _bounded_int(value: Any, name: str, default: int, low: int, high: int) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ProbeError("invalid_timeline_option", f"{name} must be an integer from {low} to {high}.") from exc
    if parsed < low or parsed > high:
        raise ProbeError("invalid_timeline_option", f"{name} must be from {low} to {high}.")
    return parsed


def _bounded_float(value: Any, name: str, default: float, low: float, high: float) -> float:
    if value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ProbeError("invalid_timeline_option", f"{name} must be a number from {low:g} to {high:g}.") from exc
    if not math.isfinite(parsed) or parsed < low or parsed > high:
        raise ProbeError("invalid_timeline_option", f"{name} must be from {low:g} to {high:g}.")
    return parsed


def _normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _excerpt(text: str, limit: int) -> str:
    text = _normalize_text(text)
    if len(text) <= limit:
        return text
    shortened = text[: limit + 1]
    boundary = shortened.rfind(" ", 0, limit + 1)
    if boundary >= max(1, limit // 2):
        shortened = shortened[:boundary]
    else:
        shortened = shortened[:limit]
    return shortened.rstrip(" ,;:-") + "…"


def _chunk_ranges(meta: Any, job_dir: Path) -> list[dict[str, Any]]:
    raw = meta.extras.get("chunks")
    if not isinstance(raw, list):
        raw = []
        chunks_dir = job_dir / "chunks"
        if chunks_dir.is_dir():
            for path in sorted(chunks_dir.glob("chunk_*.json")):
                item = _read_json(path)
                if isinstance(item, dict):
                    raw.append(item)
    result = []
    for position, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        start = float(item.get("start") or 0.0)
        end = float(item.get("end") or start)
        result.append({"chunk_number": int(item.get("chunk_number") or position), "start": start, "end": end})
    return result


def _chunk_for_time(ranges: list[dict[str, Any]], start: float, end: float) -> int | None:
    midpoint = (start + end) / 2.0
    for item in ranges:
        if float(item["start"]) <= midpoint <= float(item["end"]):
            return int(item["chunk_number"])
    if not ranges:
        return None
    nearest = min(ranges, key=lambda item: abs(((float(item["start"]) + float(item["end"])) / 2.0) - midpoint))
    return int(nearest["chunk_number"])


def _load_segments(meta: Any, job_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    ranges = _chunk_ranges(meta, job_dir)
    raw = _read_json(job_dir / "segments.json")
    segments: list[dict[str, Any]] = []
    if isinstance(raw, list):
        per_chunk: dict[int, int] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            start = float(item.get("start") or 0.0)
            end = max(start, float(item.get("end") or start))
            text = _normalize_text(item.get("text"))
            if not text:
                continue
            chunk_number = _chunk_for_time(ranges, start, end) or 1
            per_chunk[chunk_number] = per_chunk.get(chunk_number, 0) + 1
            segments.append(
                {
                    "start": start,
                    "end": end,
                    "text": text,
                    "chunk_number": chunk_number,
                    "segment_number": per_chunk[chunk_number],
                }
            )
        return sorted(segments, key=lambda item: (item["start"], item["end"])), []

    # Legacy fallback: retain a useful range map without exposing chunk bodies.
    for item in ranges:
        segments.append(
            {
                "start": float(item["start"]),
                "end": float(item["end"]),
                "text": "",
                "chunk_number": int(item["chunk_number"]),
                "segment_number": None,
            }
        )
    return segments, (["transcript_segments"] if segments else [])


def _load_frames(job_dir: Path) -> list[dict[str, Any]]:
    frames = _read_json(job_dir / "frames.json")
    batches = _read_json(job_dir / "frame_batches.json")
    batch_map: dict[int, int] = {}
    if isinstance(batches, list):
        for batch in batches:
            if not isinstance(batch, dict):
                continue
            number = int(batch.get("batch_number") or 0)
            for index in batch.get("frame_indices") or []:
                try:
                    batch_map[int(index)] = number
                except (TypeError, ValueError):
                    continue
    result = []
    if isinstance(frames, list):
        for item in frames:
            if not isinstance(item, dict):
                continue
            index = int(item.get("index") or 0)
            timestamp = float(item.get("timestamp") or 0.0)
            result.append(
                {
                    "index": index,
                    "timestamp": timestamp,
                    "timestamp_readable": item.get("timestamp_readable") or _ts(timestamp),
                    "reason": _normalize_text(item.get("reason")),
                    "source_method": _normalize_text(item.get("source_method")),
                    "batch_number": batch_map.get(index),
                }
            )
    return sorted(result, key=lambda item: (item["timestamp"], item["index"]))


def _segment_windows(segments: list[dict[str, Any]], max_entries: int) -> list[list[dict[str, Any]]]:
    if not segments:
        return []
    group_size = max(1, math.ceil(len(segments) / max_entries))
    return [segments[i : i + group_size] for i in range(0, len(segments), group_size)][:max_entries]


def _frame_priority(frame: dict[str, Any], midpoint: float) -> tuple[int, float, int]:
    method = frame.get("source_method")
    priority = {
        "transcript_phrase": 0,
        "scene_change": 1,
        "on_demand": 2,
        "interval": 3,
        "fallback": 4,
    }.get(method, 5)
    return priority, abs(float(frame["timestamp"]) - midpoint), int(frame["index"])


def build_evidence_timeline(
    jobs_root: Path,
    job_id: str,
    max_entries: Any = DEFAULT_MAX_ENTRIES,
    caption_chars_per_entry: Any = DEFAULT_CAPTION_CHARS,
    gap_threshold_seconds: Any = DEFAULT_GAP_THRESHOLD,
) -> dict[str, Any]:
    max_entries_i = _bounded_int(max_entries, "max_entries", DEFAULT_MAX_ENTRIES, 4, 24)
    caption_chars_i = _bounded_int(caption_chars_per_entry, "caption_chars_per_entry", DEFAULT_CAPTION_CHARS, 80, 320)
    gap_threshold = _bounded_float(gap_threshold_seconds, "gap_threshold_seconds", DEFAULT_GAP_THRESHOLD, 3.0, 60.0)

    job_dir, meta = require_job(jobs_root, job_id)
    segments, missing_detail = _load_segments(meta, job_dir)
    frames = _load_frames(job_dir)
    windows = _segment_windows(segments, max_entries_i)

    if not windows and frames:
        group_size = max(1, math.ceil(len(frames) / max_entries_i))
        for i in range(0, len(frames), group_size):
            group = frames[i : i + group_size]
            windows.append(
                [{"start": group[0]["timestamp"], "end": group[-1]["timestamp"], "text": "", "chunk_number": None, "segment_number": None}]
            )

    window_bounds = [
        (
            min(float(item["start"]) for item in window),
            max(float(item["end"]) for item in window),
        )
        for window in windows
    ]
    assigned_frames: dict[int, list[tuple[dict[str, Any], float]]] = {
        index: [] for index in range(len(windows))
    }
    for frame in frames:
        ranked_windows = []
        for index, (start, end) in enumerate(window_bounds):
            distance = (
                0.0
                if start <= frame["timestamp"] <= end
                else min(abs(frame["timestamp"] - start), abs(frame["timestamp"] - end))
            )
            midpoint_distance = abs(frame["timestamp"] - ((start + end) / 2.0))
            ranked_windows.append((distance, midpoint_distance, index))
        if ranked_windows:
            distance, _midpoint_distance, index = min(ranked_windows)
            if distance <= gap_threshold:
                assigned_frames[index].append((frame, distance))

    timeline: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    supported = partial = unsupported = 0

    for position, window in enumerate(windows, start=1):
        start = min(float(item["start"]) for item in window)
        end = max(float(item["end"]) for item in window)
        midpoint = (start + end) / 2.0
        caption = _excerpt(" ".join(str(item.get("text") or "") for item in window), caption_chars_i)
        evidence = []
        for item in window:
            if item.get("chunk_number") is None:
                continue
            segment_number = item.get("segment_number")
            evidence_id = f"transcript:chunk:{item['chunk_number']}"
            if segment_number is not None:
                evidence_id += f":segment:{segment_number}"
            evidence.append(
                {
                    "evidence_id": evidence_id,
                    "chunk_number": item["chunk_number"],
                    "segment_number": segment_number,
                    "start": item["start"],
                    "end": item["end"],
                }
            )

        candidates = assigned_frames.get(position - 1, [])
        candidates.sort(key=lambda pair: _frame_priority(pair[0], midpoint))
        chosen = candidates[:MAX_FRAMES_PER_ENTRY]
        visual = []
        for frame, _distance in chosen:
            visual.append(
                {
                    "evidence_id": f"frame:{frame['index']}",
                    "frame_index": frame["index"],
                    "timestamp": frame["timestamp"],
                    "timestamp_readable": frame["timestamp_readable"],
                    "reason": frame["reason"],
                    "source_method": frame["source_method"],
                    "batch_number": frame["batch_number"],
                }
            )

        entry_gaps = []
        if caption and not visual:
            nearest = min((abs(frame["timestamp"] - midpoint) for frame in frames), default=None)
            gap_number = len(gaps) + 1
            gap = {
                "gap_id": f"gap:{gap_number:03d}",
                "type": "caption_without_nearby_frame",
                "severity": "medium",
                "start": start,
                "end": end,
                "center_timestamp": round(midpoint, 3),
                "caption_excerpt": caption,
                "nearest_frame_distance_seconds": round(nearest, 3) if nearest is not None else None,
                "recommended_action": {
                    "tool": "video_reader_get_frames_near_timestamp",
                    "arguments": {
                        "job_id": meta.job_id,
                        "timestamp_seconds": round(midpoint, 3),
                        "window_seconds": 5,
                        "frame_count": 3,
                    },
                },
            }
            if len(gaps) < MAX_EVIDENCE_GAPS:
                gaps.append(gap)
                entry_gaps.append(gap["gap_id"])

        if not caption and visual:
            status = "visual_only"
        elif visual and any(start <= item["timestamp"] <= end for item in visual):
            status = "supported"
            supported += 1
        elif visual:
            status = "partial"
            partial += 1
        else:
            status = "unsupported"
            unsupported += 1

        timeline.append(
            {
                "entry_id": f"timeline:{position:03d}",
                "start": start,
                "end": end,
                "start_ts": _ts(start),
                "end_ts": _ts(end),
                "caption_excerpt": caption or None,
                "transcript_evidence": evidence,
                "visual_evidence": visual,
                "evidence_status": status,
                "gaps": entry_gaps,
            }
        )

    missing = []
    if not segments:
        missing.append("transcript")
    if not frames:
        missing.append("frames")
    caption_entries = supported + partial + unsupported
    ratio = round((supported + (0.5 * partial)) / caption_entries, 3) if caption_entries else None
    visual_only = bool(frames and not segments)
    visual_only_warning = (
        "No transcript captions are available. Visual evidence can be analyzed, but spoken "
        "dialogue and other audio content are not analyzed."
    )

    payload = {
        "ok": True,
        "tool": "video_reader_get_evidence_timeline",
        "schema_version": "1",
        "job_id": meta.job_id,
        "title": meta.title,
        "duration_seconds": meta.duration_seconds,
        "duration_readable": format_duration(int(meta.duration_seconds or 0)),
        "timeline": timeline[:max_entries_i],
        "evidence_gaps": gaps[:MAX_EVIDENCE_GAPS],
        "coverage": {
            "entry_count": len(timeline[:max_entries_i]),
            "supported_entries": supported,
            "partial_entries": partial,
            "unsupported_entries": unsupported,
            "visual_coverage_ratio": ratio,
        },
        "limits": {
            "max_entries": max_entries_i,
            "max_frames_per_entry": MAX_FRAMES_PER_ENTRY,
            "max_evidence_gaps": MAX_EVIDENCE_GAPS,
            "caption_chars_per_entry": caption_chars_i,
            "gap_threshold_seconds": gap_threshold,
        },
        "missing": missing,
        "missing_detail": missing_detail,
        "instruction": (
            "Use this compact timeline as the evidence map. Retrieve only cited transcript chunks or frame "
            "batches, and request on-demand frames only for relevant reported gaps."
        ),
    }
    if visual_only:
        payload.update(
            {
                "analysis_mode": "visual_only",
                "spoken_dialogue_analyzed": False,
                "warning": visual_only_warning,
                "instruction": (
                    visual_only_warning
                    + " Use this visual-only timeline to retrieve only relevant frame batches."
                ),
            }
        )
    return payload


def get_evidence_timeline(
    jobs_root: Path,
    job_id: str,
    max_entries: Any = DEFAULT_MAX_ENTRIES,
    caption_chars_per_entry: Any = DEFAULT_CAPTION_CHARS,
    gap_threshold_seconds: Any = DEFAULT_GAP_THRESHOLD,
) -> list[dict[str, Any]]:
    payload = build_evidence_timeline(
        jobs_root,
        job_id,
        max_entries,
        caption_chars_per_entry,
        gap_threshold_seconds,
    )
    coverage = payload["coverage"]
    summary = (
        f"Evidence timeline for job `{payload['job_id']}`\n"
        f"Title: {payload['title']}\n"
        f"Entries: {coverage['entry_count']} | gaps: {len(payload['evidence_gaps'])} | "
        f"visual coverage: {coverage['visual_coverage_ratio']}\n\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )
    return [{"type": "text", "text": summary}]
