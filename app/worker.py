#!/usr/bin/env python3
"""Background heavy-job worker + periodic cleanup for Calen Video Reader."""

from __future__ import annotations

import queue
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from jobs import cleanup_expired_jobs, heavy_status, release_heavy

_work_q: queue.Queue[tuple[str, Callable[[], None]]] = queue.Queue()
_worker_started = False
_worker_lock = threading.Lock()
_last_cleanup = 0.0
_stats: dict[str, Any] = {
    "worker_alive": False,
    "queue_depth": 0,
    "last_job_id": None,
    "last_error": None,
    "cleanup_runs": 0,
}


def get_worker_stats() -> dict[str, Any]:
    _stats["queue_depth"] = _work_q.qsize()
    _stats["heavy"] = heavy_status()
    return dict(_stats)


def enqueue_heavy(job_id: str, fn: Callable[[], None]) -> None:
    _ensure_worker()
    _work_q.put((job_id, fn))
    _stats["queue_depth"] = _work_q.qsize()


def _ensure_worker() -> None:
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        t = threading.Thread(target=_worker_loop, name="video-reader-heavy-worker", daemon=True)
        t.start()
        c = threading.Thread(target=_cleanup_loop, name="video-reader-cleanup", daemon=True)
        c.start()
        _worker_started = True
        _stats["worker_alive"] = True


def _worker_loop() -> None:
    while True:
        job_id, fn = _work_q.get()
        _stats["last_job_id"] = job_id
        _stats["queue_depth"] = _work_q.qsize()
        try:
            fn()
            _stats["last_error"] = None
        except Exception as exc:  # noqa: BLE001
            _stats["last_error"] = f"{exc}\n{traceback.format_exc()[-500:]}"
        finally:
            release_heavy(job_id)
            _work_q.task_done()


def _cleanup_loop() -> None:
    global _last_cleanup
    # jobs root from env
    import os

    root = Path(os.environ.get("STATE_DIR", "/data")) / "jobs"
    while True:
        try:
            removed = cleanup_expired_jobs(root)
            _last_cleanup = time.time()
            _stats["cleanup_runs"] = int(_stats.get("cleanup_runs") or 0) + 1
            _stats["last_cleanup_removed"] = removed
            _stats["last_cleanup_ts"] = _last_cleanup
        except Exception as exc:  # noqa: BLE001
            _stats["cleanup_error"] = str(exc)
        time.sleep(120)


def start_background_services() -> None:
    _ensure_worker()
