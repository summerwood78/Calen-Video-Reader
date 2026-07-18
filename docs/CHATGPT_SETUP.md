# ChatGPT → Calen Video Reader (v1.0.0-rc1)

Live URL + PIN: `VIDEO_READER_CONNECTION.txt`.

## Create / refresh connector

1. ChatGPT → Settings → Apps / Connectors → custom MCP (HTTPS).
2. **Server URL:** `https://<tunnel-host>/mcp`
3. Auth: OAuth → Gateway PIN from connection file.
4. Refresh tools after deploy so all **eleven** tools appear (including `video_reader_get_evidence_manifest` and `video_reader_get_evidence_timeline`).

## OAuth across restarts

ChatGPT normally requests `openid offline_access mcp`. Video Reader persists hashed access/refresh token records in `/data/oauth-tokens.json`, allowing an existing authorization to survive container recreation and allowing expired access to renew through a rotating refresh token. Raw tokens are never stored. Client registrations continue to use the unchanged `/data/oauth-clients.json` format.

After the persistence feature is deployed, complete OAuth once to establish persistent token records. A restart during the short authorization-code exchange may require retrying that exchange, but a completed connector authorization should not require deleting or recreating the app after routine restarts.

## Full end-to-end test prompt (recommended)

Use a short public captioned YouTube video such as  
`https://www.youtube.com/watch?v=jNQXAC9IVRw`.

1. Probe the URL.
2. If captions are available, prepare transcript (en), then prepare frames with `frame_mode=combined` while reusing the transcript `job_id`.
3. If captions are unavailable, skip transcript preparation and prepare frames with `frame_mode=combined` without a `job_id`.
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

For captionless videos, explicitly report that analysis is visual-only: spoken dialogue and other audio content were not analyzed.
