#!/usr/bin/env python3
"""Calen Video Reader — combined OAuth gateway + local MCP HTTP server.

Fixes ChatGPT "Failed to resolve OAuth client" by serving path-aware OAuth
discovery (/.well-known/oauth-authorization-server/mcp), solid DCR, optional
CIMD, and Host-derived public URLs (so quick-tunnel hostname churn stays correct).

Streamable HTTP MCP at /mcp with OAuth 2.1 (DCR, CIMD, PIN consent).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import copy
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime, timezone
from typing import Any
import base64

LISTEN_HOST = os.environ.get("GATEWAY_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("GATEWAY_LISTEN_PORT", "8887"))
PUBLIC_BASE_URL_ENV = os.environ.get("PUBLIC_BASE_URL", f"http://127.0.0.1:{LISTEN_PORT}").rstrip("/")
GATEWAY_PIN = os.environ.get("GATEWAY_PIN", "").strip()
TOKEN_TTL_SECONDS = int(os.environ.get("GATEWAY_TOKEN_TTL", "86400"))
STATE_DIR = Path(os.environ.get("STATE_DIR", "/data"))
CLIENTS_FILE = STATE_DIR / "oauth-clients.json"
TOKEN_STORE_FILE = Path(
    os.environ.get("OAUTH_TOKEN_STORE_FILE", str(STATE_DIR / "oauth-tokens.json"))
)
ASSETS_DIR = Path(os.environ.get("ASSETS_DIR", "/app/assets"))
TEST_FRAME_PATH = ASSETS_DIR / "test-frame.png"
MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "calen-video-reader"
SERVER_VERSION = "1.0.0-rc1"
JOBS_DIR = STATE_DIR / "jobs"

if not GATEWAY_PIN:
    raise SystemExit("GATEWAY_PIN is required")

_test_frame_b64: str = ""

_lock = threading.Lock()
_clients: dict[str, dict[str, Any]] = {}
_auth_codes: dict[str, dict[str, Any]] = {}
_access_tokens: dict[str, dict[str, Any]] = {}
_refresh_tokens: dict[str, dict[str, Any]] = {}
_token_store_healthy = True
_cimd_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_public_base_url = PUBLIC_BASE_URL_ENV

CHATGPT_REDIRECTS = {
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chat.openai.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/oauth/callback",
    "https://chat.openai.com/oauth/callback",
    "https://platform.openai.com/apps-manage/oauth",
}

CORS_ORIGINS = {
    "https://chatgpt.com",
    "https://chat.openai.com",
    "https://www.chatgpt.com",
    "https://platform.openai.com",
    "https://claude.ai",
}


def _load_clients() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not CLIENTS_FILE.exists():
        return
    try:
        data = json.loads(CLIENTS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _clients.update({str(k): v for k, v in data.items() if isinstance(v, dict)})
    except Exception as exc:
        print(f"[video-reader] failed to load clients: {exc}", flush=True)


def _save_clients() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CLIENTS_FILE.with_suffix(".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(_clients, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, CLIENTS_FILE)
        os.chmod(CLIENTS_FILE, 0o600)
        _fsync_directory(CLIENTS_FILE.parent)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _fsync_directory(path: Path) -> None:
    """Best-effort directory fsync after an atomic state-file replacement."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _normalize_scope(scope: str) -> str:
    return " ".join(dict.fromkeys(str(scope or "mcp").split())) or "mcp"


