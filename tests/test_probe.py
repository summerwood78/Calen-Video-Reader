#!/usr/bin/env python3
"""Unit tests for video_reader_probe_url helpers (no network required for URL parsing)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from probe import (  # noqa: E402
    MAX_DURATION_SECONDS,
    ProbeError,
    extract_youtube_video_id,
    format_duration,
    normalize_youtube_url,
    probe_error_to_mcp_content,
    probe_result_to_mcp_content,
    probe_youtube_url,
    ProbeResult,
)


class FormatDurationTests(unittest.TestCase):
    def test_minutes(self):
        self.assertEqual(format_duration(125), "2:05")

    def test_hours(self):
        self.assertEqual(format_duration(3661), "1:01:01")


class ExtractIdTests(unittest.TestCase):
    def test_watch_url(self):
        self.assertEqual(
            extract_youtube_video_id("https://www.youtube.com/watch?v=jNQXAC9IVRw"),
            "jNQXAC9IVRw",
        )

    def test_youtu_be(self):
        self.assertEqual(extract_youtube_video_id("https://youtu.be/jNQXAC9IVRw"), "jNQXAC9IVRw")

    def test_shorts(self):
        self.assertEqual(
            extract_youtube_video_id("https://www.youtube.com/shorts/jNQXAC9IVRw"),
            "jNQXAC9IVRw",
        )

    def test_reject_playlist(self):
        with self.assertRaises(ProbeError) as ctx:
            extract_youtube_video_id("https://www.youtube.com/playlist?list=PLtest")
        self.assertEqual(ctx.exception.code, "playlist_not_supported")

    def test_reject_live_path(self):
        with self.assertRaises(ProbeError) as ctx:
            extract_youtube_video_id("https://www.youtube.com/live/jNQXAC9IVRw")
        self.assertEqual(ctx.exception.code, "livestream_not_supported")

    def test_reject_vimeo(self):
        with self.assertRaises(ProbeError) as ctx:
            extract_youtube_video_id("https://vimeo.com/12345")
        self.assertEqual(ctx.exception.code, "unsupported_site")

    def test_normalize(self):
        self.assertEqual(
            normalize_youtube_url("jNQXAC9IVRw"),
            "https://www.youtube.com/watch?v=jNQXAC9IVRw",
        )


class ProbeContentTests(unittest.TestCase):
    def test_error_content(self):
        content = probe_error_to_mcp_content(ProbeError("unsupported_site", "nope"))
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("unsupported_site", content[0]["text"])

    def test_success_content_has_image(self):
        result = ProbeResult(
            job_id="abc",
            video_url="https://www.youtube.com/watch?v=jNQXAC9IVRw",
            video_id="jNQXAC9IVRw",
            title="Me at the zoo",
            channel="jawed",
            duration_seconds=19,
            duration_readable="0:19",
            captions_available=False,
            caption_languages=[],
            thumbnail_b64="aGVsbG8=",
            thumbnail_mime="image/jpeg",
        )
        content = probe_result_to_mcp_content(result)
        types = [c["type"] for c in content]
        self.assertEqual(types, ["text", "image"])
        self.assertEqual(content[1]["mimeType"], "image/jpeg")
        text = content[0]["text"]
        payload = json.loads(text[text.rfind("\n{") + 1 :])
        self.assertEqual(payload["analysis_mode"], "visual_only_available")
        self.assertFalse(payload["spoken_dialogue_analyzed"])
        self.assertEqual(
            payload["recommended_next_step"],
            {
                "tool": "video_reader_prepare_frames",
                "arguments": {
                    "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                    "frame_mode": "combined",
                },
            },
        )
        self.assertIn("audio content are not analyzed", payload["warning"])


class ProbeYoutubeIntegrationTests(unittest.TestCase):
    """Uses mocked yt-dlp extract_info + thumbnail download (no network)."""

    def test_probe_happy_path(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x01" * 32
        info = {
            "id": "jNQXAC9IVRw",
            "title": "Me at the zoo",
            "channel": "jawed",
            "duration": 19,
            "thumbnail": "https://i.ytimg.com/vi/jNQXAC9IVRw/hqdefault.jpg",
            "thumbnails": [{"url": "https://i.ytimg.com/vi/jNQXAC9IVRw/hqdefault.jpg"}],
            "subtitles": {"en": [{"ext": "vtt"}]},
            "automatic_captions": {},
            "availability": "public",
            "is_live": False,
            "webpage_url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
        }

        fake_ydl = mock.MagicMock()
        fake_ydl.__enter__.return_value.extract_info.return_value = info
        fake_ydl.__exit__.return_value = False

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict("sys.modules", {"yt_dlp": mock.MagicMock()}):
                # Re-import after injecting fake module is hard; patch YoutubeDL on probe module.
                import probe as probe_mod

                with mock.patch.object(probe_mod, "probe_youtube_url"):
                    pass

            import probe as probe_mod

            with mock.patch("yt_dlp.YoutubeDL", return_value=fake_ydl):
                with mock.patch.object(probe_mod, "_download_thumbnail", return_value=(png, "image/png")):
                    result = probe_mod.probe_youtube_url(
                        "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                        Path(tmp),
                    )
            self.assertEqual(result.video_id, "jNQXAC9IVRw")
            self.assertEqual(result.title, "Me at the zoo")
            self.assertEqual(result.duration_seconds, 19)
            self.assertTrue(result.captions_available)
            self.assertIn("en", result.caption_languages)
            self.assertEqual(result.thumbnail_mime, "image/png")
            # Job dir cleaned up
            leftover = list(Path(tmp).glob("job-*"))
            self.assertEqual(leftover, [])

    def test_reject_too_long(self):
        info = {
            "id": "jNQXAC9IVRw",
            "title": "Long",
            "channel": "Ch",
            "duration": MAX_DURATION_SECONDS + 30,
            "thumbnail": "https://example.com/t.jpg",
            "subtitles": {},
            "automatic_captions": {},
            "is_live": False,
        }
        fake_ydl = mock.MagicMock()
        fake_ydl.__enter__.return_value.extract_info.return_value = info
        fake_ydl.__exit__.return_value = False
        png = b"\x89PNG\r\n\x1a\n" + b"\x01" * 8

        import probe as probe_mod

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("yt_dlp.YoutubeDL", return_value=fake_ydl):
                with mock.patch.object(probe_mod, "_download_thumbnail", return_value=(png, "image/png")):
                    with self.assertRaises(ProbeError) as ctx:
                        probe_mod.probe_youtube_url(
                            "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                            Path(tmp),
                        )
            self.assertEqual(ctx.exception.code, "duration_too_long")


if __name__ == "__main__":
    unittest.main()
