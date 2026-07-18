# ChatGPT → Calen Video Reader (v1.0.0-rc1)

Live URL + PIN: `VIDEO_READER_CONNECTION.txt`.

## Create / refresh connector

1. ChatGPT → Settings → Apps / Connectors → custom MCP (HTTPS).
2. **Server URL:** `https://<tunnel-host>/mcp`
3. Auth: OAuth → Gateway PIN from connection file.
4. Refresh tools after deploy so all **eleven** tools appear (including `video_reader_get_evidence_manifest` and `video_reader_get_evidence_timeline`).

## Full end-to-end test prompt (recommended)

Use a short public captioned YouTube video such as  
`https://www.youtube.com/watch?v=jNQXAC9IVRw`.

1. Probe the URL.
2. Prepare transcript (en).
3. Prepare frames with `frame_mode=combined`, reusing the transcript `job_id`.
4. Poll job status until frames are ready (if needed).
5. Call **`video_reader_get_evidence_manifest`** (`detail_level=compact`) and use the index to decide what to fetch.
6. Call **`video_reader_get_evidence_timeline`** to align concise captions, representative frames, stable evidence IDs, and visual gaps.
7. Fetch only cited transcript chunks (not necessarily every chunk).
8. Fetch cited key-moment frame batches and visually inspect images with timestamps.
9. Call `get_frames_near_timestamp` only for a relevant gap reported by the timeline.
10. Before answering “what applies to my setup”, query **Calen MemPalace** for the current authoritative lab inventory.
11. Keep the written analysis concise (under ~1000 words for short demos).
12. Call `cleanup_job` when finished.

## Orchestration notes

Prefer **evidence_manifest → selective chunk/batch retrieval** over downloading every chunk and every batch. Video Reader does not store Jeff’s Home Assistant / Proxmox topology. Always pull current setup from MemPalace before setup-specific recommendations.

Use the manifest as the complete retrieval inventory and the timeline as the compact evidence-linked narrative. Neither returns images or full transcript bodies.
