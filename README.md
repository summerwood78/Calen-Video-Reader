# Calen Video Reader

Dockerized remote MCP service (OAuth + streamable HTTP at `/mcp`) for YouTube caption + visual analysis.

**Version:** `1.0.0-rc1` (rollback tag: `video-reader-v0.3.0-known-good`)

## MCP tools (10)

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

## Recommended ChatGPT orchestration

1. `video_reader_probe_url`
2. `video_reader_prepare_transcript`
3. `video_reader_prepare_frames` (reuse `job_id` when possible)
4. Poll `video_reader_get_job_status` until frames ready (if processing)
5. **`video_reader_get_evidence_manifest`** (`detail_level=compact`) — plan retrieval from the index
6. `video_reader_get_transcript_chunk` only for needed chunk ranges
7. `video_reader_get_frame_batch` only for needed / key-moment batches
8. `video_reader_get_frames_near_timestamp` for visual gaps
9. Retrieve Jeff’s current setup from **Calen MemPalace** before setup-specific advice
10. Final report (keep short analyses under ~1000 words)
11. `video_reader_cleanup_job`

Do **not** hardcode Home Assistant / Proxmox inventory into Video Reader — fetch live context from MemPalace.

## Build Week demo

Branch `build-week-codex-submission` adds the tenth tool so agents can inspect a job’s evidence map before pulling heavy content. Use a short public captioned YouTube video, prepare transcript + frames, call `video_reader_get_evidence_manifest`, then retrieve only the chunks/batches required for a concise answer.

### Short-analysis prompt (under 1000 words)

> Probe and prepare transcript + frames for this YouTube URL. Call `video_reader_get_evidence_manifest` (compact). Using only the index, fetch at most the transcript chunks and frame batches needed. Summarize what the video shows and any actionable setup notes in under 1000 words. Query Calen MemPalace before claiming anything about my lab. Cleanup the job when done.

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