def _valid_token_record(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    required = {"client_id", "scope", "resource", "issued_at", "expires_at", "revoked"}
    if not required <= set(record):
        return False
    try:
        return (
            bool(str(record["client_id"]))
            and isinstance(record["scope"], str)
            and isinstance(record["resource"], str)
            and float(record["issued_at"]) >= 0
            and float(record["expires_at"]) > 0
            and isinstance(record["revoked"], bool)
        )
    except (TypeError, ValueError):
        return False


def _valid_token_hash(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _load_tokens() -> bool:
    """Load hashed persistent tokens. Malformed storage fails closed without overwrite."""
    global _token_store_healthy
    with _lock:
        _access_tokens.clear()
        _refresh_tokens.clear()
        if not TOKEN_STORE_FILE.exists():
            _token_store_healthy = True
            return True
        try:
            data = json.loads(TOKEN_STORE_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError("invalid token store")
            access = data.get("access_tokens")
            refresh = data.get("refresh_tokens")
            if not isinstance(access, dict) or not isinstance(refresh, dict):
                raise ValueError("invalid token collections")
            if any(
                not _valid_token_hash(key)
                or not _valid_token_record(record)
                for collection in (access, refresh)
                for key, record in collection.items()
            ):
                raise ValueError("invalid token record")
            _access_tokens.update(access)
            _refresh_tokens.update(refresh)
            _token_store_healthy = True
            return True
        except Exception:
            _access_tokens.clear()
            _refresh_tokens.clear()
            _token_store_healthy = False
            print("[video-reader] persistent OAuth token store is invalid; tokens disabled", flush=True)
            return False


def _save_tokens_locked() -> None:
    """Persist hashed token records. Caller must hold _lock."""
    if not _token_store_healthy:
        raise RuntimeError("persistent token store unavailable")
    TOKEN_STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_STORE_FILE.with_suffix(TOKEN_STORE_FILE.suffix + ".tmp")
    payload = {
        "version": 1,
        "access_tokens": _access_tokens,
        "refresh_tokens": _refresh_tokens,
    }
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, TOKEN_STORE_FILE)
        os.chmod(TOKEN_STORE_FILE, 0o600)
        _fsync_directory(TOKEN_STORE_FILE.parent)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _public_base(handler: "Handler | None" = None) -> str:
    """Prefer live Host / X-Forwarded-* over a possibly stale PUBLIC_BASE_URL."""
    global _public_base_url
    if handler is not None:
        xf_host = (handler.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        host = xf_host or (handler.headers.get("Host") or "").strip()
        xf_proto = (handler.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
        if host and "127.0.0.1" not in host and not host.startswith("localhost"):
            proto = xf_proto or ("https" if "trycloudflare.com" in host or "." in host else "http")
            _public_base_url = f"{proto}://{host}".rstrip("/")
            return _public_base_url
    if PUBLIC_BASE_URL_ENV:
        _public_base_url = PUBLIC_BASE_URL_ENV
    return _public_base_url


def _now() -> float:
    return time.time()


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _b64url(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _pkce_challenge(verifier: str, method: str) -> str:
    method = (method or "S256").upper()
    if method == "PLAIN":
        return verifier
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return _b64url(digest)


def _cleanup_expired() -> None:
    now = _now()
    with _lock:
        dead_codes = [k for k, v in _auth_codes.items() if v.get("exp", 0) <= now]
        for key in dead_codes:
            _auth_codes.pop(key, None)
        changed = False
        for store in (_access_tokens, _refresh_tokens):
            dead = [k for k, v in store.items() if float(v.get("expires_at", 0)) <= now]
            for key in dead:
                store.pop(key, None)
                changed = True
        if changed and _token_store_healthy:
            try:
                _save_tokens_locked()
            except Exception:
                print("[video-reader] persistent OAuth token cleanup could not be saved", flush=True)


def _oauth_metadata(base: str) -> dict[str, Any]:
    # ChatGPT looks up path-aware AS metadata for resource …/mcp.
    # Advertise both DCR and CIMD so either Advanced OAuth mode works.
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/authorize",
        "token_endpoint": f"{base}/token",
        "registration_endpoint": f"{base}/register",
        "revocation_endpoint": f"{base}/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": ["mcp", "openid", "offline_access"],
        "authorization_response_iss_parameter_supported": False,
        "client_id_metadata_document_supported": True,
        "service_documentation": f"{base}/",
        "mcp": {
            "resource": f"{base}/mcp",
            "transport": "streamable-http",
        },
    }


def _resource_metadata(base: str) -> dict[str, Any]:
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "scopes_supported": ["mcp", "openid", "offline_access"],
        "bearer_methods_supported": ["header"],
        "resource_documentation": f"{base}/",
    }


def _authorize_page(query: dict[str, str], error: str = "") -> bytes:
    qs = urllib.parse.urlencode({k: v for k, v in query.items() if k != "pin"})
    err_html = f'<p style="color:#b00020">{error}</p>' if error else ""
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="same-origin">
<title>Calen Video Reader — Authorize ChatGPT</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:28rem;margin:3rem auto;padding:0 1rem;background:#0f1419;color:#e7ecf3}}
card{{display:block;background:#1a222c;border-radius:12px;padding:1.5rem;border:1px solid #2b3645}}
h1{{font-size:1.25rem;margin:0 0 .5rem}}
p{{line-height:1.45;color:#b7c2d0}}
input,button{{font:inherit;width:100%;box-sizing:border-box;margin:.4rem 0;padding:.7rem .8rem;border-radius:8px;border:1px solid #3a4658;background:#0f1419;color:#e7ecf3}}
button{{background:#3d8bfd;border:none;font-weight:600;cursor:pointer}}
</style></head><body><card>
<h1>Authorize ChatGPT → Calen Video Reader</h1>
<p>Enter the gateway PIN to allow ChatGPT to use this video reader MCP server.</p>
{err_html}
<form method="post" action="/authorize?{qs}">
<input type="password" name="pin" placeholder="Gateway PIN" autofocus required>
<button type="submit">Allow ChatGPT</button>
</form>
</card></body></html>"""
    return html.encode("utf-8")


def _load_test_frame_b64() -> str:
    global _test_frame_b64
    if _test_frame_b64:
        return _test_frame_b64
    data = TEST_FRAME_PATH.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise SystemExit(f"invalid PNG at {TEST_FRAME_PATH}")
    _test_frame_b64 = base64.b64encode(data).decode("ascii")
    return _test_frame_b64


def _mcp_tools_list() -> list[dict[str, Any]]:
    return [
        {
            "name": "video_reader_test_image",
            "description": "Return a bundled test PNG frame with timestamp (smoke test for MCP ImageContent).",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "video_reader_probe_url",
            "description": (
                "Probe a public YouTube video URL (metadata + thumbnail only). "
                "Does not download the video, extract frames, or transcribe. "
                "Rejects playlists, livestreams, private/age-restricted videos, "
                "non-YouTube sites, and videos longer than 20 minutes."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Public YouTube watch URL (youtube.com or youtu.be).",
                    }
                },
                "required": ["url"],
            },
        },
        {
            "name": "video_reader_prepare_transcript",
            "description": (
                "Download and normalize YouTube captions into timestamped segments "
                "(manual captions preferred, automatic captions as fallback). "
                "Does not use Whisper, download video, or call OpenAI. "
                "Stores a temporary job and returns chunk ranges for video_reader_get_transcript_chunk."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Public YouTube watch URL (youtube.com or youtu.be).",
                    },
                    "language": {
                        "type": "string",
                        "description": "Preferred caption language code (default: en).",
                        "default": "en",
                    },
                },
                "required": ["url"],
            },
        },
        {
            "name": "video_reader_get_transcript_chunk",
            "description": (
                "Fetch one timestamped transcript chunk from a job created by "
                "video_reader_prepare_transcript."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "Job ID returned by video_reader_prepare_transcript.",
                    },
                    "chunk_number": {
                        "type": "integer",
                        "description": "1-based chunk number.",
                        "minimum": 1,
                    },
                },
                "required": ["job_id", "chunk_number"],
            },
        },
        {
            "name": "video_reader_prepare_frames",
            "description": (
                "Download a temporary ≤720p YouTube stream and extract scene/interval/"
                "transcript-phrase frames. Returns a summary + batch plan (not all images). "
                "May return state=processing for longer videos; poll video_reader_get_job_status."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Public YouTube watch URL."},
                    "job_id": {
                        "type": "string",
                        "description": "Optional existing transcript job ID to attach frames to.",
                    },
                    "frame_mode": {
                        "type": "string",
                        "enum": ["smart", "interval", "combined"],
                        "default": "combined",
                        "description": "Frame-selection strategy.",
                    },
                },
                "required": ["url"],
            },
        },
        {
            "name": "video_reader_get_frame_batch",
            "description": "Return one batch of extracted frames as MCP ImageContent with timestamps/reasons.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "batch_number": {"type": "integer", "minimum": 1},
                },
                "required": ["job_id", "batch_number"],
            },
        },
        {
            "name": "video_reader_get_frames_near_timestamp",
            "description": (
                "Extract additional on-demand frames around a timestamp (requires temporary source video)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "timestamp_seconds": {"type": "number", "minimum": 0},
                    "window_seconds": {
                        "type": "number",
                        "minimum": 1,
                        "maximum": 30,
                        "default": 5,
                    },
                    "frame_count": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "default": 5,
                    },
                },
                "required": ["job_id", "timestamp_seconds"],
            },
        },
        {
            "name": "video_reader_get_job_status",
            "description": "Return job state, progress, transcript/frame availability, storage, and errors.",
            "inputSchema": {
                "type": "object",
                "properties": {"job_id": {"type": "string"}},
                "required": ["job_id"],
            },
        },
        {
            "name": "video_reader_cleanup_job",
            "description": "Delete all temporary files for a job (idempotent).",
            "inputSchema": {
                "type": "object",
                "properties": {"job_id": {"type": "string"}},
                "required": ["job_id"],
            },
        },
        {
            "name": "video_reader_get_evidence_manifest",
            "description": (
                "Return a compact or full evidence index for a job (titles, caption info, "
                "transcript chunk time ranges, selected frame timestamps/reasons/batches, "
                "key moments, recommended retrieval order). Reads local job metadata only — "
                "no download, ffmpeg, or yt-dlp. Does not return images or full transcript text."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "detail_level": {
                        "type": "string",
                        "enum": ["compact", "full"],
                        "default": "compact",
                    },
                },
                "required": ["job_id"],
            },
        },
        {
            "name": "video_reader_get_evidence_timeline",
            "description": (
                "Build a compact evidence-linked timeline from an existing job. Joins concise "
                "caption excerpts with representative frame timestamps, selection reasons, stable "
                "evidence IDs, and detected visual-evidence gaps. Reads local job artifacts only; "
                "returns no images and performs no media extraction."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "Existing transcript, frame, or combined job ID.",
                    },
                    "max_entries": {
                        "type": "integer",
                        "minimum": 4,
                        "maximum": 24,
                        "default": 12,
                        "description": "Maximum number of chronological timeline entries.",
                    },
                    "caption_chars_per_entry": {
                        "type": "integer",
                        "minimum": 80,
                        "maximum": 320,
                        "default": 180,
                        "description": "Maximum caption excerpt length per timeline entry.",
                    },
                    "gap_threshold_seconds": {
                        "type": "number",
                        "minimum": 3,
                        "maximum": 60,
                        "default": 15,
                        "description": (
                            "Maximum distance between a caption moment and supporting frame before "
                            "reporting a visual-evidence gap."
                        ),
                    },
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
        },
    ]


def _tool_error(tool: str, exc: Exception) -> dict[str, Any]:
    from probe import ProbeError

    if isinstance(exc, ProbeError):
        payload = {"ok": False, "error_code": exc.code, "error": exc.message, "tool": tool}
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"{tool} failed [{exc.code}]: {exc.message}\n\n"
                    + json.dumps(payload, ensure_ascii=False, indent=2),
                }
            ],
            "isError": True,
        }
    return {
        "content": [{"type": "text", "text": f"{tool} unexpected error: {exc}"}],
        "isError": True,
    }


def _mcp_tools_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "video_reader_test_image":
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        b64 = _load_test_frame_b64()
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Calen Video Reader test frame captured at {ts} (320x180 PNG).",
                },
                {"type": "image", "mimeType": "image/png", "data": b64},
            ],
            "isError": False,
        }

    if name == "video_reader_probe_url":
        from probe import probe_error_to_mcp_content, probe_result_to_mcp_content, probe_youtube_url

        try:
            result = probe_youtube_url(str(arguments.get("url") or "").strip(), JOBS_DIR)
            return {"content": probe_result_to_mcp_content(result), "isError": False}
        except Exception as exc:  # noqa: BLE001
            from probe import ProbeError

            if isinstance(exc, ProbeError):
                return {"content": probe_error_to_mcp_content(exc), "isError": True}
            return _tool_error(name, exc)

    if name == "video_reader_prepare_transcript":
        from transcript import prepare_result_to_mcp_content, prepare_transcript

        try:
            result = prepare_transcript(
                str(arguments.get("url") or "").strip(),
                str(arguments.get("language") or "en").strip() or "en",
                JOBS_DIR,
            )
            return {"content": prepare_result_to_mcp_content(result), "isError": False}
        except Exception as exc:  # noqa: BLE001
            from probe import ProbeError

            if isinstance(exc, ProbeError) and exc.code == "captions_unavailable":
                url = str(arguments.get("url") or "").strip()
                warning = (
                    "No transcript captions are available. Visual evidence can be analyzed, but "
                    "spoken dialogue and other audio content are not analyzed."
                )
                payload = {
                    "ok": False,
                    "error_code": exc.code,
                    "error": exc.message,
                    "tool": name,
                    "recoverable": True,
                    "visual_only_available": True,
                    "spoken_dialogue_analyzed": False,
                    "recommended_next_step": {
                        "tool": "video_reader_prepare_frames",
                        "arguments": {"url": url, "frame_mode": "combined"},
                    },
                    "warning": warning,
                }
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"{name} failed [{exc.code}]: {exc.message}\n\n"
                                f"{warning}\n\n"
                                + json.dumps(payload, ensure_ascii=False, indent=2)
                            ),
                        }
                    ],
                    "isError": True,
                }
            return _tool_error(name, exc)

    if name == "video_reader_get_transcript_chunk":
        from transcript import chunk_result_to_mcp_content, get_transcript_chunk

        try:
            data = get_transcript_chunk(
                str(arguments.get("job_id") or "").strip(),
                arguments.get("chunk_number"),
                JOBS_DIR,
            )
            return {"content": chunk_result_to_mcp_content(data), "isError": False}
        except Exception as exc:  # noqa: BLE001
            return _tool_error(name, exc)

    if name == "video_reader_prepare_frames":
        return _prepare_frames_tool(arguments)

    if name == "video_reader_get_frame_batch":
        from frames import get_frame_batch_content

        try:
            content = get_frame_batch_content(
                JOBS_DIR,
                str(arguments.get("job_id") or "").strip(),
                arguments.get("batch_number"),
            )
            return {"content": content, "isError": False}
        except Exception as exc:  # noqa: BLE001
            return _tool_error(name, exc)

    if name == "video_reader_get_frames_near_timestamp":
        from frames import get_frames_near_timestamp

        try:
            content = get_frames_near_timestamp(
                JOBS_DIR,
                str(arguments.get("job_id") or "").strip(),
                float(arguments.get("timestamp_seconds") or 0),
                float(arguments.get("window_seconds") or 5),
                int(arguments.get("frame_count") or 5),
            )
            return {"content": content, "isError": False}
        except Exception as exc:  # noqa: BLE001
            return _tool_error(name, exc)

    if name == "video_reader_get_job_status":
        return _job_status_tool(arguments)

    if name == "video_reader_cleanup_job":
        from jobs import cleanup_job

        try:
            result = cleanup_job(JOBS_DIR, str(arguments.get("job_id") or "").strip())
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"ok": True, **result}, indent=2),
                    }
                ],
                "isError": False,
            }
        except Exception as exc:  # noqa: BLE001
            return _tool_error(name, exc)

    if name == "video_reader_get_evidence_manifest":
        from manifest import get_evidence_manifest

        try:
            detail = str(arguments.get("detail_level") or "compact").strip() or "compact"
            content = get_evidence_manifest(
                JOBS_DIR,
                str(arguments.get("job_id") or "").strip(),
                detail,
            )
            return {"content": content, "isError": False}
        except Exception as exc:  # noqa: BLE001
            return _tool_error("video_reader_get_evidence_manifest", exc)

    if name == "video_reader_get_evidence_timeline":
        from timeline import get_evidence_timeline

        try:
            content = get_evidence_timeline(
                JOBS_DIR,
                str(arguments.get("job_id") or "").strip(),
                arguments.get("max_entries", 12),
                arguments.get("caption_chars_per_entry", 180),
                arguments.get("gap_threshold_seconds", 15),
            )
            return {"content": content, "isError": False}
        except Exception as exc:  # noqa: BLE001
            return _tool_error("video_reader_get_evidence_timeline", exc)

    raise ValueError(f"unknown tool: {name}")


def _prepare_frames_tool(arguments: dict[str, Any]) -> dict[str, Any]:
    import secrets

    from frames import prepare_frames_summary, run_frame_extraction
    from jobs import (
        assert_storage_available,
        cleanup_expired_jobs,
        release_heavy,
        require_job,
        save_meta,
        touch_new_job,
        try_acquire_heavy,
    )
    from transcript import _fetch_validated_info
    from worker import enqueue_heavy

    url = str(arguments.get("url") or "").strip()
    job_id = str(arguments.get("job_id") or "").strip()
    frame_mode = str(arguments.get("frame_mode") or "combined").strip() or "combined"
    if frame_mode not in {"smart", "interval", "combined"}:
        frame_mode = "combined"

    try:
        cleanup_expired_jobs(JOBS_DIR)
        assert_storage_available(JOBS_DIR, estimated_add=150 * 1024 * 1024)
        video_id, normalized, info = _fetch_validated_info(url)
        title = str(info.get("title") or "").strip() or "(untitled)"
        duration_seconds = int(info.get("duration") or 0)

        if job_id:
            job_dir, meta = require_job(JOBS_DIR, job_id)
            meta.title = meta.title or title
            meta.video_id = meta.video_id or video_id
            meta.video_url = normalized
            meta.duration_seconds = meta.duration_seconds or duration_seconds
        else:
            job_id = secrets.token_urlsafe(12)
            job_dir, meta = touch_new_job(
                JOBS_DIR,
                job_id,
                title=title,
                video_id=video_id,
                video_url=normalized,
                duration_seconds=duration_seconds,
                state="queued",
            )

        meta.frame_mode = frame_mode
        meta.current_stage = "queued"
        save_meta(job_dir, meta)

        if not try_acquire_heavy(job_id):
            from probe import ProbeError

            raise ProbeError(
                "heavy_job_busy",
                "Another heavy download/frame job is running. Retry shortly or poll status.",
            )

        # Short videos: run synchronously for simpler ChatGPT orchestration / E2E.
        if duration_seconds <= 120:
            try:
                meta = run_frame_extraction(JOBS_DIR, job_id)
                if meta.transcript_available or (job_dir / "segments.json").exists():
                    meta.state = "completed"
                    meta.completed_stages = list(dict.fromkeys(meta.completed_stages + ["completed"]))
                    save_meta(job_dir, meta)
            finally:
                release_heavy(job_id)
            return {"content": prepare_frames_summary(meta), "isError": False}

        meta.state = "processing"
        meta.current_stage = "processing"
        save_meta(job_dir, meta)

        def work() -> None:
            m = run_frame_extraction(JOBS_DIR, job_id)
            if m.transcript_available or (job_dir / "segments.json").exists():
                m.state = "completed"
                m.completed_stages = list(dict.fromkeys(m.completed_stages + ["completed"]))
                save_meta(job_dir, m)

        enqueue_heavy(job_id, work)
        # reload
        from jobs import load_meta

        meta = load_meta(job_dir)
        return {"content": prepare_frames_summary(meta), "isError": False}
    except Exception as exc:  # noqa: BLE001
        release_heavy(job_id or None)
        return _tool_error("video_reader_prepare_frames", exc)


def _job_status_tool(arguments: dict[str, Any]) -> dict[str, Any]:
    from jobs import jobs_root_byte_size, load_meta, require_job

    try:
        job_dir, meta = require_job(JOBS_DIR, str(arguments.get("job_id") or "").strip())
        # Refresh transcript flags from files
        if (job_dir / "segments.json").exists():
            meta.transcript_available = True
        if (job_dir / "frames.json").exists():
            meta.frames_available = True
        payload = meta.to_dict()
        payload["storage_job_bytes"] = meta.bytes_used or __import__("jobs").dir_byte_size(job_dir)
        payload["storage_root_bytes"] = jobs_root_byte_size(JOBS_DIR)
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "isError": False,
        }
    except Exception as exc:  # noqa: BLE001
        return _tool_error("video_reader_get_job_status", exc)


def _mcp_dispatch(raw: bytes) -> tuple[int, bytes]:
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        return 400, _json_bytes(err)

    if not isinstance(payload, dict):
        err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        return 400, _json_bytes(err)

    req_id = payload.get("id")
    method = str(payload.get("method") or "")
    params = payload.get("params") or {}

    if method == "notifications/initialized":
        return 202, b""

    if method == "initialize":
        result = {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }
        return 200, _json_bytes({"jsonrpc": "2.0", "id": req_id, "result": result})

    if method == "ping":
        return 200, _json_bytes({"jsonrpc": "2.0", "id": req_id, "result": {}})

    if method == "tools/list":
        result = {"tools": _mcp_tools_list()}
        return 200, _json_bytes({"jsonrpc": "2.0", "id": req_id, "result": result})

    if method == "tools/call":
        try:
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                arguments = {}
            result = _mcp_tools_call(name, arguments)
        except ValueError as exc:
            return 200, _json_bytes(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(exc)},
                }
            )
        return 200, _json_bytes({"jsonrpc": "2.0", "id": req_id, "result": result})

    return 200, _json_bytes(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )


def _mcp_method_name(raw: bytes) -> str:
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        return ""
    if isinstance(payload, dict):
        return str(payload.get("method") or "")
    return ""


def _fetch_cimd(client_id_url: str) -> dict[str, Any] | None:
    """Resolve a CIMD client_id (HTTPS URL) to client metadata."""
    now = _now()
    cached = _cimd_cache.get(client_id_url)
    if cached and cached[0] > now:
        return cached[1]
    try:
        req = urllib.request.Request(
            client_id_url,
            headers={"Accept": "application/json", "User-Agent": "calen-mempalace-gateway/1.0"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            return None
        # CIMD docs use the document URL as client_id.
        data.setdefault("client_id", client_id_url)
        _cimd_cache[client_id_url] = (now + 300, data)
        return data
    except Exception as exc:
        print(f"[video-reader] CIMD fetch failed for {client_id_url}: {exc}", flush=True)
        return None


def _resolve_client(client_id: str) -> dict[str, Any] | None:
    if not client_id:
        return None
    with _lock:
        local = _clients.get(client_id)
    if local:
        return local
    if client_id.startswith("https://"):
        meta = _fetch_cimd(client_id)
        if not meta:
            return None
        redirect_uris = meta.get("redirect_uris") or list(CHATGPT_REDIRECTS)
        if isinstance(redirect_uris, str):
            redirect_uris = [redirect_uris]
        client = {
            "client_id": client_id,
            "client_secret": None,
            "redirect_uris": list(redirect_uris),
            "grant_types": meta.get("grant_types") or ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": (meta.get("token_endpoint_auth_method") or "none"),
            "client_name": meta.get("client_name") or "ChatGPT (CIMD)",
            "created_at": _now(),
            "cimd": True,
        }
        with _lock:
            _clients[client_id] = client
            _save_clients()
        return client
    return None


def _create_token_pair_locked(
    client_id: str,
    scope: str,
    resource: str,
    *,
    issue_refresh: bool,
) -> dict[str, Any]:
    """Create raw response tokens while retaining only their hashes. Caller holds _lock."""
    now = _now()
    normalized_scope = _normalize_scope(scope)
    access = secrets.token_urlsafe(32)
    _access_tokens[_token_hash(access)] = {
        "client_id": client_id,
        "scope": normalized_scope,
        "resource": resource,
        "issued_at": now,
        "expires_at": now + TOKEN_TTL_SECONDS,
        "revoked": False,
    }
    body: dict[str, Any] = {
        "access_token": access,
        "token_type": "bearer",
        "expires_in": TOKEN_TTL_SECONDS,
        "scope": normalized_scope,
    }
    if issue_refresh:
        refresh = secrets.token_urlsafe(32)
        _refresh_tokens[_token_hash(refresh)] = {
            "client_id": client_id,
            "scope": normalized_scope,
            "resource": resource,
            "issued_at": now,
            "expires_at": now + TOKEN_TTL_SECONDS * 30,
            "revoked": False,
        }
        body["refresh_token"] = refresh
    return body


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[video-reader] {self.address_string()} - {fmt % args}", flush=True)

    def _cors_headers(self) -> dict[str, str]:
        origin = (self.headers.get("Origin") or "").strip()
        allow = origin if origin in CORS_ORIGINS else "*"
        return {
            "Access-Control-Allow-Origin": allow,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS, HEAD",
            "Access-Control-Allow-Headers": (
                "Authorization, Content-Type, Accept, Mcp-Session-Id, "
                "MCP-Protocol-Version, Last-Event-ID"
            ),
            "Access-Control-Max-Age": "86400",
            "Vary": "Origin",
        }

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        for k, v in self._cors_headers().items():
            self.send_header(k, v)
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _read_body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            n = 0
        if n <= 0:
            return b""
        return self.rfile.read(n)

    def _parse_form(self, raw: bytes) -> dict[str, str]:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype == "application/json":
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
                return {str(k): "" if v is None else str(v) for k, v in data.items()}
            except Exception:
                return {}
        return {
            k: v[0]
            for k, v in urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True).items()
        }

    def _query(self) -> dict[str, str]:
        parsed = urllib.parse.urlparse(self.path)
        return {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}

    def _path(self) -> str:
        return urllib.parse.urlparse(self.path).path.rstrip("/") or "/"

    def do_OPTIONS(self) -> None:
        self._send(204, b"", "text/plain")

    def do_HEAD(self) -> None:
        # ChatGPT sometimes probes discovery with HEAD before GET.
        self.do_GET()

    def do_GET(self) -> None:
        _cleanup_expired()
        path = self._path()
        base = _public_base(self)

        if path in ("/healthz", "/health"):
            from frames import ffmpeg_available
            from jobs import heavy_status, jobs_root_byte_size, STORAGE_LIMIT_BYTES
            from worker import get_worker_stats

            yt = False
            try:
                import yt_dlp  # noqa: F401

                yt = True
            except Exception:
                yt = False
            payload = {
                "status": "ok",
                "version": SERVER_VERSION,
                "ffmpeg": ffmpeg_available(),
                "yt_dlp": yt,
                "jobs_root_bytes": jobs_root_byte_size(JOBS_DIR),
                "storage_limit_bytes": STORAGE_LIMIT_BYTES,
                "heavy_job": heavy_status(),
                "worker": get_worker_stats(),
            }
            body = (json.dumps(payload) + "\n").encode()
            # Keep plaintext "ok" compatibility via query? Prefer JSON but also accept simple ok for docker health.
            # Docker healthcheck uses urllib read — JSON still truthy. Update healthcheck to look for status.
            self._send(200, body, "application/json; charset=utf-8")
            return

        # Path-aware + root OAuth Authorization Server metadata (RFC 8414).
        if path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
            "/mcp/.well-known/oauth-authorization-server",
            "/mcp/.well-known/openid-configuration",
        ):
            self._send(200, _json_bytes(_oauth_metadata(base)), "application/json")
            return

        # Protected Resource Metadata (RFC 9728) — root, /mcp suffix, and under /mcp.
        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/mcp/.well-known/oauth-protected-resource",
        ):
            self._send(200, _json_bytes(_resource_metadata(base)), "application/json")
            return

        if path == "/authorize":
            self._send(200, _authorize_page(self._query()), "text/html; charset=utf-8")
            return

        if path == "/mcp":
            self._handle_mcp("GET")
            return

        if path in ("/", "/index.html"):
            body = (
                f"Calen Video Reader MCP\n"
                f"MCP: {base}/mcp\n"
                f"OAuth AS: {base}/.well-known/oauth-authorization-server/mcp\n"
            ).encode()
            self._send(200, body, "text/plain; charset=utf-8")
            return

        self._send(404, b"not found\n", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        _cleanup_expired()
        path = self._path()
        raw = self._read_body()
        _public_base(self)

        if path == "/register":
            self._handle_register(raw)
            return
        if path == "/authorize":
            self._handle_authorize_post(raw)
            return
        if path == "/token":
            self._handle_token(raw)
            return
        if path == "/revoke":
            self._handle_revoke(raw)
            return
        if path == "/mcp":
            self._handle_mcp("POST", raw)
            return
        self._send(404, b"not found\n", "text/plain; charset=utf-8")

    def _handle_register(self, raw: bytes) -> None:
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            self._send(400, _json_bytes({"error": "invalid_client_metadata"}), "application/json")
            return

        client_id = "chatgpt-" + secrets.token_urlsafe(16)
        redirect_uris = data.get("redirect_uris") or list(CHATGPT_REDIRECTS)
        if isinstance(redirect_uris, str):
            redirect_uris = [redirect_uris]
        # Always allow ChatGPT production redirects even if the client omits them.
        merged_redirects = list(dict.fromkeys(list(redirect_uris) + list(CHATGPT_REDIRECTS)))
        grant_types = data.get("grant_types") or ["authorization_code", "refresh_token"]
        if "refresh_token" not in grant_types:
            grant_types = list(grant_types) + ["refresh_token"]
        if "authorization_code" not in grant_types:
            grant_types = ["authorization_code"] + list(grant_types)

        client = {
            "client_id": client_id,
            "client_secret": None,
            "redirect_uris": merged_redirects,
            "grant_types": grant_types,
            "token_endpoint_auth_method": data.get("token_endpoint_auth_method") or "none",
            "client_name": data.get("client_name") or "ChatGPT",
            "created_at": _now(),
        }
        with _lock:
            _clients[client_id] = client
            _save_clients()

        resp = {
            "client_id": client_id,
            "client_id_issued_at": int(client["created_at"]),
            "client_secret_expires_at": 0,
            "redirect_uris": client["redirect_uris"],
            "grant_types": client["grant_types"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "client_name": client["client_name"],
        }
        self._send(201, _json_bytes(resp), "application/json")

    def _handle_authorize_post(self, raw: bytes) -> None:
        q = self._query()
        form = self._parse_form(raw)
        pin = form.get("pin", "")
        if len(pin) != len(GATEWAY_PIN) or not hmac.compare_digest(pin, GATEWAY_PIN):
            self._send(401, _authorize_page(q, "Incorrect PIN"), "text/html; charset=utf-8")
            return

        client_id = q.get("client_id", "")
        redirect_uri = q.get("redirect_uri", "")
        state = q.get("state", "")
        code_challenge = q.get("code_challenge", "")
        code_challenge_method = q.get("code_challenge_method", "S256")
        scope = q.get("scope", "mcp")
        resource = q.get("resource", "")

        client = _resolve_client(client_id)
        if client is None and client_id:
            # Last-resort auto-register public ChatGPT clients (DCR race / restart).
            client = {
                "client_id": client_id,
                "client_secret": None,
                "redirect_uris": list(CHATGPT_REDIRECTS),
                "grant_types": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_method": "none",
                "client_name": "ChatGPT",
                "created_at": _now(),
            }
            with _lock:
                _clients[client_id] = client
                _save_clients()

        if not client:
            self._send(400, b"invalid_client", "text/plain; charset=utf-8")
            return

        allowed = set(client.get("redirect_uris") or []) | CHATGPT_REDIRECTS
        if redirect_uri not in allowed:
            # Accept any chatgpt.com / openai.com https redirect for connector variants.
            host = (urllib.parse.urlparse(redirect_uri).hostname or "").lower()
            if host.endswith("chatgpt.com") or host.endswith("openai.com"):
                allowed.add(redirect_uri)
                client["redirect_uris"] = list(allowed)
                with _lock:
                    _clients[client_id] = client
                    _save_clients()
            else:
                self._send(400, b"invalid_redirect_uri", "text/plain; charset=utf-8")
                return

        code = secrets.token_urlsafe(32)
        with _lock:
            _auth_codes[code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "scope": scope,
                "resource": resource,
                "exp": _now() + 600,
            }
        # Do not include `iss` — several MCP clients break when it is present.
        params: dict[str, str] = {"code": code}
        if state:
            params["state"] = state
        loc = redirect_uri + ("&" if "?" in redirect_uri else "?") + urllib.parse.urlencode(params)
        self.send_response(302)
        self.send_header("Location", loc)
        self.send_header("Content-Length", "0")
        self.send_header("Referrer-Policy", "same-origin")
        for k, v in self._cors_headers().items():
            self.send_header(k, v)
        self.end_headers()

    def _handle_token(self, raw: bytes) -> None:
        form = self._parse_form(raw)
        grant = form.get("grant_type", "")
        # resource may arrive as resource=… (RFC 8707); accept and ignore mismatch loosely.
        _resource = form.get("resource", "")

        if grant == "authorization_code":
            code = form.get("code", "")
            redirect_uri = form.get("redirect_uri", "")
            client_id = form.get("client_id", "")
            verifier = form.get("code_verifier", "")
            with _lock:
                item = _auth_codes.pop(code, None)
            if not item or item["exp"] <= _now():
                self._send(400, _json_bytes({"error": "invalid_grant"}), "application/json")
                return
            if item["client_id"] != client_id or item["redirect_uri"] != redirect_uri:
                self._send(400, _json_bytes({"error": "invalid_grant"}), "application/json")
                return
            if item.get("code_challenge"):
                expected = _pkce_challenge(verifier, item.get("code_challenge_method", "S256"))
                if not hmac.compare_digest(expected, item["code_challenge"]):
                    self._send(400, _json_bytes({"error": "invalid_grant"}), "application/json")
                    return
            # Ensure client still resolvable (DCR or CIMD).
            if _resolve_client(client_id) is None:
                self._send(400, _json_bytes({"error": "invalid_client"}), "application/json")
                return
            self._issue_tokens(client_id, item.get("scope", "mcp"), item.get("resource") or _resource)
            return

        if grant == "refresh_token":
            refresh = form.get("refresh_token", "")
            client_id = form.get("client_id", "")
            refresh_hash = _token_hash(refresh)
            with _lock:
                item = _refresh_tokens.get(refresh_hash)
                if (
                    not _valid_token_record(item)
                    or item.get("revoked") is True
                    or float(item.get("expires_at", 0)) <= _now()
                ):
                    self._send(400, _json_bytes({"error": "invalid_grant"}), "application/json")
                    return
                if client_id and item["client_id"] != client_id:
                    self._send(400, _json_bytes({"error": "invalid_grant"}), "application/json")
                    return
                scope = _normalize_scope(item.get("scope", "mcp"))
                resolved_client = str(item["client_id"])
                resource = str(item.get("resource") or "")
            client = _resolve_client(resolved_client)
            if client is None or "refresh_token" not in (client.get("grant_types") or []):
                self._send(400, _json_bytes({"error": "invalid_client"}), "application/json")
                return
            try:
                with _lock:
                    current = _refresh_tokens.get(refresh_hash)
                    if current != item or current.get("revoked") is True:
                        raise ValueError("rotated refresh token")
                    access_before = copy.deepcopy(_access_tokens)
                    refresh_before = copy.deepcopy(_refresh_tokens)
                    current["revoked"] = True
                    body = _create_token_pair_locked(
                        resolved_client,
                        scope,
                        resource,
                        issue_refresh="offline_access" in scope.split(),
                    )
                    try:
                        _save_tokens_locked()
                    except Exception:
                        _access_tokens.clear()
                        _access_tokens.update(access_before)
                        _refresh_tokens.clear()
                        _refresh_tokens.update(refresh_before)
                        raise
            except ValueError:
                self._send(400, _json_bytes({"error": "invalid_grant"}), "application/json")
                return
            except Exception:
                self._send(503, _json_bytes({"error": "temporarily_unavailable"}), "application/json")
                return
            self._send(200, _json_bytes(body), "application/json")
            return

        self._send(400, _json_bytes({"error": "unsupported_grant_type"}), "application/json")

    def _handle_revoke(self, raw: bytes) -> None:
        form = self._parse_form(raw)
        token = form.get("token", "")
        token_hash = _token_hash(token)
        try:
            with _lock:
                access_before = copy.deepcopy(_access_tokens)
                refresh_before = copy.deepcopy(_refresh_tokens)
                changed = False
                for store in (_access_tokens, _refresh_tokens):
                    record = store.get(token_hash)
                    if record and record.get("revoked") is not True:
                        record["revoked"] = True
                        changed = True
                if changed:
                    try:
                        _save_tokens_locked()
                    except Exception:
                        _access_tokens.clear()
                        _access_tokens.update(access_before)
                        _refresh_tokens.clear()
                        _refresh_tokens.update(refresh_before)
                        raise
        except Exception:
            self._send(503, _json_bytes({"error": "temporarily_unavailable"}), "application/json")
            return
        self._send(200, b"{}", "application/json")

    def _issue_tokens(self, client_id: str, scope: str, resource: str = "") -> None:
        normalized_scope = _normalize_scope(scope)
        client = _resolve_client(client_id)
        issue_refresh = bool(
            client
            and "offline_access" in normalized_scope.split()
            and "refresh_token" in (client.get("grant_types") or [])
        )
        try:
            with _lock:
                access_before = copy.deepcopy(_access_tokens)
                refresh_before = copy.deepcopy(_refresh_tokens)
                body = _create_token_pair_locked(
                    client_id,
                    normalized_scope,
                    str(resource or ""),
                    issue_refresh=issue_refresh,
                )
                try:
                    _save_tokens_locked()
                except Exception:
                    _access_tokens.clear()
                    _access_tokens.update(access_before)
                    _refresh_tokens.clear()
                    _refresh_tokens.update(refresh_before)
                    raise
        except Exception:
            self._send(503, _json_bytes({"error": "temporarily_unavailable"}), "application/json")
            return
        self._send(200, _json_bytes(body), "application/json")

    def _require_bearer(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        token = auth[7:].strip()
        token_hash = _token_hash(token)
        with _lock:
            item = _access_tokens.get(token_hash)
            if (
                not _valid_token_record(item)
                or item.get("revoked") is True
                or float(item.get("expires_at", 0)) <= _now()
            ):
                return False
            resource = str(item.get("resource") or "")
        expected_resource = f"{_public_base(self)}/mcp"
        if resource and resource.rstrip("/") != expected_resource.rstrip("/"):
            return False
        return True

    def _handle_mcp(self, method: str, raw: bytes = b"") -> None:
        base = _public_base(self)
        mcp_method = _mcp_method_name(raw) if method == "POST" else ""
        public_methods = {
            "initialize",
            "notifications/initialized",
            "ping",
        }
        needs_auth = mcp_method not in public_methods
        if needs_auth and not self._require_bearer():
            # Point ChatGPT at path-aware PRM first.
            www = (
                f'Bearer FAKESECRET_g3h4i5j6k7l8m9n0o1p2="{base}/.well-known/oauth-protected-resource/mcp", '
                f'scope="mcp"'
            )
            self._send(
                401,
                _json_bytes({"error": "invalid_token", "error_description": "Authorization required"}),
                "application/json",
                {"WWW-Authenticate": www},
            )
            return
        if method == "GET":
            self._send(405, _json_bytes({"error": "use POST for JSON-RPC"}), "application/json")
            return
        status, body = _mcp_dispatch(raw)
        if status == 202:
            self._send(202, b"", "text/plain")
            return
        self._send(status, body, "application/json")


def main() -> None:
    from worker import start_background_services

    _load_clients()
    _load_tokens()
    _load_test_frame_b64()
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    start_background_services()
    print(
        f"[video-reader] listening on {LISTEN_HOST}:{LISTEN_PORT} "
        f"public={_public_base_url} clients={len(_clients)} version={SERVER_VERSION}",
        flush=True,
    )
    httpd = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
