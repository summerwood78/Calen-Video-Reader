#!/usr/bin/env python3
"""Offline lifecycle: fixture → require_job → evidence manifest → cleanup (no network)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "synthetic_job"
JOB_ID = "synthjob01abc"

sys.path.insert(0, str(ROOT / "app"))
os.environ.setdefault("GATEWAY_PIN", "unit-test-pin-not-for-prod")
os.environ.setdefault("STATE_DIR", "/tmp/calen-video-reader-test-state")

from frames import BATCH_SIZE, FrameRecord, _batch_frames, select_timestamps  # noqa: E402
from jobs import cleanup_job, require_job  # noqa: E402
from manifest import get_evidence_manifest  # noqa: E402
from timeline import get_evidence_timeline  # noqa: E402


class OfflineJobLifecycleTests(unittest.TestCase):
    def test_fixture_manifest_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / f"job-{JOB_ID}"
            shutil.copytree(FIXTURE, dest)
            job_dir, meta = require_job(root, JOB_ID)
            self.assertEqual(job_dir, dest.resolve())
            self.assertEqual(meta.job_id, JOB_ID)
            content = get_evidence_manifest(root, JOB_ID, "compact")
            self.assertEqual(content[0]["type"], "text")
            self.assertIn(JOB_ID, content[0]["text"])
            self.assertNotIn("PLACEHOLDER_FULL_TRANSCRIPT_BODY", content[0]["text"])
            timeline = get_evidence_timeline(root, JOB_ID)
            self.assertEqual(timeline[0]["type"], "text")
            self.assertIn(JOB_ID, timeline[0]["text"])
            self.assertNotIn('"filename"', timeline[0]["text"])
            self.assertNotIn('"phash"', timeline[0]["text"])
            r1 = cleanup_job(root, JOB_ID)
            self.assertFalse(r1["already_absent"])
            self.assertFalse(dest.exists())
            r2 = cleanup_job(root, JOB_ID)
            self.assertTrue(r2["already_absent"])

    def test_select_and_batch_pure(self):
        segs = [
            {"start": 10.0, "end": 12.0, "text": "Please click here to continue"},
            {"start": 40.0, "end": 42.0, "text": "open settings menu"},
        ]
        picks = select_timestamps(90.0, "combined", segs)
        self.assertTrue(any(p[2] == "transcript_phrase" for p in picks))
        recs = [
            FrameRecord(i, float(i * 3), f"0:{i*3:02d}", "r", "interval", f"f{i}.jpg", "image/jpeg")
            for i in range(1, 8)
        ]
        batches = _batch_frames(recs, BATCH_SIZE)
        self.assertGreaterEqual(len(batches), 1)
        self.assertEqual(sum(len(b) for b in batches), 7)


if __name__ == "__main__":
    unittest.main()
