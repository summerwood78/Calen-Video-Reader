# Calen Video Reader

Turn public YouTube videos into structured evidence ChatGPT can use.

**Hosted ChatGPT connector (current name):** `Calen -Video-Reader-v4`

(`-v4` is the live connector label only—not the permanent product brand.)

---

## Product overview

ChatGPT cannot watch a YouTube video by itself. Useful analysis needs captions when they exist, representative frames when they matter, and a compact way to decide what to retrieve next.

Calen Video Reader is an OAuth-protected remote MCP service that:

- probes a public YouTube URL
- prepares timestamped captions when available
- extracts representative frames (≤720p temporary download)
- returns an evidence manifest and an evidence-linked timeline so the model can fetch only what it needs

When captions are unavailable, the app continues in **visual-only** mode. It explicitly discloses that spoken dialogue and other audio content were not analyzed—so speech, music, sound effects, and similar audio are out of scope for that run.

---

## Judge Fast Path — Hosted Demo

**No local build is required.** A hosted demo instance is available for judges who already have ChatGPT web custom MCP / developer access.

| Item | Where |
|------|--------|
| Hosted connector name | `Calen -Video-Reader-v4` |
| MCP endpoint | Private **Devpost Testing Instructions** → `[MCP ENDPOINT]` |
| Temporary judge authorization PIN | Private **Devpost Testing Instructions** → `[JUDGE PIN]` |

Do **not** put the PIN, tokens, or other secrets in this repository.

### Setup (hosted)

1. Open ChatGPT on the web.
2. Open **Settings → Apps**.
3. Enable **Developer Mode** if required.
4. Select **Create**.
5. Enter the hosted MCP URL from the private testing instructions.
6. Select **OAuth** authentication.
7. Scan the tools.
8. Complete authorization using the supplied judge PIN.
9. Create or select **Calen -Video-Reader-v4**.
10. Open a new chat and run a sample prompt below.

**Expected discovery:** exactly **11** MCP tools. The test video can be probed without rebuilding the backend.

---

## Judge sample tests

### Captioned quick test

```text
Use Calen -Video-Reader-v4 and run video_reader_probe_url on:
https://www.youtube.com/watch?v=jNQXAC9IVRw

Tell me only:
- whether the call succeeded
- video title
- duration
- whether captions are available
- whether the thumbnail was returned
```

**Expected result**

- Title: Me at the zoo
- Duration: about 19 seconds
- Captions available
- Thumbnail returned

### Captionless visual-only test

```text
Use Calen -Video-Reader-v4 with:
https://www.youtube.com/watch?v=aqz-KE-bpKQ

If captions are unavailable, continue with frame preparation, evidence manifest,
and evidence timeline.

Report:
- caption availability
- analysis mode
- whether spoken dialogue was analyzed
- prepared frame count
- timeline entry count
- visual reference count
- whether visual-only fallback succeeded
- a short summary based only on visual evidence

Clearly state that speech, music, sound effects, and other audio were not analyzed.
```

Frame and timeline counts can vary with sampling; the README does not promise exact numbers.

---

## Key capabilities

Calen Video Reader exposes **exactly 11** MCP tools. In practice that covers:

- **YouTube URL probing** — metadata + thumbnail (no full video download for probe)
- **Caption discovery and transcript preparation** — manual captions preferred, automatic fallback
- **Representative frame extraction** — temporary ≤720p stream; scene / interval / phrase-aware selection
- **Frames near a timestamp** — on-demand inspection of visual gaps
- **Evidence manifest** — compact or full index (no images, no full transcript text)
- **Evidence-linked timeline** — concise caption↔frame alignment with stable evidence IDs
- **Captionless visual-only fallback** — continue with frames + manifest + timeline when captions are missing
- **Job status, cleanup, and ~2 hour temporary retention** — analysis artifacts are not permanent storage
- **OAuth-protected remote MCP** — S256 PKCE, PIN consent
- **Persistent OAuth sessions** — hashed token records survive routine container recreation

---

## Supported platforms

### Hosted client (verified)

- ChatGPT web with custom MCP app / developer access
- OAuth with S256 PKCE
- Public YouTube watch URLs
- Captioned and captionless (visual-only) workflows
- Exercised with a Chromium-based browser

### Server (verified)

- Raspberry Pi OS / Linux ARM64
- Docker Engine + Docker Compose
- Persistent Docker volume for `/data`
- FFmpeg and yt-dlp provided by the container image

### Not supported / not verified

- ChatGPT mobile custom MCP setup
- Private, age-restricted, playlist, or livestream YouTube URLs
- Non-YouTube sources
- Videos longer than **20 minutes**
- Concurrent multi-instance writers on the same persistent store
- Native Windows or macOS server installs outside Docker

---

## Self-hosted installation

Self-hosting requires an **HTTPS** MCP URL that ChatGPT can reach (local `http://127.0.0.1:8887/mcp` alone is not enough for ChatGPT).

There is no checked-in `.env.example`. Create `deploy/.env` yourself (gitignored). Never commit a production PIN.

