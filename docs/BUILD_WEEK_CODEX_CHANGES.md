# Build Week Codex Changes

## Baseline

- Branch base: `feature/full-visual-mvp` at `e186aa2` (or later on that branch).
- Server version remains **`1.0.0-rc1`**.
- Known-good rollback tag unchanged: `video-reader-v0.3.0-known-good`.
- Submission branch: `build-week-codex-submission` (do not rewrite `feature/full-visual-mvp` history).

## Codex additions

Tenth MCP tool **`video_reader_get_evidence_manifest`**: a read-only evidence index for an existing job so ChatGPT can plan selective retrieval instead of fetching every transcript chunk and frame batch.

- Compact: title, channel, duration, caption type/language, chunk timestamp ranges, selected frames (timestamp/reason/batch), duplicates removed, key moments, recommended retrieval order, job state/expiry/storage, short retrieval instruction.
- Full: richer index metadata (segment counts, source methods, batch ranges, completed stages).
- Never returns base64 images or full transcript/chunk body text.
- No download / ffmpeg / yt-dlp — reads `meta.json`, `frames.json`, `frame_batches.json`, and chunk index only.
- Partial jobs (transcript-only or frames-only) are supported with explicit `missing` fields.

The manifest and all work through tag **`pre-codex-build-week-base`** are the pre-Codex Cursor baseline. The first substantial post-baseline Codex-owned feature is the appended eleventh tool, **`video_reader_get_evidence_timeline`**.

- Bounded, deterministic caption+frame alignment in at most 4–24 chronological entries.
- At most two ranked representative frames per entry and eight actionable gaps.
- Stable transcript, frame, timeline-entry, and gap evidence IDs.
- No images, base64, filenames, hashes, full transcript dumps, media retrieval, or job mutations.
- The manifest remains the complete lightweight inventory; the timeline is the compact aligned evidence narrative.

## Files

| Path | Change |
|------|--------|
| `app/manifest.py` | New `get_evidence_manifest` |
| `app/timeline.py` | Post-baseline `get_evidence_timeline` synthesis |
| `app/server.py` | Register + wire 10th tool; keep `SERVER_VERSION=1.0.0-rc1` |
| `Dockerfile` | `COPY app/manifest.py` |
| `tests/fixtures/synthetic_job/` | JSON-only synthetic job (no JPEG) |
| `tests/test_evidence_manifest.py` | Schema + compact/full + partial/expired |
| `tests/test_evidence_timeline.py` | Schema + alignment + bounds + gaps + partial jobs + dispatcher |
| `tests/test_offline_job_lifecycle.py` | Offline fixture → manifest → cleanup |
| `tests/test_frames_jobs.py` | Nine → ten tools |
| `.github/workflows/ci.yml` | unittest + schema assert + docker build |
| `README.md` | 10-tool table, Build Week demo, orchestration |
| `docs/CHATGPT_SETUP.md` | Evidence manifest in recommended flow |
| `docs/BUILD_WEEK_CODEX_CHANGES.md` | This document |

## Tests

```bash
PYTHONPATH="app:.venv/lib/python3.11/site-packages" GATEWAY_PIN=ci STATE_DIR=/tmp/cvr-ci \
  python3 -m unittest discover -s tests -v
PYTHONPATH="app:.venv/lib/python3.11/site-packages" GATEWAY_PIN=ci STATE_DIR=/tmp/cvr-ci \
  python3 -c "from server import _mcp_tools_list; t=_mcp_tools_list(); assert len(t)==11; assert t[-1]['name']=='video_reader_get_evidence_timeline'; print('SCHEMA_OK', len(t))"
docker build -t calen-video-reader:ci .
```

## Limitations

- Manifest quality depends on job files already present; it does not create transcript/frames.
- Key moments are heuristic (phrase / scene / temporal coverage), not an LLM summary.
- Full mode still omits bodies — clients must call chunk/batch tools for content.
- Timeline grouping and gap classification are deterministic heuristics, not model-generated interpretation.
- Legacy jobs without `segments.json` receive a range-only timeline with `missing_detail=["transcript_segments"]`.

## Rollback

```bash
cd /home/pigeondust/Calen-Video-Reader
git checkout video-reader-v0.3.0-known-good
# or return to feature/full-visual-mvp before this branch’s commits
```

Do not move or rewrite the `video-reader-v0.3.0-known-good` tag.

## UX improvement

After `prepare_transcript` / `prepare_frames`, call **`video_reader_get_evidence_manifest`** once, then fetch only the chunks and batches needed for the question. This cuts token/image load and makes short analyses practical under a ~1000-word answer budget.
