#!/usr/bin/env python3
"""Unified job storage, states, TTL cleanup, heavy-job lock, storage limits."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from probe import ProbeError

JOB_TTL_SECONDS = int(os.environ.get("TRANSCRIPT_JOB_TTL_SECONDS", str(2 * 3600)))
STORAGE_LIMIT_BYTES = int(os.environ.get("JOB_STORAGE_LIMIT_BYTES", str(2 * 1024**3)))  # 2 GiB
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

JOB_STATES = (
    "queued",
    "probing",
    "transcript_ready",
    "downloading_video",
    "extracting_frames",
    "frames_ready",
    "completed",
    "failed",
    "expired",
    "processing",  # alias for in-progress heavy work reported to clients
)

_lock = threading.RLock()
_heavy_lock = threading.Lock()
_heavy_holder: str | None = None
_heavy_started: float | None = None


@dataclass
class JobMeta:
    job_id: str
    title: str = ""
    video_id: str = ""
    video_url: str = ""
    state: str = "queued"
    created_ts: float = 0.0
    updated_ts: float = 0.0
    expires_ts: float = 0.0
    duration_seconds: int = 0
    transcript_available: bool = False
    transcript_chunk_count: int = 0
    frames_available: bool = False
    frame_count: int = 0
    frame_batch_count: int = 0
    frame_mode: str = ""
    bytes_used: int = 0
    completed_stages: list[str] = field(default_factory=list)
    current_stage: str = ""
    progress_percent: int | None = None
    failure_code: str = ""
    failure_message: str = ""
    source_video_path: str = ""
    source_video_available: bool = False
    duplicates_removed: int = 0
    extras: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["created_at"] = datetime.fromtimestamp(self.created_ts, tz=timezone.utc).isoformat() if self.created_ts else ""
        d["updated_at"] = datetime.fromtimestamp(self.updated_ts, tz=timezone.utc).isoformat() if self.updated_ts else ""
        d["expires_at"] = datetime.fromtimestamp(self.expires_ts, tz=timezone.utc).isoformat() if self.expires_ts else ""
        return d


def validate_job_id(job_id: str) -> str:
    job_id = (job_id or "").strip()
    if not job_id or not JOB_ID_RE.fullmatch(job_id):
        raise ProbeError("invalid_job_id", "Invalid job_id.")
    if ".." in job_id or "/" in job_id or "\\" in job_id:
        raise ProbeError("invalid_job_id", "Invalid job_id path characters.")
    return job_id


def resolve_job_dir(jobs_root: Path, job_id: str, create: bool = False) -> Path:
    job_id = validate_job_id(job_id)
    jobs_root = jobs_root.resolve()
    for prefix in ("job-", "tx-", "fr-"):
        candidate = (jobs_root / f"{prefix}{job_id}").resolve()
        if not str(candidate).startswith(str(jobs_root)):
            raise ProbeError("invalid_job_id", "Job path escapes jobs root.")
        if candidate.is_dir():
            return candidate
    path = (jobs_root / f"job-{job_id}").resolve()
    if not str(path).startswith(str(jobs_root)):
        raise ProbeError("invalid_job_id", "Job path escapes jobs root.")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def dir_byte_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def jobs_root_byte_size(jobs_root: Path) -> int:
    return dir_byte_size(jobs_root) if jobs_root.exists() else 0


def assert_storage_available(jobs_root: Path, estimated_add: int = 0) -> None:
    used = jobs_root_byte_size(jobs_root)
    if used + max(0, estimated_add) > STORAGE_LIMIT_BYTES:
        raise ProbeError(
            "storage_limit",
            f"Temporary job storage limit would be exceeded "
            f"({used + estimated_add} bytes > {STORAGE_LIMIT_BYTES} bytes ≈ 2 GiB). "
            f"Clean up jobs with video_reader_cleanup_job or wait for TTL expiry.",
        )


def load_meta(job_dir: Path) -> JobMeta:
    from dataclasses import fields, MISSING

    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        raise ProbeError("job_not_found", "Job metadata not found.")
    raw = json.loads(meta_path.read_text(encoding="utf-8"))
    field_map = {f.name: f for f in fields(JobMeta)}
    kwargs: dict[str, Any] = {}
    for name, f in field_map.items():
        if name == "extras":
            continue
        if name in raw:
            kwargs[name] = raw[name]
        elif f.default is not MISSING:
            kwargs[name] = f.default
        elif f.default_factory is not MISSING:  # type: ignore[attr-defined]
            kwargs[name] = f.default_factory()  # type: ignore[misc]
    if "job_id" not in kwargs or not kwargs["job_id"]:
        kwargs["job_id"] = str(raw.get("job_id") or job_dir.name.split("-", 1)[-1])
    extras = dict(raw.get("extras") or {})
    for k, v in raw.items():
        if k not in field_map and k not in {"created_at", "updated_at", "expires_at"}:
            extras[k] = v
    kwargs["extras"] = extras
    # Coerce list fields
    if not isinstance(kwargs.get("completed_stages"), list):
        kwargs["completed_stages"] = list(kwargs.get("completed_stages") or [])
    return JobMeta(**kwargs)


def save_meta(job_dir: Path, meta: JobMeta) -> None:
    meta.updated_ts = time.time()
    meta.bytes_used = dir_byte_size(job_dir)
    # Merge with existing transcript-specific fields if present
    path = job_dir / "meta.json"
    existing: dict[str, Any] = {}
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    payload = existing
    payload.update(meta.to_dict())
    # Keep transcript fields from extras/existing
    for key in ("chunks", "preview", "language", "caption_source", "segment_count", "transcript_char_count", "chunk_count", "kind"):
        if key in meta.extras:
            payload[key] = meta.extras[key]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def touch_new_job(jobs_root: Path, job_id: str, **kwargs: Any) -> tuple[Path, JobMeta]:
    from dataclasses import fields

    jobs_root.mkdir(parents=True, exist_ok=True)
    job_dir = resolve_job_dir(jobs_root, job_id, create=True)
    now = time.time()
    allowed = {f.name for f in fields(JobMeta)} - {"job_id", "created_ts", "updated_ts", "expires_ts"}
    filtered = {k: v for k, v in kwargs.items() if k in allowed}
    meta = JobMeta(
        job_id=job_id,
        created_ts=now,
        updated_ts=now,
        expires_ts=now + JOB_TTL_SECONDS,
        **filtered,
    )
    save_meta(job_dir, meta)
    return job_dir, meta


def require_job(jobs_root: Path, job_id: str) -> tuple[Path, JobMeta]:
    job_id = validate_job_id(job_id)
    job_dir = resolve_job_dir(jobs_root, job_id, create=False)
    if not job_dir.is_dir() or not (job_dir / "meta.json").is_file():
        raise ProbeError("job_not_found", f"No job found for job_id '{job_id}' (missing or cleaned up).")
    meta = load_meta(job_dir)
    if meta.expires_ts and time.time() > meta.expires_ts:
        meta.state = "expired"
        save_meta(job_dir, meta)
        raise ProbeError("job_expired", f"Job '{job_id}' has expired.")
    if meta.state == "expired":
        raise ProbeError("job_expired", f"Job '{job_id}' has expired.")
    return job_dir, meta


def try_acquire_heavy(job_id: str) -> bool:
    global _heavy_holder, _heavy_started
    with _lock:
        if _heavy_holder and _heavy_holder != job_id:
            # Stale lock recovery: > 45 minutes
            if _heavy_started and time.time() - _heavy_started > 45 * 60:
                _heavy_holder = None
                _heavy_started = None
            else:
                return False
        acquired = _heavy_lock.acquire(blocking=False)
        if acquired:
            _heavy_holder = job_id
            _heavy_started = time.time()
        return acquired


def release_heavy(job_id: str | None = None) -> None:
    global _heavy_holder, _heavy_started
    with _lock:
        if job_id and _heavy_holder and _heavy_holder != job_id:
            return
        _heavy_holder = None
        _heavy_started = None
        try:
            _heavy_lock.release()
        except RuntimeError:
            pass


def heavy_status() -> dict[str, Any]:
    with _lock:
        return {
            "held": _heavy_holder is not None,
            "job_id": _heavy_holder,
            "started_ts": _heavy_started,
        }


def cleanup_expired_jobs(jobs_root: Path, ttl_seconds: int = JOB_TTL_SECONDS) -> int:
    if not jobs_root.is_dir():
        return 0
    now = time.time()
    removed = 0
    for path in list(jobs_root.iterdir()):
        if not path.is_dir():
            continue
        meta_path = path / "meta.json"
        try:
            if meta_path.is_file():
                raw = json.loads(meta_path.read_text(encoding="utf-8"))
                created = float(raw.get("created_ts") or path.stat().st_mtime)
                expires = float(raw.get("expires_ts") or (created + ttl_seconds))
            else:
                expires = path.stat().st_mtime + ttl_seconds
            if now > expires:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except Exception:
            try:
                if now - path.stat().st_mtime > ttl_seconds:
                    shutil.rmtree(path, ignore_errors=True)
                    removed += 1
            except Exception:
                pass
    return removed


def cleanup_job(jobs_root: Path, job_id: str) -> dict[str, Any]:
    job_id = validate_job_id(job_id)
    job_dir = resolve_job_dir(jobs_root, job_id, create=False)
    if not job_dir.exists():
        return {
            "job_id": job_id,
            "already_absent": True,
            "files_deleted": 0,
            "bytes_freed": 0,
        }
    # Safety: must remain under jobs_root
    jobs_root = jobs_root.resolve()
    job_dir = job_dir.resolve()
    if not str(job_dir).startswith(str(jobs_root) + os.sep) and job_dir != jobs_root:
        raise ProbeError("invalid_job_id", "Refusing to delete outside jobs root.")
    bytes_before = dir_byte_size(job_dir)
    files = 0
    for _root, _dirs, fnames in os.walk(job_dir):
        files += len(fnames)
    shutil.rmtree(job_dir, ignore_errors=True)
    release_heavy(job_id)
    return {
        "job_id": job_id,
        "already_absent": False,
        "files_deleted": files,
        "bytes_freed": bytes_before,
    }


def mark_failed(job_dir: Path, meta: JobMeta, code: str, message: str) -> None:
    meta.state = "failed"
    meta.failure_code = code
    meta.failure_message = message
    meta.current_stage = "failed"
    # Clean partial downloads but keep meta for status queries
    for name in ("source.mp4", "source.webm", "source.mkv", "download.part", "audio.m4a"):
        p = job_dir / name
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
    for p in job_dir.glob("*.part"):
        try:
            p.unlink()
        except OSError:
            pass
    meta.source_video_available = False
    meta.source_video_path = ""
    save_meta(job_dir, meta)
