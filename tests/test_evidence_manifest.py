#!/usr/bin/env python3
"""Tests for video_reader_get_evidence_manifest (tenth MCP tool)."""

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

from jobs import require_job, save_meta  # noqa: E402
from manifest import get_evidence_manifest  # noqa: E402
from probe import ProbeError  # noqa: E402
from server import _mcp_tools_call, _mcp_tools_list  # noqa: E402


def _load_fixture(jobs_root: Path, *, prefix: str = "job-") -> Path:
    dest = jobs_root / f"{prefix}{JOB_ID}"
    shutil.copytree(FIXTURE, dest)
    return dest


def _text_blob(content: list[dict]) -> str:
    return "\n".join(c.get("text") or "" for c in content if c.get("type") == "text")


def _payload_from_content(content: list[dict]) -> dict:
    blob = _text_blob(content)
    # JSON is appended after the human-readable section
    start = blob.rfind("\n{")
    if start < 0:
        start = blob.find("{")
    else:
        start += 1
    return json.loads(blob[start:])


class TenthToolSchemaTests(unittest.TestCase):
    def test_ten_tools_and_manifest_schema(self):
        tools = _mcp_tools_list()
        self.assertGreaterEqual(len(tools), 10)
        names = [t["name"] for t in tools[:10]]
        self.assertEqual(names[-1], "video_reader_get_evidence_manifest")
        schema = tools[9]["inputSchema"]
        self.assertEqual(schema["required"], ["job_id"])
        self.assertEqual(schema["properties"]["detail_level"]["enum"], ["compact", "full"])
        self.assertEqual(schema["properties"]["detail_level"]["default"], "compact")


class EvidenceManifestTests(unittest.TestCase):
    def test_compact_and_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _load_fixture(root)
            compact = get_evidence_manifest(root, JOB_ID, "compact")
            full = get_evidence_manifest(root, JOB_ID, "full")
            pc = _payload_from_content(compact)
            pf = _payload_from_content(full)
            self.assertEqual(pc["detail_level"], "compact")
            self.assertEqual(pf["detail_level"], "full")
            self.assertEqual(pc["title"], "Synthetic Demo Video")
            self.assertEqual(pc["channel"], "Calen Test Channel")
            self.assertEqual(pc["caption"]["type"], "manual")
            self.assertEqual(pc["caption"]["language"], "en")
            self.assertEqual(pc["transcript"]["chunk_count"], 2)
            self.assertEqual(len(pc["transcript"]["chunks"]), 2)
            self.assertEqual(pc["transcript"]["chunks"][0]["start_ts"], "0:00")
            self.assertEqual(pc["frames"]["selected_frame_count"], 5)
            self.assertEqual(pc["frames"]["duplicates_removed"], 2)
            reasons = {f["reason"] for f in pc["frames"]["frames"]}
            self.assertTrue(any("phrase" in r for r in reasons))
            self.assertTrue(any("scene" in r for r in reasons))
            batches = {f["batch_number"] for f in pc["frames"]["frames"]}
            self.assertEqual(batches, {1, 2})
            self.assertIn("index_metadata", pf)
            self.assertIn("completed_stages", pf["index_metadata"])
            self.assertIn("source_methods_present", pf["index_metadata"])
            self.assertGreaterEqual(len(pc["key_moments"]), 3)
            self.assertLessEqual(len(pc["key_moments"]), 8)
            self.assertTrue(pc["recommended_retrieval_order"])

            blob_c = _text_blob(compact)
            blob_f = _text_blob(full)
            for forbidden in (
                "PLACEHOLDER_FULL_TRANSCRIPT_BODY_SHOULD_NOT_APPEAR_IN_MANIFEST_OUTPUT",
                "SECRET_CHUNK_BODY_MUST_BE_OMITTED",
                "/9j/",
                "data:image",
            ):
                self.assertNotIn(forbidden, blob_c)
                self.assertNotIn(forbidden, blob_f)
            # No embedded image payload fields in JSON
            for blob in (blob_c, blob_f):
                self.assertNotIn('"mimeType"', blob)
                self.assertNotIn('"data":', blob)
                self.assertNotRegex(blob, r'"type"\s*:\s*"image"')
            # No image content parts
            self.assertTrue(all(c.get("type") == "text" for c in compact + full))

    def test_missing_transcript_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = _load_fixture(root)
            shutil.rmtree(dest / "chunks")
            meta_path = dest / "meta.json"
            meta = json.loads(meta_path.read_text())
            meta["transcript_available"] = False
            meta["transcript_chunk_count"] = 0
            meta["chunk_count"] = 0
            meta.pop("chunks", None)
            meta_path.write_text(json.dumps(meta, indent=2))
            payload = _payload_from_content(get_evidence_manifest(root, JOB_ID, "compact"))
            self.assertIn("transcript", payload["missing"])
            self.assertFalse(payload["transcript"]["available"])
            self.assertTrue(payload["frames"]["available"])
            self.assertEqual(payload["analysis_mode"], "visual_only")
            self.assertFalse(payload["spoken_dialogue_analyzed"])
            self.assertIn("audio content are not analyzed", payload["warning"])
            self.assertIn("audio content are not analyzed", payload["instruction"])

    def test_missing_frames_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = _load_fixture(root, prefix="tx-")
            (dest / "frames.json").unlink()
            (dest / "frame_batches.json").unlink()
            meta = json.loads((dest / "meta.json").read_text())
            meta["frames_available"] = False
            meta["frame_count"] = 0
            meta["frame_batch_count"] = 0
            (dest / "meta.json").write_text(json.dumps(meta, indent=2))
            payload = _payload_from_content(get_evidence_manifest(root, JOB_ID, "full"))
            self.assertIn("frames", payload["missing"])
            self.assertFalse(payload["frames"]["available"])
            self.assertTrue(payload["transcript"]["available"])
            self.assertEqual(payload["transcript"]["chunks"][1]["end_ts"], "2:00")

    def test_invalid_and_expired_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ProbeError) as ctx:
                require_job(root, "missingjob99")
            self.assertEqual(ctx.exception.code, "job_not_found")

            dest = _load_fixture(root)
            meta = json.loads((dest / "meta.json").read_text())
            meta["expires_ts"] = time.time() - 10
            (dest / "meta.json").write_text(json.dumps(meta, indent=2))
            with self.assertRaises(ProbeError) as ctx2:
                get_evidence_manifest(root, JOB_ID, "compact")
            self.assertEqual(ctx2.exception.code, "job_expired")

            with self.assertRaises(ProbeError):
                require_job(root, "../badid!!")

    def test_mcp_tools_call_wiring(self):
        # Use a temp jobs root by monkeypatching server.JOBS_DIR
        import server as server_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _load_fixture(root)
            old = server_mod.JOBS_DIR
            server_mod.JOBS_DIR = root
            try:
                result = _mcp_tools_call(
                    "video_reader_get_evidence_manifest",
                    {"job_id": JOB_ID, "detail_level": "compact"},
                )
                self.assertFalse(result.get("isError"))
                payload = _payload_from_content(result["content"])
                self.assertEqual(payload["job_id"], JOB_ID)
            finally:
                server_mod.JOBS_DIR = old


if __name__ == "__main__":
    unittest.main()
