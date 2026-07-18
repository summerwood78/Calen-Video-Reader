# Calen Video Reader

Dockerized remote MCP service (OAuth + streamable HTTP at `/mcp`) for YouTube caption + visual analysis.

**Version:** `1.0.0-rc1` (rollback tag: `video-reader-v0.3.0-known-good`)

## MCP tools (11)

| Tool | Purpose |
|------|---------|
| `video_reader_test_image` | Bundled PNG ImageContent smoke test |
| `video_reader_probe_url` | Metadata + thumbnail ImageContent |
| `video_reader_prepare_transcript` | YouTube captions → timestamped chunks |
| `video_reader_get_transcript_chunk` | Fetch one transcript chunk |
| `video_reader_prepare_frames` | ≤720p temp download + scene/interval/phrase frames |
| `video_reader_get_frame_batch` | Batch of frames as ImageContent |
| `video_reader_get_frames_near_timestamp` | On-demand frames around a timestamp |
| `video_reader_get_job_status` | Job state / progress / storage |
| `video_reader_cleanup_job` | Idempotent temp cleanup |
| `video_reader_get_evidence_manifest` | Compact/full evidence index (no images / no full transcript text) |
| `video_reader_get_evidence_timeline` | Compact caption+frame timeline with evidence IDs and gap recommendations |

## Recommended ChatGPT orchestration

1. `video_reader_probe_url`
2. If captions are available: `video_reader_prepare_transcript`, then `video_reader_prepare_frames` reusing its `job_id`
3. If captions are unavailable: skip transcript preparation and call `video_reader_prepare_frames` without `job_id` using `frame_mode=combined`
4. Poll `video_reader_get_job_status` until frames ready (if processing)
5. **`video_reader_get_evidence_manifest`** (`detail_level=compact`) — plan retrieval from the index
6. **`video_reader_get_evidence_timeline`** — align concise captions with representative frames and identify gaps
7. `video_reader_get_transcript_chunk` only for cited chunk ranges
8. `video_reader_get_frame_batch` only for cited / key-moment batches
9. `video_reader_get_frames_near_timestamp` only for relevant timeline gaps
10. Retrieve Jeff’s current setup from **Calen MemPalace** before setup-specific advice
11. Final report (keep short analyses under ~1000 words)
12. `video_reader_cleanup_job`

Do **not** hardcode Home Assistant / Proxmox inventory into Video Reader — fetch live context from MemPalace.

Captionless videos use visual-only analysis. Frames and scene changes can still be inspected, but spoken dialogue and other audio content are not analyzed.

## OAuth persistence

OAuth client registrations remain in `/data/oauth-clients.json`. Access and refresh token records are stored separately in `/data/oauth-tokens.json` so authorized connectors survive normal container recreation. The token file contains SHA-256 hashes only—never raw bearer or refresh tokens—and is atomically written with mode `0600`.

Access tokens last one day by default. A rotating refresh token is issued only when the client requests `offline_access` and is registered for the `refresh_token` grant. Refresh use preserves the original client, scope, and resource; the prior refresh token is revoked and cannot be replayed. Authorization codes remain short-lived and memory-only, so an OAuth exchange interrupted by a restart must be retried.

## Build Week demo

Branch `build-week-codex-submission` adds the tenth tool so agents can inspect a job’s evidence map before pulling heavy content. Use a short public captioned YouTube video, prepare transcript + frames, call `video_reader_get_evidence_manifest`, then retrieve only the chunks/batches required for a concise answer.

The appended eleventh tool, `video_reader_get_evidence_timeline`, is the first post-`pre-codex-build-week-base` Codex-owned feature. The manifest remains the complete lightweight inventory; the timeline deterministically joins bounded caption excerpts to at most two representative frames per entry, emits stable evidence IDs, and recommends on-demand extraction for at most eight visual gaps. It returns text/JSON only and does not alter jobs or retrieve media.

### Short-analysis prompt (under 1000 words)

> Probe and prepare transcript + frames for this YouTube URL. Call `video_reader_get_evidence_manifest` (compact), then `video_reader_get_evidence_timeline`. Fetch only evidence cited by the timeline and investigate only relevant reported gaps. Summarize what the video shows and any actionable setup notes in under 1000 words. Query Calen MemPalace before claiming anything about my lab. Cleanup the job when done.

## Limits

- YouTube only, ≤20 minutes, public watch URLs
- No Whisper / OpenAI / local LLM / permanent video storage
- Temp jobs ~2h TTL; global temp storage limit ~2 GiB
- One heavy download/frame job at a time

## Rollback

```bash
cd /home/pigeondust/Calen-Video-Reader
git checkout video-reader-v0.3.0-known-good
docker compose up -d --build
sudo systemctl restart calen-video-reader-tunnel.service
```

## Dev

```bash
PYTHONPATH=app GATEWAY_PIN=dev python3 -m unittest discover -s tests -v
docker compose up -d --build
```

See `docs/CHATGPT_SETUP.md`, `docs/BUILD_WEEK_CODEX_CHANGES.md`, and `VIDEO_READER_CONNECTION.txt`.
