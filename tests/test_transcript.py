#!/usr/bin/env python3
"""Tests for transcript caption parsing, dedupe, chunking, and job IO."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from transcript import (  # noqa: E402
    Segment,
    cleanup_expired_jobs,
    dedupe_rolling_captions,
    format_segments_timestamped,
    get_transcript_chunk,
    parse_json3,
    parse_webvtt,
    split_into_chunks,
)
from probe import ProbeError  # noqa: E402


SAMPLE_VTT = """WEBVTT

00:00:00.000 --> 00:00:01.500
Hello world

00:00:01.500 --> 00:00:03.000
Hello world everyone

00:00:03.000 --> 00:00:05.000
This is a test
"""


class ParseTests(unittest.TestCase):
    def test_parse_webvtt(self):
        segs = parse_webvtt(SAMPLE_VTT)
        self.assertEqual(len(segs), 3)
        self.assertEqual(segs[0].text, "Hello world")
        self.assertAlmostEqual(segs[0].start, 0.0)
        self.assertAlmostEqual(segs[1].end, 3.0)

    def test_parse_json3(self):
        payload = {
            "events": [
                {
                    "tStartMs": 0,
                    "dDurationMs": 1000,
                    "segs": [{"utf8": "Hi"}, {"utf8": " there"}],
                },
                {
                    "tStartMs": 1000,
                    "dDurationMs": 1000,
                    "segs": [{"utf8": "Hi there friend"}],
                },
            ]
        }
        segs = parse_json3(json.dumps(payload))
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0].text, "Hi there")


class DedupeTests(unittest.TestCase):
    def test_rolling_merge(self):
        segs = [
            Segment(0, 1, "Hello"),
            Segment(1, 2, "Hello world"),
            Segment(2, 3, "Hello world"),
            Segment(3, 4, "Next line"),
        ]
        out = dedupe_rolling_captions(segs)
        self.assertEqual([s.text for s in out], ["Hello world", "Next line"])


class ChunkTests(unittest.TestCase):
    def test_split(self):
        segs = [Segment(i, i + 1, "word " * 50) for i in range(20)]
        chunks = split_into_chunks(segs, max_chars=500)
        self.assertGreater(len(chunks), 1)
        flat = [s for c in chunks for s in c]
        self.assertEqual(len(flat), 20)

    def test_format(self):
        text = format_segments_timestamped([Segment(0, 1.5, "Hi")])
        self.assertIn("Hi", text)
        self.assertIn("00:00.000", text)


class JobIOTests(unittest.TestCase):
    def test_missing_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ProbeError) as ctx:
                get_transcript_chunk("notarealjob12", 1, Path(tmp))
            self.assertEqual(ctx.exception.code, "job_not_found")

    def test_expired_cleanup_and_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = root / "tx-abc123xyz999"
            job.mkdir()
            (job / "meta.json").write_text(
                json.dumps(
                    {
                        "job_id": "abc123xyz999",
                        "created_ts": time.time() - 99999,
                        "expires_ts": time.time() - 10,
                        "chunk_count": 1,
                        "title": "t",
                    }
                ),
                encoding="utf-8",
            )
            removed = cleanup_expired_jobs(root, ttl_seconds=1)
            self.assertGreaterEqual(removed, 1)
            self.assertFalse(job.exists())


class PrepareLanguagePickTests(unittest.TestCase):
    def test_no_manual_or_automatic_captions(self):
        from transcript import _pick_caption_track

        with self.assertRaises(ProbeError) as ctx:
            _pick_caption_track({"subtitles": {}, "automatic_captions": {}}, "en")
        self.assertEqual(ctx.exception.code, "captions_unavailable")
        self.assertEqual(
            ctx.exception.message,
            "No captions (manual or automatic) are available for this video.",
        )

    def test_caption_track_without_download_url(self):
        from transcript import _prefer_format

        with self.assertRaises(ProbeError) as ctx:
            _prefer_format([{"ext": "vtt"}])
        self.assertEqual(ctx.exception.code, "captions_unavailable")

    def test_prefer_manual_en(self):
        from transcript import _pick_caption_track

        info = {
            "subtitles": {
                "en": [{"ext": "vtt", "url": "http://example/en.vtt"}],
                "es": [{"ext": "vtt", "url": "http://example/es.vtt"}],
            },
            "automatic_captions": {
                "en": [{"ext": "vtt", "url": "http://example/en-auto.vtt"}],
            },
        }
        lang, source, formats = _pick_caption_track(info, "en")
        self.assertEqual(lang, "en")
        self.assertEqual(source, "manual")
        self.assertTrue(formats[0]["url"].endswith("en.vtt"))

    def test_fallback_auto(self):
        from transcript import _pick_caption_track

        info = {
            "subtitles": {},
            "automatic_captions": {
                "en-US": [{"ext": "vtt", "url": "http://example/auto.vtt"}],
            },
        }
        lang, source, _formats = _pick_caption_track(info, "en")
        self.assertEqual(source, "automatic")
        self.assertTrue(lang.lower().startswith("en"))


if __name__ == "__main__":
    unittest.main()
