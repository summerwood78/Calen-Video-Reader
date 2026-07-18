#!/usr/bin/env python3
"""Evidence manifest: compact/full job index for selective MCP retrieval (no media download)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jobs import JobMeta, dir_byte_size, require_job
from probe import format_duration


def _ts(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _read_json(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _chunk_index(meta: JobMeta, job_dir: Path) -> list[dict[str, Any]]:
    raw_chunks = meta.extras.get("chunks")
    if isinstance(raw_chunks, list) and raw_chunks:
        out: list[dict[str, Any]] = []
        for c in raw_chunks:
            if not isinstance(c, dict):
                continue
            start = float(c.get("start") or 0)
            end = float(c.get("end") or start)
            out.append(
                {
                    "chunk_number": int(c.get("chunk_number") or len(out) + 1),
                    "start": start,
                    "end": end,
                    "start_ts": _ts(start),
                    "end_ts": _ts(end),
                    "char_count": c.get("char_count"),
                    "segment_count": c.get("segment_count"),
                }
            )
        return out

    # Fallback: index files without reading body text into the response
    chunks_dir = job_dir / "chunks"
    if not chunks_dir.is_dir():
        return []
    out = []
    for path in sorted(chunks_dir.glob("chunk_*.json")):
        data = _read_json(path)
        if not isinstance(data, dict):
            continue
        start = float(data.get("start") or 0)
        end = float(data.get("end") or start)
        out.append(
            {
                "chunk_number": int(data.get("chunk_number") or len(out) + 1),
                "start": start,
                "end": end,
                "start_ts": data.get("start_ts") or _ts(start),
                "end_ts": data.get("end_ts") or _ts(end),
                "char_count": data.get("char_count"),
                "segment_count": len(data.get("segments") or [])
                if isinstance(data.get("segments"), list)
                else data.get("segment_count"),
            }
        )
    return out


def _frame_batch_map(batches: list[dict[str, Any]]) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for b in batches:
        if not isinstance(b, dict):
            continue
        bn = int(b.get("batch_number") or 0)
        for idx in b.get("frame_indices") or []:
            try:
                mapping[int(idx)] = bn
            except (TypeError, ValueError):
                continue
    return mapping


def _frame_entries(
    frames: list[dict[str, Any]] | None,
    batches: list[dict[str, Any]] | None,
    *,
    full: bool,
) -> list[dict[str, Any]]:
    if not frames:
        return []
    batch_map = _frame_batch_map(batches or [])
    out: list[dict[str, Any]] = []
    for fr in frames:
        if not isinstance(fr, dict):
            continue
        idx = int(fr.get("index") or 0)
        ts = float(fr.get("timestamp") or 0)
        entry: dict[str, Any] = {
            "index": idx,
            "timestamp": ts,
            "timestamp_readable": fr.get("timestamp_readable") or _ts(ts),
            "reason": fr.get("reason") or "",
            "batch_number": batch_map.get(idx),
        }
        if full:
            entry["source_method"] = fr.get("source_method") or ""
            entry["on_demand"] = bool(fr.get("on_demand"))
            # Explicitly omit image payloads / filenames that might imply binary fetch
        out.append(entry)
    return out


def _batch_ranges(batches: list[dict[str, Any]] | None, *, full: bool) -> list[dict[str, Any]]:
    if not batches:
        return []
    out: list[dict[str, Any]] = []
    for b in batches:
        if not isinstance(b, dict):
            continue
        entry: dict[str, Any] = {
            "batch_number": b.get("batch_number"),
            "start_ts": b.get("start_ts"),
            "end_ts": b.get("end_ts"),
            "frame_count": b.get("frame_count"),
        }
        if full:
            entry["start"] = b.get("start")
            entry["end"] = b.get("end")
            entry["frame_indices"] = b.get("frame_indices")
        out.append(entry)
    return out


def _key_moments(
    frames: list[dict[str, Any]] | None,
    duration: float,
    *,
    min_count: int = 3,
    max_count: int = 8,
) -> list[dict[str, Any]]:
    if not frames:
        return []
    scored: list[tuple[int, dict[str, Any]]] = []
    for fr in frames:
        if not isinstance(fr, dict):
            continue
        method = str(fr.get("source_method") or "")
        reason = str(fr.get("reason") or "")
        priority = 0
        if method == "transcript_phrase" or "phrase" in reason.lower():
            priority = 3
        elif method == "scene_change" or "scene" in reason.lower():
            priority = 2
        else:
            priority = 1
        scored.append((priority, fr))

    # Prefer phrase + scene, then fill temporal coverage
    phrase_scene = [fr for p, fr in scored if p >= 2]
    phrase_scene.sort(key=lambda f: float(f.get("timestamp") or 0))
    selected: list[dict[str, Any]] = []
    seen_idx: set[int] = set()

    def _add(fr: dict[str, Any]) -> None:
        idx = int(fr.get("index") or 0)
        if idx in seen_idx:
            return
        if len(selected) >= max_count:
            return
        seen_idx.add(idx)
        ts = float(fr.get("timestamp") or 0)
        selected.append(
            {
                "index": idx,
                "timestamp": ts,
                "timestamp_readable": fr.get("timestamp_readable") or _ts(ts),
                "reason": fr.get("reason") or "",
                "source_method": fr.get("source_method") or "",
                "kind": (
                    "phrase_triggered"
                    if (fr.get("source_method") == "transcript_phrase" or "phrase" in str(fr.get("reason") or "").lower())
                    else (
                        "scene_change"
                        if (fr.get("source_method") == "scene_change" or "scene" in str(fr.get("reason") or "").lower())
                        else "temporal_coverage"
                    )
                ),
            }
        )

    for fr in phrase_scene:
        _add(fr)

    # Temporal coverage: evenly spaced across duration from remaining frames
    if len(selected) < min_count and frames:
        duration = max(float(duration or 0), 1.0)
        need = max(min_count - len(selected), 0)
        targets = [(duration * (i + 1) / (need + 1)) for i in range(need)] if need else []
        remaining = [fr for fr in frames if int(fr.get("index") or 0) not in seen_idx]
        for target in targets:
            if not remaining or len(selected) >= max_count:
                break
            best = min(remaining, key=lambda f: abs(float(f.get("timestamp") or 0) - target))
            remaining = [f for f in remaining if int(f.get("index") or 0) != int(best.get("index") or 0)]
            _add(best)

    # If still under min, take earliest remaining
    if len(selected) < min_count:
        for fr in sorted(frames, key=lambda f: float(f.get("timestamp") or 0)):
            if len(selected) >= min_count:
                break
            _add(fr)

    selected.sort(key=lambda x: float(x.get("timestamp") or 0))
    return selected[:max_count]


def _recommended_order(
    chunks: list[dict[str, Any]],
    key_moments: list[dict[str, Any]],
    frame_entries: list[dict[str, Any]],
    batches: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    order: list[dict[str, Any]] = []
    if chunks:
        order.append(
            {
                "step": 1,
                "action": "fetch_transcript_chunks",
                "tool": "video_reader_get_transcript_chunk",
                "hint": "Fetch only chunks whose time ranges overlap your question or key moments.",
                "chunk_numbers": [c["chunk_number"] for c in chunks],
            }
        )
    if key_moments:
        batch_nums = sorted(
            {
                int(fe["batch_number"])
                for fe in frame_entries
                if fe.get("batch_number")
                and int(fe.get("index") or 0) in {int(k.get("index") or 0) for k in key_moments}
            }
        )
        order.append(
            {
                "step": 2,
                "action": "fetch_key_moment_batches",
                "tool": "video_reader_get_frame_batch",
                "hint": "Retrieve batches covering phrase-triggered and scene-change key moments first.",
                "batch_numbers": batch_nums or [b.get("batch_number") for b in (batches or [])[:2]],
                "key_moment_indices": [k.get("index") for k in key_moments],
            }
        )
    if batches and len(batches) > 0:
        order.append(
            {
                "step": 3,
                "action": "fetch_remaining_batches_if_needed",
                "tool": "video_reader_get_frame_batch",
                "hint": "Only fetch additional batches for gaps; use get_frames_near_timestamp sparingly.",
                "batch_numbers": [b.get("batch_number") for b in batches],
            }
        )
    order.append(
        {
            "step": len(order) + 1,
            "action": "cleanup",
            "tool": "video_reader_cleanup_job",
            "hint": "Call cleanup_job when analysis is finished.",
        }
    )
    return order


def get_evidence_manifest(
    jobs_root: Path,
    job_id: str,
    detail_level: str = "compact",
) -> list[dict[str, Any]]:
    """Return MCP text content: human-readable summary + JSON evidence index (no images/bodies)."""
    detail = (detail_level or "compact").strip().lower()
    if detail not in {"compact", "full"}:
        detail = "compact"
    full = detail == "full"

    job_dir, meta = require_job(jobs_root, job_id)

    raw_meta = _read_json(job_dir / "meta.json") or {}
    frames_raw = _read_json(job_dir / "frames.json")
    batches_raw = _read_json(job_dir / "frame_batches.json")
    if batches_raw is None and isinstance(meta.extras.get("frame_batches"), list):
        batches_raw = meta.extras["frame_batches"]

    chunks = _chunk_index(meta, job_dir)
    frames_list = frames_raw if isinstance(frames_raw, list) else None
    batches_list = batches_raw if isinstance(batches_raw, list) else None

    transcript_available = bool(
        meta.transcript_available
        or chunks
        or (job_dir / "segments.json").is_file()
        or meta.extras.get("transcript_available")
    )
    frames_available = bool(meta.frames_available or frames_list)

    channel = str(meta.extras.get("channel") or raw_meta.get("channel") or "").strip()
    language = str(meta.extras.get("language") or raw_meta.get("language") or "").strip()
    caption_source = str(
        meta.extras.get("caption_source") or raw_meta.get("caption_source") or ""
    ).strip()

    missing: list[str] = []
    if not transcript_available:
        missing.append("transcript")
    if not frames_available:
        missing.append("frames")

    frame_entries = _frame_entries(frames_list, batches_list, full=full)
    batch_ranges = _batch_ranges(batches_list, full=full)
    key_moments = _key_moments(frames_list, float(meta.duration_seconds or 0)) if frames_available else []
    recommended = _recommended_order(chunks, key_moments, frame_entries, batches_list or [])

    storage_bytes = meta.bytes_used or dir_byte_size(job_dir)
    expires_at = meta.to_dict().get("expires_at") or ""
    visual_only_warning = (
        "No transcript captions are available. Visual evidence can be analyzed, but spoken "
        "dialogue and other audio content are not analyzed."
    )

    instruction = (
        "Retrieve only the transcript chunks and frame batches you need for the question. "
        "Do not fetch every chunk/batch unless required. Prefer key-moment batches first; "
        "avoid loading full transcript bodies or all images when an index is enough."
    )
    if frames_available and not transcript_available:
        instruction = visual_only_warning + " Retrieve only the frame batches needed for the question."

    payload: dict[str, Any] = {
        "ok": True,
        "tool": "video_reader_get_evidence_manifest",
        "detail_level": detail,
        "job_id": meta.job_id,
        "title": meta.title or raw_meta.get("title") or "",
        "channel": channel or None,
        "duration_seconds": meta.duration_seconds,
        "duration_readable": format_duration(int(meta.duration_seconds or 0)),
        "caption": {
            "type": caption_source or None,
            "language": language or None,
            "available": transcript_available,
        },
        "transcript": {
            "available": transcript_available,
            "chunk_count": len(chunks)
            if chunks
            else int(meta.transcript_chunk_count or meta.extras.get("chunk_count") or 0),
            "chunks": [
                {
                    "chunk_number": c["chunk_number"],
                    "start_ts": c["start_ts"],
                    "end_ts": c["end_ts"],
                    "start": c["start"],
                    "end": c["end"],
                    **(
                        {
                            "char_count": c.get("char_count"),
                            "segment_count": c.get("segment_count"),
                        }
                        if full
                        else {}
                    ),
                }
                for c in chunks
            ],
        },
        "frames": {
            "available": frames_available,
            "selected_frame_count": len(frame_entries)
            if frame_entries
            else int(meta.frame_count or 0),
            "frames": frame_entries,
            "batch_count": len(batch_ranges)
            if batch_ranges
            else int(meta.frame_batch_count or 0),
            "batch_ranges": batch_ranges,
            "duplicates_removed": meta.duplicates_removed,
        },
        "key_moments": key_moments,
        "recommended_retrieval_order": recommended,
        "job": {
            "state": meta.state,
            "expires_at": expires_at,
            "expires_ts": meta.expires_ts,
            "storage_bytes": storage_bytes,
            "video_id": meta.video_id or raw_meta.get("video_id") or "",
            "frame_mode": meta.frame_mode or None,
        },
        "missing": missing,
        "instruction": instruction,
    }
    if frames_available and not transcript_available:
        payload.update(
            {
                "analysis_mode": "visual_only",
                "spoken_dialogue_analyzed": False,
                "warning": visual_only_warning,
            }
        )

    if full:
        payload["index_metadata"] = {
            "segment_count": meta.extras.get("segment_count") or raw_meta.get("segment_count"),
            "transcript_char_count": meta.extras.get("transcript_char_count")
            or raw_meta.get("transcript_char_count"),
            "source_methods_present": sorted(
                {
                    str(f.get("source_method"))
                    for f in (frames_list or [])
                    if isinstance(f, dict) and f.get("source_method")
                }
            ),
            "batch_ranges": batch_ranges,
            "completed_stages": list(meta.completed_stages or []),
            "current_stage": meta.current_stage or "",
            "progress_percent": meta.progress_percent,
            "kind": meta.extras.get("kind") or raw_meta.get("kind"),
            "notes": (
                "Full detail is still an index only: image payloads and full transcript/chunk body text are omitted."
            ),
        }

    # Compact human summary
    lines = [
        f"Evidence manifest for job `{meta.job_id}` ({detail})",
        f"Title: {payload['title']}",
        f"Channel: {channel or '(unknown)'}",
        f"Duration: {payload['duration_readable']}",
        f"Captions: {language or '?'} ({caption_source or 'n/a'}) — "
        f"{'available' if transcript_available else 'MISSING'}",
        f"Transcript chunks: {payload['transcript']['chunk_count']}",
    ]
    for c in chunks:
        lines.append(f"  - chunk {c['chunk_number']}: {c['start_ts']} – {c['end_ts']}")
    lines.append(
        f"Selected frames: {payload['frames']['selected_frame_count']} "
        f"(duplicates_removed={meta.duplicates_removed})"
    )
    for fr in frame_entries:
        lines.append(
            f"  - frame {fr['index']} @ {fr['timestamp_readable']} — {fr['reason']} "
            f"(batch {fr.get('batch_number')})"
        )
    if key_moments:
        lines.append("Key moments:")
        for km in key_moments:
            lines.append(
                f"  - [{km['kind']}] frame {km['index']} @ {km['timestamp_readable']} — {km['reason']}"
            )
    lines.append(f"Job state: {meta.state} | expires: {expires_at} | storage: {storage_bytes} bytes")
    if missing:
        lines.append(f"Partial job — missing: {', '.join(missing)}")
    lines.append(instruction)
    lines.append("")
    lines.append(json.dumps(payload, ensure_ascii=False, indent=2))

    return [{"type": "text", "text": "\n".join(lines)}]
