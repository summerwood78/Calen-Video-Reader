# ChatGPT → Calen Video Reader (v1.0.0-rc1)

Live URL + PIN: `VIDEO_READER_CONNECTION.txt`.

## Create / refresh connector

1. ChatGPT → Settings → Apps / Connectors → custom MCP (HTTPS).
2. **Server URL:** `https://<tunnel-host>/mcp`
3. Auth: OAuth → Gateway PIN from connection file.
4. Refresh tools after deploy so all **nine** tools appear.

## Full end-to-end test prompt (recommended)

Use a short public captioned YouTube video such as  
`https://www.youtube.com/watch?v=jNQXAC9IVRw`.

1. Probe the URL.
2. Prepare transcript (en) and read every transcript chunk in order.
3. Prepare frames with `frame_mode=combined`, reusing the transcript `job_id`.
4. Poll job status until frames are ready (if needed).
5. Fetch every frame batch and visually inspect images with timestamps.
6. Pick an unclear moment and call `get_frames_near_timestamp`.
7. Before answering “what applies to my setup”, query **Calen MemPalace** for the current authoritative lab inventory.
8. Call `cleanup_job` when finished.

## Orchestration notes

Video Reader does not store Jeff’s Home Assistant / Proxmox topology. Always pull current setup from MemPalace before setup-specific recommendations.