```bash
git clone <repository-url> Calen-Video-Reader
cd Calen-Video-Reader
git checkout build-week-codex-submission

# Required: GATEWAY_PIN. Optional: listen host/port and public base URL.
umask 077
cat > deploy/.env <<'EOF'
GATEWAY_PIN=<your-private-pin>
GATEWAY_LISTEN_HOST=0.0.0.0
GATEWAY_LISTEN_PORT=8887
PUBLIC_BASE_URL=https://<your-https-host>
EOF
chmod 600 deploy/.env

docker compose up -d --build

# Health (JSON: status == ok)
curl -sS http://127.0.0.1:8887/healthz

# Local MCP path (ChatGPT still needs the public HTTPS URL)
# http://127.0.0.1:8887/mcp
```

Optional HTTPS tunnel helper on this host layout: `scripts/run-tunnel.sh` (see also `deploy/calen-video-reader-tunnel.service`). After the tunnel is up, point ChatGPT at `https://<your-https-host>/mcp` and authorize with your private `GATEWAY_PIN`.

Useful environment variables (from the image / compose / server):

| Variable | Role |
|----------|------|
| `GATEWAY_PIN` | Required OAuth consent PIN |
| `GATEWAY_LISTEN_HOST` / `GATEWAY_LISTEN_PORT` | Listen address (default `0.0.0.0:8887`) |
| `PUBLIC_BASE_URL` | Preferred public origin for OAuth metadata |
| `STATE_DIR` | Persistent data root (default `/data` in Docker) |
| `TRANSCRIPT_JOB_TTL_SECONDS` | Job TTL (default `7200`) |
| `JOB_STORAGE_LIMIT_BYTES` | Temp storage cap (default ~2 GiB) |
| `GATEWAY_TOKEN_TTL` | Access-token lifetime seconds (default `86400`) |

Compose service name: `video-reader`. Image tag: `calen-video-reader:local`. Volume: `video-reader-data` → `/data`.

---

## Configuration and security

- OAuth 2.1-style flow with dynamic client registration and **S256 PKCE**
- Client registrations persist under `/data/oauth-clients.json`
- Access/refresh **token records** persist under `/data/oauth-tokens.json` as **SHA-256 hashes only** (raw bearer/refresh tokens are not stored there)
- Client and token files are written atomically with mode **`0600`**
- Authorization codes are short-lived and memory-only (an interrupted code exchange must be retried)
- Refresh tokens are issued when the client requests `offline_access` and supports the `refresh_token` grant
- Temporary analysis jobs expire after about **two hours**; videos and extracted artifacts are not intended as permanent storage

---

## Architecture

```text
ChatGPT web
  → OAuth-protected remote MCP (/mcp)
  → Calen Video Reader
  → yt-dlp / YouTube captions / FFmpeg
  → transcript, frames, evidence manifest, evidence timeline
  → structured text + ImageContent results back to ChatGPT
```

```mermaid
flowchart LR
  A[ChatGPT web] --> B[OAuth MCP /mcp]
  B --> C[Calen Video Reader]
  C --> D[yt-dlp / captions / FFmpeg]
  D --> E[Transcript + frames + manifest + timeline]
  E --> A
```

---

## Build Week work

| Layer | What |
|-------|------|
| **Foundation** | Dockerized OAuth MCP, YouTube probe, captions, frames, job storage, cleanup |
| **Build Week baseline** | `video_reader_get_evidence_manifest` — selective retrieval index |
| **Codex-assisted follow-ons** | `video_reader_get_evidence_timeline`, captionless visual-only recovery, persistent hashed OAuth tokens across restarts, test/CI and deployment hardening |

Codex did **not** build the entire original project; it extended a working Video Reader foundation for the Build Week submission.

Branch: `build-week-codex-submission`. Server version string: `1.0.0-rc1`.

---

## Reliability and testing

- **71** complete-suite unit/integration tests passing
- **15** focused public OAuth MCP tests
- Isolated and live container-restart checks for persistent OAuth sessions
- Exactly **11** MCP tools discovered after connect
- Captioned and captionless (visual-only) runtime acceptance exercised

---

## Known limitations

- Public YouTube watch URLs only; max duration **20 minutes**
- No Whisper / OpenAI API / local LLM transcription in this project
- Without captions, audio is not transcribed; visual-only summaries cannot describe speech, music, or sound effects
- Temporary jobs expire (~2 hours); one heavy download/frame job at a time
- Single-instance persistent storage design
- Hosted demo availability depends on the demo host and HTTPS tunnel remaining online

---

## Privacy and credential warning

Never commit a production PIN, OAuth token, client secret, authorization code, or private testing credential.

Judge credentials are supplied **only** through private **Devpost Testing Instructions**.

Local secrets belong in gitignored files such as `deploy/.env` and `VIDEO_READER_CONNECTION.txt`.

---

## Development smoke test

```bash
PYTHONPATH=app GATEWAY_PIN=dev python3 -m unittest discover -s tests -v
```

See also `docs/CHATGPT_SETUP.md` and `docs/BUILD_WEEK_CODEX_CHANGES.md`.
