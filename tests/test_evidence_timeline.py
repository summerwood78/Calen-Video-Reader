#!/usr/bin/env python3
"""Tests for the compact evidence-linked timeline MCP tool."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "synthetic_job"
JOB_ID = "synthjob01abc"

sys.path.insert(0, str(ROOT / "app"))
os.environ.setdefault("GATEWAY_PIN", "unit-test-pin-not-for-prod")
os.environ.setdefault("STATE_DIR", "/tmp/calen-video-reader-test-state")

from probe import ProbeError  # noqa: E402
from server import _mcp_tools_call, _mcp_tools_list  # noqa: E402
from timeline import build_evidence_timeline, get_evidence_timeline  # noqa: E402


def _load_fixture(root: Path) -> Path:
    dest = root / f"job-{JOB_ID}"
    shutil.copytree(FIXTURE, dest)
    # The baseline fixture intentionally omits segments.json. Add bounded timeline input locally.
    (dest / "segments.json").write_text(
        json.dumps(
            [
                {"start": 0.0, "end": 12.0, "text": "Welcome to the compact demo."},
                {"start": 12.0, "end": 28.0, "text": "Please click here to open the dashboard."},
                {"start": 48.0, "end": 62.0, "text": "Review the status card."},
                {"start": 80.0, "end": 112.0, "text": "Open the settings menu next."},
            ]
        ),
        encoding="utf-8",
    )
    return dest


def _payload(content: list[dict]) -> dict:
    text = "\n".join(item.get("text") or "" for item in content)
    start = text.find("{")
    return json.loads(text[start:])


class TimelineSchemaTests(unittest.TestCase):
    def test_existing_tools_unchanged_and_timeline_appended(self):
        tools = _mcp_tools_list()
        expected_existing = [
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
        ]
        self.assertEqual([tool["name"] for tool in tools[:10]], expected_existing)
        self.assertEqual(len(tools), 11)
        tool = tools[-1]
        self.assertEqual(tool["name"], "video_reader_get_evidence_timeline")
        schema = tool["inputSchema"]
        self.assertEqual(schema["required"], ["job_id"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["max_entries"]["maximum"], 24)
        self.assertEqual(schema["properties"]["caption_chars_per_entry"]["maximum"], 320)


class TimelineBehaviorTests(unittest.TestCase):
    def test_alignment_ids_bounds_and_no_binary_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _load_fixture(root)
            payload = build_evidence_timeline(root, JOB_ID, 4, 80, 3)
            self.assertLessEqual(len(payload["timeline"]), 4)
            self.assertLessEqual(len(payload["evidence_gaps"]), 8)
            self.assertEqual(payload["schema_version"], "1")
            for number, entry in enumerate(payload["timeline"], start=1):
                self.assertEqual(entry["entry_id"], f"timeline:{number:03d}")
                self.assertLessEqual(len(entry["visual_evidence"]), 2)
                if entry["caption_excerpt"]:
                    self.assertLessEqual(len(entry["caption_excerpt"]), 81)
                for tx in entry["transcript_evidence"]:
                    self.assertRegex(tx["evidence_id"], r"^transcript:chunk:\d+:segment:\d+$")
                for frame in entry["visual_evidence"]:
                    self.assertEqual(frame["evidence_id"], f"frame:{frame['frame_index']}")
            blob = json.dumps(payload)
            for forbidden in ("mimeType", '"data"', "filename", "phash", "data:image", "/9j/"):
                self.assertNotIn(forbidden, blob)

    def test_phrase_frames_rank_first_and_batch_mapping_is_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _load_fixture(root)
            payload = build_evidence_timeline(root, JOB_ID, 4, 180, 15)
            phrase_frames = [
                frame
                for entry in payload["timeline"]
                for frame in entry["visual_evidence"]
                if frame["source_method"] == "transcript_phrase"
            ]
            self.assertTrue(phrase_frames)
            self.assertTrue(all(frame["batch_number"] in {1, 2} for frame in phrase_frames))
            click_entry = next(entry for entry in payload["timeline"] if "click here" in (entry["caption_excerpt"] or ""))
            self.assertEqual(click_entry["visual_evidence"][0]["source_method"], "transcript_phrase")

    def test_gap_has_bounded_actionable_recommendation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = _load_fixture(root)
            frames = json.loads((dest / "frames.json").read_text())
            frames = [frame for frame in frames if not (40 <= frame["timestamp"] <= 70)]
            (dest / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
            payload = build_evidence_timeline(root, JOB_ID, 4, 180, 3)
            self.assertTrue(payload["evidence_gaps"])
            self.assertLessEqual(len(payload["evidence_gaps"]), 8)
            gap = payload["evidence_gaps"][0]
            self.assertEqual(gap["recommended_action"]["tool"], "video_reader_get_frames_near_timestamp")
            self.assertEqual(gap["recommended_action"]["arguments"]["job_id"], JOB_ID)

    def test_transcript_only_frames_only_and_legacy_chunk_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript = _load_fixture(root)
            (transcript / "frames.json").unlink()
            (transcript / "frame_batches.json").unlink()
            pt = build_evidence_timeline(root, JOB_ID)
            self.assertIn("frames", pt["missing"])
            self.assertTrue(all(not entry["visual_evidence"] for entry in pt["timeline"]))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = _load_fixture(root)
            (dest / "segments.json").unlink()
            for path in (dest / "chunks").glob("*.json"):
                path.unlink()
            meta = json.loads((dest / "meta.json").read_text())
            meta.pop("chunks", None)
            meta["transcript_available"] = False
            (dest / "meta.json").write_text(json.dumps(meta))
            pf = build_evidence_timeline(root, JOB_ID)
            self.assertIn("transcript", pf["missing"])
            self.assertTrue(pf["timeline"])
            self.assertTrue(all(entry["evidence_status"] == "visual_only" for entry in pf["timeline"]))
            self.assertTrue(
                any(entry["visual_evidence"] for entry in pf["timeline"])
            )
            self.assertEqual(pf["analysis_mode"], "visual_only")
            self.assertFalse(pf["spoken_dialogue_analyzed"])
            self.assertIn("audio content are not analyzed", pf["warning"])
            self.assertEqual(pf["evidence_gaps"], [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = _load_fixture(root)
            (dest / "segments.json").unlink()
            pl = build_evidence_timeline(root, JOB_ID)
            self.assertIn("transcript_segments", pl["missing_detail"])
            self.assertTrue(all(entry["caption_excerpt"] is None for entry in pl["timeline"]))

    def test_invalid_options_missing_and_expired_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _load_fixture(root)
            for args in ((3, 180, 15), (12, 79, 15), (12, 180, 61), ("bad", 180, 15)):
                with self.assertRaises(ProbeError) as ctx:
                    build_evidence_timeline(root, JOB_ID, *args)
                self.assertEqual(ctx.exception.code, "invalid_timeline_option")
            with self.assertRaises(ProbeError) as missing:
                build_evidence_timeline(root, "missingjob99")
            self.assertEqual(missing.exception.code, "job_not_found")

            dest = root / f"job-{JOB_ID}"
            meta = json.loads((dest / "meta.json").read_text())
            meta["expires_ts"] = time.time() - 1
            (dest / "meta.json").write_text(json.dumps(meta))
            with self.assertRaises(ProbeError) as expired:
                build_evidence_timeline(root, JOB_ID)
            self.assertEqual(expired.exception.code, "job_expired")

    def test_dispatcher_matches_direct_payload_and_returns_text_only(self):
        import server as server_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _load_fixture(root)
            direct = _payload(get_evidence_timeline(root, JOB_ID, 4, 100, 10))
            old = server_mod.JOBS_DIR
            server_mod.JOBS_DIR = root
            try:
                result = _mcp_tools_call(
                    "video_reader_get_evidence_timeline",
                    {
                        "job_id": JOB_ID,
                        "max_entries": 4,
                        "caption_chars_per_entry": 100,
                        "gap_threshold_seconds": 10,
                    },
                )
            finally:
                server_mod.JOBS_DIR = old
            self.assertFalse(result["isError"])
            self.assertTrue(all(item["type"] == "text" for item in result["content"]))
            self.assertEqual(_payload(result["content"]), direct)


if __name__ == "__main__":
    unittest.main()
