#!/usr/bin/env python3
"""Public OAuth + MCP E2E probe for Calen Video Reader."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "deploy" / "probe-e2e-report.txt"
ENV_FILE = ROOT / "deploy" / ".env"
CONN_FILE = ROOT / "VIDEO_READER_CONNECTION.txt"

REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
CTX = ssl.create_default_context()

results: list[tuple[str, bool, str]] = []


def log(msg: str) -> None:
    lines.append(msg)


def record(step: str, ok: bool, detail: str = "") -> None:
    results.append((step, ok, detail))
    log(f"{'PASS' if ok else 'FAIL'} {step}" + (f" — {detail}" if detail else ""))


lines: list[str] = []


def load_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def discover_base() -> str:
    env = load_env()
    if env.get("PUBLIC_BASE_URL"):
        return env["PUBLIC_BASE_URL"].rstrip("/")
    if CONN_FILE.exists():
        for line in CONN_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("Remote MCP URL:"):
                return line.split(":", 1)[1].strip().removesuffix("/mcp")
    raise SystemExit("No PUBLIC_BASE_URL")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    headers = dict(headers or {})
    if data is not None and "Content-Type" not in headers:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    if not follow_redirects:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=CTX))
    else:
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=CTX))
    try:
        with opener.open(req, timeout=120) as resp:
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, body
    except urllib.error.HTTPError as e:
        body = e.read()
        hdrs = {k.lower(): v for k, v in e.headers.items()}
        return e.code, hdrs, body


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def image_magic_ok(raw: bytes) -> tuple[bool, str]:
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return True, "png"
    if raw[:3] == b"\xff\xd8\xff":
        return True, "jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return True, "gif"
    if raw[:4] == b"RIFF" and len(raw) > 12 and raw[8:12] == b"WEBP":
        return True, "webp"
    return False, "unknown"


def mcp_call(base: str, token: str, req_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    status, _, body = http_request(
        f"{base}/mcp",
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    if status != 200:
        raise RuntimeError(f"MCP {method} HTTP {status}: {body[:500]!r}")
    out = json.loads(body.decode("utf-8"))
    if "error" in out:
        raise RuntimeError(f"MCP {method} error: {out['error']}")
    return out


def tools_call(base: str, token: str, req_id: int, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return mcp_call(
        base,
        token,
        req_id,
        "tools/call",
        {"name": name, "arguments": arguments or {}},
    )


def main() -> int:
    ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    log(f"=== Video Reader probe E2E {ts} ===")
    env = load_env()
    pin = env.get("GATEWAY_PIN", "")
    if not pin:
        record("load_pin", False, "GATEWAY_PIN missing in deploy/.env")
        write_report()
        return 1

    try:
        base = discover_base()
    except SystemExit as exc:
        record("discover_base", False, str(exc))
        write_report()
        return 1
    log(f"BASE={base}")

    as_url = f"{base}/.well-known/oauth-authorization-server/mcp"
    try:
        status, _, body = http_request(as_url)
        meta = json.loads(body.decode("utf-8"))
        ok = status == 200 and meta.get("issuer") == base and "/mcp" in str(meta.get("mcp", {}))
        record("a_oauth_as_mcp", ok, f"status={status} issuer={meta.get('issuer')}")
        log(f"--- oauth-authorization-server/mcp ---\n{body.decode('utf-8')[:800]}")
    except Exception as exc:
        record("a_oauth_as_mcp", False, str(exc))

    verifier, challenge = pkce_pair()
    reg_body = json.dumps(
        {
            "client_name": "e2e-probe",
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "none",
        }
    ).encode("utf-8")
    try:
        status, _, body = http_request(
            f"{base}/register",
            method="POST",
            data=reg_body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        reg = json.loads(body.decode("utf-8"))
        client_id = reg.get("client_id", "")
        ok = status in (200, 201) and client_id.startswith("chatgpt-")
        record("b_dcr", ok, f"client_id={client_id}")
    except Exception as exc:
        record("b_dcr", False, str(exc))
        write_report()
        return 1

    state = secrets.token_urlsafe(16)
    auth_qs = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "scope": "mcp",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": f"{base}/mcp",
        }
    )
    try:
        status, hdrs, body = http_request(
            f"{base}/authorize?{auth_qs}",
            method="POST",
            data=urllib.parse.urlencode({"pin": pin}).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )
        loc = hdrs.get("location", "")
        if status not in (302, 303) or not loc:
            raise RuntimeError(f"authorize status={status} location={loc!r} body={body[:200]!r}")
        parsed = urllib.parse.urlparse(loc)
        qs = urllib.parse.parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0]
        ok = len(code) >= 20
        record("b_pin_authorize", ok, f"code_len={len(code)}")
    except Exception as exc:
        record("b_pin_authorize", False, str(exc))
        write_report()
        return 1

    token_form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": f"{base}/mcp",
        }
    ).encode("utf-8")
    try:
        status, _, body = http_request(
            f"{base}/token",
            method="POST",
            data=token_form,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        tok = json.loads(body.decode("utf-8"))
        access = tok.get("access_token", "")
        ok = status == 200 and len(access) >= 20
        record("b_token", ok, f"token_len={len(access)}")
    except Exception as exc:
        record("b_token", False, str(exc))
        write_report()
        return 1

    try:
        init = mcp_call(base, access, 1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}})
        record("b_mcp_initialize", "result" in init, str(init.get("result", {}).get("serverInfo")))
    except Exception as exc:
        record("b_mcp_initialize", False, str(exc))

    try:
        lst = mcp_call(base, access, 2, "tools/list")
        names = {t.get("name") for t in (lst.get("result") or {}).get("tools", [])}
        ok = "video_reader_test_image" in names and "video_reader_probe_url" in names
        record("c_tools_list", ok, f"tools={sorted(names)}")
    except Exception as exc:
        record("c_tools_list", False, str(exc))

    probe_thumb_info = ""
    try:
        call = tools_call(base, access, 3, "video_reader_test_image")
        res = call.get("result") or {}
        is_err = bool(res.get("isError"))
        content = res.get("content") or []
        img = next((c for c in content if c.get("type") == "image"), None)
        txt = next((c for c in content if c.get("type") == "text"), {})
        b64 = (img or {}).get("data", "")
        raw = base64.b64decode(b64) if b64 else b""
        magic, kind = image_magic_ok(raw)
        ok = (not is_err) and img and img.get("mimeType") == "image/png" and magic and kind == "png"
        record("d_test_image", ok, f"mime={img and img.get('mimeType')} magic={kind} b64_len={len(b64)}")
        log(f"test_image_text={txt.get('text','')[:120]}")
    except Exception as exc:
        record("d_test_image", False, str(exc))

    try:
        call = tools_call(
            base,
            access,
            4,
            "video_reader_probe_url",
            {"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw"},
        )
        res = call.get("result") or {}
        is_err = bool(res.get("isError"))
        content = res.get("content") or []
        text_blob = " ".join(c.get("text", "") for c in content if c.get("type") == "text")
        img = next((c for c in content if c.get("type") == "image"), None)
        b64 = (img or {}).get("data", "")
        raw = base64.b64decode(b64) if b64 else b""
        magic, kind = image_magic_ok(raw)
        mime = (img or {}).get("mimeType", "")
        has_fields = all(k in text_blob.lower() for k in ("job_id", "title", "channel", "duration"))
        mime_ok = mime in ("image/jpeg", "image/png")
        ok = (not is_err) and has_fields and img and mime_ok and magic
        probe_thumb_info = f"mime={mime} magic={kind} b64_len={len(b64)}"
        record("e_probe_youtube", ok, probe_thumb_info + f" text_snip={text_blob[:200]!r}")
    except Exception as exc:
        record("e_probe_youtube", False, str(exc))

    try:
        call = tools_call(
            base,
            access,
            5,
            "video_reader_probe_url",
            {"url": "https://www.youtube.com/playlist?list=PLBCF2DAC6FFB574DE"},
        )
        res = call.get("result") or {}
        is_err = bool(res.get("isError"))
        text_blob = " ".join(c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text").lower()
        ok = is_err and "playlist" in text_blob
        record("f_neg_playlist", ok, f"isError={is_err} text={text_blob[:160]!r}")
    except Exception as exc:
        record("f_neg_playlist", False, str(exc))

    try:
        call = tools_call(
            base,
            access,
            6,
            "video_reader_probe_url",
            {"url": "https://vimeo.com/148751763"},
        )
        res = call.get("result") or {}
        is_err = bool(res.get("isError"))
        text_blob = " ".join(c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text").lower()
        ok = is_err and "unsupported_site" in text_blob
        record("f_neg_vimeo", ok, f"isError={is_err} text={text_blob[:160]!r}")
    except Exception as exc:
        record("f_neg_vimeo", False, str(exc))

    all_ok = all(r[1] for r in results)
    log(f"E2E_PASS={1 if all_ok else 0}")
    log(f"MCP_URL={base}/mcp")
    log(f"PIN={pin}")
    if probe_thumb_info:
        log(f"YOUTUBE_THUMB={probe_thumb_info}")
    write_report()
    return 0 if all_ok else 1


def write_report() -> None:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    REPORT.chmod(0o600)


if __name__ == "__main__":
    sys.exit(main())
