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
ASSETS_DIR = Path(os.environ.get("ASSETS_DIR", "/app/assets"))
TEST_FRAME_PATH = ASSETS_DIR / "test-frame.png"
MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "calen-video-reader"
SERVER_VERSION = "0.3.0"
JOBS_DIR = STATE_DIR / "jobs"

if not GATEWAY_PIN:
    raise SystemExit("GATEWAY_PIN is required")

_test_frame_b64: str = ""

_lock = threading.Lock()
_clients: dict[str, dict[str, Any]] = {}
_auth_codes: dict[str, dict[str, Any]] = {}
_access_tokens: dict[str, dict[str, Any]] = {}
_refresh_tokens: dict[str, dict[str, Any]] = {}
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
    tmp.write_text(json.dumps(_clients, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(CLIENTS_FILE)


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
        for store in (_auth_codes, _access_tokens, _refresh_tokens):
            dead = [k for k, v in store.items() if v.get("exp", 0) <= now]
            for k in dead:
                store.pop(k, None)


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
    ]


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
                {
                    "type": "image",
                    "mimeType": "image/png",
                    "data": b64,
                },
            ],
            "isError": False,
        }

    if name == "video_reader_probe_url":
        from probe import (
            ProbeError,
            probe_error_to_mcp_content,
            probe_result_to_mcp_content,
            probe_youtube_url,
        )

        url = str(arguments.get("url") or "").strip()
        try:
            result = probe_youtube_url(url, JOBS_DIR)
            return {"content": probe_result_to_mcp_content(result), "isError": False}
        except ProbeError as exc:
            return {"content": probe_error_to_mcp_content(exc), "isError": True}
        except Exception as exc:  # noqa: BLE001
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"video_reader_probe_url unexpected error: {exc}",
                    }
                ],
                "isError": True,
            }

    if name == "video_reader_prepare_transcript":
        from probe import ProbeError
        from transcript import (
            prepare_result_to_mcp_content,
            prepare_transcript,
            transcript_error_to_mcp_content,
        )

        url = str(arguments.get("url") or "").strip()
        language = str(arguments.get("language") or "en").strip() or "en"
        try:
            result = prepare_transcript(url, language, JOBS_DIR)
            return {"content": prepare_result_to_mcp_content(result), "isError": False}
        except ProbeError as exc:
            return {
                "content": transcript_error_to_mcp_content("video_reader_prepare_transcript", exc),
                "isError": True,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"video_reader_prepare_transcript unexpected error: {exc}",
                    }
                ],
                "isError": True,
            }

    if name == "video_reader_get_transcript_chunk":
        from probe import ProbeError
        from transcript import (
            chunk_result_to_mcp_content,
            get_transcript_chunk,
            transcript_error_to_mcp_content,
        )

        job_id = str(arguments.get("job_id") or "").strip()
        chunk_number = arguments.get("chunk_number")
        try:
            data = get_transcript_chunk(job_id, chunk_number, JOBS_DIR)
            return {"content": chunk_result_to_mcp_content(data), "isError": False}
        except ProbeError as exc:
            return {
                "content": transcript_error_to_mcp_content("video_reader_get_transcript_chunk", exc),
                "isError": True,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"video_reader_get_transcript_chunk unexpected error: {exc}",
                    }
                ],
                "isError": True,
            }

    raise ValueError(f"unknown tool: {name}")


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
            self._send(200, b"ok\n", "text/plain; charset=utf-8")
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
            with _lock:
                item = _refresh_tokens.get(refresh)
                if not item or item["exp"] <= _now():
                    self._send(400, _json_bytes({"error": "invalid_grant"}), "application/json")
                    return
                if client_id and item["client_id"] != client_id:
                    self._send(400, _json_bytes({"error": "invalid_grant"}), "application/json")
                    return
                scope = item.get("scope", "mcp")
                resolved_client = item["client_id"]
                resource = item.get("resource", _resource)
            self._issue_tokens(resolved_client, scope, resource)
            return

        self._send(400, _json_bytes({"error": "unsupported_grant_type"}), "application/json")

    def _handle_revoke(self, raw: bytes) -> None:
        form = self._parse_form(raw)
        token = form.get("token", "")
        with _lock:
            _access_tokens.pop(token, None)
            _refresh_tokens.pop(token, None)
        self._send(200, b"{}", "application/json")

    def _issue_tokens(self, client_id: str, scope: str, resource: str = "") -> None:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        exp = _now() + TOKEN_TTL_SECONDS
        with _lock:
            _access_tokens[access] = {
                "client_id": client_id,
                "scope": scope,
                "resource": resource,
                "exp": exp,
            }
            _refresh_tokens[refresh] = {
                "client_id": client_id,
                "scope": scope,
                "resource": resource,
                "exp": _now() + TOKEN_TTL_SECONDS * 30,
            }
        body = {
            "access_token": access,
            "token_type": "bearer",
            "expires_in": TOKEN_TTL_SECONDS,
            "refresh_token": refresh,
            "scope": scope or "mcp",
        }
        self._send(200, _json_bytes(body), "application/json")

    def _require_bearer(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        token = auth[7:].strip()
        with _lock:
            item = _access_tokens.get(token)
            if not item or item["exp"] <= _now():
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
    _load_clients()
    _load_test_frame_b64()
    print(
        f"[video-reader] listening on {LISTEN_HOST}:{LISTEN_PORT} "
        f"public={_public_base_url} clients={len(_clients)}",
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
