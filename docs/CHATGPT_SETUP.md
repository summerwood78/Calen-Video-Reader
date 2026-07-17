# ChatGPT → Calen Video Reader

Live URL + PIN: `VIDEO_READER_CONNECTION.txt`.

## Connector

1. ChatGPT → Settings → Apps / Connectors → custom MCP (HTTPS).
2. Server URL: `https://<tunnel-host>/mcp`
3. OAuth → enter Gateway PIN.
4. Tools:
   - `video_reader_test_image`
   - `video_reader_probe_url` — `{ "url": "https://www.youtube.com/watch?v=…" }`
   - `video_reader_prepare_transcript` — `{ "url": "…", "language": "en" }`
   - `video_reader_get_transcript_chunk` — `{ "job_id": "…", "chunk_number": 1 }`

## Recommended caption test

Use a short public video with English captions, e.g. **Me at the zoo**  
`https://www.youtube.com/watch?v=jNQXAC9IVRw` (automatic captions), or any ≤20‑minute YouTube video with manual English captions when available.

Flow: `prepare_transcript` → note `job_id` and chunk ranges → `get_transcript_chunk` for each chunk.
