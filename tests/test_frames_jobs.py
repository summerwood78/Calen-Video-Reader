#!/usr/bin/env python3
"""Unit/integration tests for jobs, frame selection, batching, cleanup, schemas."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import os

os.environ.setdefault("GATEWAY_PIN", "unit-test-pin-not-for-prod")
os.environ.setdefault("STATE_DIR", "/tmp/calen-video-reader-test-state")

from frames import (  # noqa: E402
    BATCH_SIZE,
    MAX_FRAMES,
    PHRASE_RE,
    _batch_frames,
    average_hash,
    hamming,
    prepare_frames_summary,
    select_timestamps,
    FrameRecord,
)
from jobs import (  # noqa: E402
    JobMeta,
    STORAGE_LIMIT_BYTES,
    assert_storage_available,
    cleanup_job,
    cleanup_expired_jobs,
    release_heavy,
    resolve_job_dir,
    touch_new_job,
    try_acquire_heavy,
    validate_job_id,
)
from probe import ProbeError  # noqa: E402
from server import _mcp_tools_call, _mcp_tools_list  # noqa: E402


class SchemaTests(unittest.TestCase):
    def test_ten_tools(self):
        names = [t["name"] for t in _mcp_tools_list()]
        expected = [
            "video_reader_test_image",
            "video_reader_probe_url",
            "video_reader_prepare_transcript",
            "video_reader_get_transcript_chunk",
            "video_reader_prepare_frames",
            "video_reader_get_frame_batch",
            "video_reader_get_frames_near_timestamp",
            "video_reader_get_job_status",
            "video_reader_cleanup_job",
            "video_reader_get_evidence_manifest",
            "video_reader_get_evidence_timeline",
        ]
        self.assertEqual(names, expected)

    def test_new_tool_required_fields(self):
        tools = {t["name"]: t for t in _mcp_tools_list()}
        self.assertIn("url", tools["video_reader_prepare_frames"]["inputSchema"]["required"])
        self.assertEqual(
            set(tools["video_reader_get_frame_batch"]["inputSchema"]["required"]),
            {"job_id", "batch_number"},
        )
        self.assertEqual(
            set(tools["video_reader_get_frames_near_timestamp"]["inputSchema"]["required"]),
            {"job_id", "timestamp_seconds"},
        )

    def test_all_tool_schemas_and_order_match_validated_baseline(self):
        serialized = json.dumps(
            _mcp_tools_list(), sort_keys=True, separators=(",", ":")
        ).encode()
        self.assertEqual(
            hashlib.sha256(serialized).hexdigest(),
            "09c455502bc4e2a9595550f3ee2bf0ff622a6fae013267902c610e7c08c16ba1",
        )


class CaptionlessRecoveryTests(unittest.TestCase):
    def test_prepare_transcript_error_is_recoverable_without_changing_error_code(self):
        url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
        with mock.patch(
            "transcript.prepare_transcript",
            side_effect=ProbeError(
                "captions_unavailable",
                "No captions (manual or automatic) are available for this video.",
            ),
        ):
            result = _mcp_tools_call(
                "video_reader_prepare_transcript", {"url": url, "language": "en"}
            )
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        payload = json.loads(text[text.rfind("\n{") + 1 :])
        self.assertEqual(payload["error_code"], "captions_unavailable")
        self.assertTrue(payload["recoverable"])
        self.assertTrue(payload["visual_only_available"])
        self.assertFalse(payload["spoken_dialogue_analyzed"])
        self.assertEqual(
            payload["recommended_next_step"],
            {
                "tool": "video_reader_prepare_frames",
                "arguments": {"url": url, "frame_mode": "combined"},
            },
        )

    def test_frames_only_summary_states_audio_limitation(self):
        meta = JobMeta(
            job_id="visualjob123",
            title="Captionless demo",
            video_id="jNQXAC9IVRw",
            duration_seconds=19,
            state="frames_ready",
            frame_mode="combined",
            frames_available=True,
            frame_count=3,
            frame_batch_count=1,
        )
        content = prepare_frames_summary(meta)
        text = content[0]["text"]
        payload = json.loads(text[text.rfind("\n{") + 1 :])
        self.assertEqual(payload["analysis_mode"], "visual_only")
        self.assertFalse(payload["spoken_dialogue_analyzed"])
        self.assertIn("audio content are not analyzed", payload["warning"])


class JobIdTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(validate_job_id("abc123XYZ_-"), "abc123XYZ_-")

    def test_path_traversal(self):
        with self.assertRaises(ProbeError):
            validate_job_id("../etc/passwd")
        with self.assertRaises(ProbeError):
            validate_job_id("abcd/efghijkl")


class FrameSelectTests(unittest.TestCase):
    def test_interval_and_cap(self):
        picks = select_timestamps(120.0, "interval", None)
        self.assertGreaterEqual(len(picks), 8)
        self.assertLessEqual(len(picks), MAX_FRAMES)

    def test_phrase_selection(self):
        segs = [
            {"start": 10.0, "end": 12.0, "text": "Please click here to continue"},
            {"start": 20.0, "end": 21.0, "text": "hello world"},
        ]
        picks = select_timestamps(60.0, "combined", segs)
        phrase = [p for p in picks if p[2] == "transcript_phrase"]
        self.assertTrue(phrase)
        self.assertTrue(PHRASE_RE.search("click here now"))

    def test_batching(self):
        recs = [
            FrameRecord(i, float(i), f"0:{i:02d}", "r", "interval", f"f{i}.jpg", "image/jpeg")
            for i in range(1, 14)
        ]
        batches = _batch_frames(recs, BATCH_SIZE)
        self.assertEqual(len(batches), 3)
        self.assertEqual(len(batches[0]), BATCH_SIZE)


class HashTests(unittest.TestCase):
    def test_hamming(self):
        self.assertEqual(hamming("00", "00"), 0)
        self.assertEqual(hamming("00", "ff"), 8)


class JobLifecycleTests(unittest.TestCase):
    def test_cleanup_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_dir, meta = touch_new_job(root, "testid123456", title="t")
            self.assertTrue(job_dir.exists())
            r1 = cleanup_job(root, "testid123456")
            self.assertFalse(r1["already_absent"])
            r2 = cleanup_job(root, "testid123456")
            self.assertTrue(r2["already_absent"])

    def test_ttl_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_dir, meta = touch_new_job(root, "oldjob1234567", title="t")
            meta_path = job_dir / "meta.json"
            data = json.loads(meta_path.read_text())
            data["created_ts"] = time.time() - 99999
            data["expires_ts"] = time.time() - 10
            meta_path.write_text(json.dumps(data))
            removed = cleanup_expired_jobs(root, ttl_seconds=1)
            self.assertGreaterEqual(removed, 1)

    def test_heavy_lock(self):
        self.assertTrue(try_acquire_heavy("jobA11111111"))
        self.assertFalse(try_acquire_heavy("jobB22222222"))
        release_heavy("jobA11111111")
        self.assertTrue(try_acquire_heavy("jobB22222222"))
        release_heavy("jobB22222222")

    def test_storage_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Should pass with small estimate
            assert_storage_available(root, estimated_add=1)
            # Force fail by estimating huge
            with self.assertRaises(ProbeError) as ctx:
                assert_storage_available(root, estimated_add=STORAGE_LIMIT_BYTES + 10)
            self.assertEqual(ctx.exception.code, "storage_limit")

    def test_resolve_prefixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tx = root / "tx-abc12345zzzz"
            tx.mkdir()
            (tx / "meta.json").write_text(json.dumps({"job_id": "abc12345zzzz", "created_ts": time.time(), "expires_ts": time.time() + 1000}))
            resolved = resolve_job_dir(root, "abc12345zzzz")
            self.assertEqual(resolved, tx.resolve())


class SyntheticVideoTests(unittest.TestCase):
    """Integration-ish: generate a tiny video with ffmpeg if available."""

    def test_extract_and_hash(self):
        import shutil
        import subprocess

        from frames import extract_frame_at, ffmpeg_available

        if not ffmpeg_available() or not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not available")
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "t.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=320x240:d=2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-y",
                    str(vid),
                ],
                check=True,
            )
            out = Path(tmp) / "f.jpg"
            final = extract_frame_at(vid, 0.5, out)
            self.assertTrue(final.exists())
            data = final.read_bytes()
            self.assertEqual(data[:3], b"\xff\xd8\xff")
            h = average_hash(final)
            self.assertTrue(len(h) >= 8)


if __name__ == "__main__":
    unittest.main()
