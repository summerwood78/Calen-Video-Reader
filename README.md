# Calen Video Reader

Dockerized remote MCP service (OAuth + streamable HTTP at `/mcp`) for YouTube caption + visual analysis.

**Version:** `1.0.0-rc1` (rollback tag: `video-reader-v0.3.0-known-good`)

## MCP tools (9)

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

## Recommended ChatGPT orchestration

1. `video_reader_probe_url`
2. `video_reader_prepare_transcript`
3. `video_reader_get_transcript_chunk` for each chunk
4. `video_reader_prepare_frames` (reuse `job_id` when possible)
5. `video_reader_get_job_status` until frames ready (if processing)
6. `video_reader_get_frame_batch` for each batch
7. `video_reader_get_frames_near_timestamp` for visual gaps
8. Retrieve Jeff’s current setup from **Calen MemPalace** before setup-specific advice
9. Final report
10. `video_reader_cleanup_job`

Do **not** hardcode Home Assistant / Proxmox inventory into Video Reader — fetch live context from MemPalace.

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

See `docs/CHATGPT_SETUP.md` and `VIDEO_READER_CONNECTION.txt`.
