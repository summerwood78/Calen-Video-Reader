# Calen Video Reader

Dockerized remote MCP service (OAuth + streamable HTTP at `/mcp`) for video tooling.

## Tools

| Tool | Purpose |
|------|---------|
| `video_reader_test_image` | Smoke test: bundled PNG as MCP `ImageContent` |
| `video_reader_probe_url` | YouTube metadata + thumbnail `ImageContent` (no video download) |
| `video_reader_prepare_transcript` | Fetch/normalize YouTube captions into timestamped chunks (manual → auto) |
| `video_reader_get_transcript_chunk` | Return one stored transcript chunk by `job_id` + `chunk_number` |

### Limits (current milestones)

- YouTube only (`youtube.com` / `youtu.be`)
- Max duration **20 minutes**
- Rejects playlists, livestreams, private / age-restricted videos, other sites
- Captions from YouTube only (manual preferred, automatic fallback) — **no Whisper / no OpenAI / no local LLM**
- No full video download, frame extraction, or audio transcription yet
- Transcript jobs expire (~2 hours) and are cleaned up from `/data/jobs`

## Quick start

```bash
cd /home/pigeondust/Calen-Video-Reader
docker compose up -d --build
curl -sS http://127.0.0.1:8887/healthz
PYTHONPATH=app python3 -m unittest discover -s tests -v
```

Connection details: `VIDEO_READER_CONNECTION.txt` (updated by the tunnel script).

## Tunnel

```bash
sudo systemctl enable --now calen-video-reader-tunnel.service
```

See `docs/CHATGPT_SETUP.md`.

## Ports

- Video Reader: **8887** (MemPalace uses **8765** / **8787**)
