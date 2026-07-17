#!/usr/bin/env python3
"""Public OAuth + MCP E2E including transcript tools."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import re
import secrets
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "deploy" / "_run_probe_e2e.py"
REPORT = ROOT / "deploy" / "transcript-e2e-report.txt"

spec = importlib.util.spec_from_file_location("probe_e2e", PROBE)
probe = importlib.util.module_from_spec(spec)
assert spec.loader
spec.loader.exec_module(probe)

lines: list[str] = []
results: list[tuple[str, bool, str]] = []


def log(msg: str) -> None:
    lines.append(msg)


def record(step: str, ok: bool, detail: str = "") -> None:
    results.append((step, ok, detail))
    log(f"{'PASS' if ok else 'FAIL'} {step}" + (f" — {detail}" if detail else ""))


def extract_json_summary(text: str) -> dict[str, Any] | None:
    m = re.search(r"\{\s*\"job_id\"", text)
    if not m:
        return None
    try:
        return json.loads(text[m.start() :])
    except json.JSONDecodeError:
        return None


def has_timestamp_lines(text: str) -> bool:
    return bool(re.search(r"\[\d{1,2}:\d{2}(?::\d{2})?\.\d{3}\s+–\s+\d{1,2}:\d{2}(?::\d{2})?\.\d{3}\]", text))


CANDIDATE_VIDEOS = [
    "https://www.youtube.com/watch?v=jNQXAC9IVRw",
    "https://www.youtube.com/watch?v=8aGhZQkoFbQ",
    "https://www.youtube.com/watch?v=BaW_jenozKc",
]


def oauth_token(base: str, pin: str) -> str:
    verifier, challenge = probe.pkce_pair()
    reg_body = json.dumps(
        {
            "client_name": "e2e-transcript",
            "redirect_uris": [probe.REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "none",
        }
    ).encode("utf-8")
    status, _, body = probe.http_request(
        f"{base}/register",
        method="POST",
        data=reg_body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    reg = json.loads(body.decode("utf-8"))
    client_id = reg.get("client_id", "")
    if status not in (200, 201) or not client_id:
        raise RuntimeError(f"DCR failed status={status} body={body[:300]!r}")

    state = secrets.token_urlsafe(16)
    auth_qs = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": probe.REDIRECT,
            "scope": "mcp",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": f"{base}/mcp",
        }
    )
    status, hdrs, body = probe.http_request(
        f"{base}/authorize?{auth_qs}",
        method="POST",
        data=urllib.parse.urlencode({"pin": pin}).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    loc = hdrs.get("location", "")
    if status not in (302, 303) or not loc:
        raise RuntimeError(f"authorize failed status={status} loc={loc!r}")
    code = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query).get("code", [""])[0]
    token_form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": probe.REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": f"{base}/mcp",
        }
    ).encode("utf-8")
    status, _, body = probe.http_request(
        f"{base}/token",
        method="POST",
        data=token_form,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    tok = json.loads(body.decode("utf-8"))
    access = tok.get("access_token", "")
    if status != 200 or len(access) < 20:
        raise RuntimeError(f"token failed status={status}")
    return access


def main() -> int:
    ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    log(f"=== Video Reader transcript E2E {ts} ===")
    env = probe.load_env()
    pin = env.get("GATEWAY_PIN", "")
    if not pin:
        record("load_pin", False, "missing GATEWAY_PIN")
        write_report()
        return 1

    try:
        base = probe.discover_base()
    except SystemExit as exc:
        record("discover_base", False, str(exc))
        write_report()
        return 1
    log(f"BASE={base}")

    as_url = f"{base}/.well-known/oauth-authorization-server/mcp"
    try:
        status, _, body = probe.http_request(as_url)
        meta = json.loads(body.decode("utf-8"))
        ok = status == 200 and meta.get("issuer") == base
        record("a_oauth_discover", ok, f"status={status}")
    except Exception as exc:
        record("a_oauth_discover", False, str(exc))

    try:
        access = oauth_token(base, pin)
        record("a_dcr_pin_token", True, f"token_len={len(access)}")
    except Exception as exc:
        record("a_dcr_pin_token", False, str(exc))
        write_report()
        return 1

    expected_tools = {
        "video_reader_test_image",
        "video_reader_probe_url",
        "video_reader_prepare_transcript",
        "video_reader_get_transcript_chunk",
    }
    try:
        lst = probe.mcp_call(base, access, 2, "tools/list")
        names = {t.get("name") for t in (lst.get("result") or {}).get("tools", [])}
        ok = expected_tools <= names
        record("b_tools_list_4", ok, f"tools={sorted(names)}")
    except Exception as exc:
        record("b_tools_list_4", False, str(exc))

    try:
        call = probe.tools_call(base, access, 3, "video_reader_test_image")
        res = call.get("result") or {}
        img = next((c for c in (res.get("content") or []) if c.get("type") == "image"), None)
        raw = base64.b64decode((img or {}).get("data", "") or "")
        magic, kind = probe.image_magic_ok(raw)
        ok = (not res.get("isError")) and kind == "png"
        record("c_test_image", ok, f"magic={kind}")
    except Exception as exc:
        record("c_test_image", False, str(exc))

    probe_url = CANDIDATE_VIDEOS[0]
    try:
        call = probe.tools_call(base, access, 4, "video_reader_probe_url", {"url": probe_url})
        res = call.get("result") or {}
        ok = not bool(res.get("isError"))
        record("d_probe_url", ok, f"url={probe_url} isError={res.get('isError')}")
    except Exception as exc:
        record("d_probe_url", False, str(exc))

    caption_url = ""
    caption_source = ""
    job_id = ""
    chunk_has_ts = False
    req_id = 5

    for url in CANDIDATE_VIDEOS:
        try:
            call = probe.tools_call(
                base,
                access,
                req_id,
                "video_reader_prepare_transcript",
                {"url": url, "language": "en"},
            )
            req_id += 1
            res = call.get("result") or {}
            if res.get("isError"):
                text_blob = " ".join(
                    c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text"
                )
                log(f"prepare skip {url}: {text_blob[:200]!r}")
                continue
            text_blob = "\n".join(
                c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text"
            )
            summary = extract_json_summary(text_blob)
            if not summary:
                log(f"prepare no json {url}")
                continue
            needed = (
                "job_id",
                "language",
                "caption_source",
                "segment_count",
                "chunk_count",
                "preview",
                "chunk_ranges",
            )
            if not all(k in summary for k in needed):
                log(f"prepare missing fields {url}: {list(summary.keys())}")
                continue
            if int(summary.get("segment_count") or 0) < 1:
                log(f"prepare zero segments {url}")
                continue
            caption_url = url
            caption_source = str(summary.get("caption_source", ""))
            job_id = str(summary.get("job_id", ""))
            ok = bool(job_id) and summary.get("language") and summary.get("chunk_count", 0) >= 1
            record(
                "e_prepare_transcript",
                ok,
                f"url={url} job_id={job_id} lang={summary.get('language')} "
                f"source={caption_source} segments={summary.get('segment_count')} "
                f"chunks={summary.get('chunk_count')}",
            )
            break
        except Exception as exc:
            log(f"prepare exception {url}: {exc}")
    else:
        record("e_prepare_transcript", False, "no captioned candidate URL worked")

    if job_id:
        try:
            call = probe.tools_call(
                base,
                access,
                req_id,
                "video_reader_get_transcript_chunk",
                {"job_id": job_id, "chunk_number": 1},
            )
            req_id += 1
            res = call.get("result") or {}
            text_blob = "\n".join(
                c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text"
            )
            chunk_has_ts = has_timestamp_lines(text_blob)
            ok = (not res.get("isError")) and len(text_blob) > 20 and chunk_has_ts
            record("f_get_chunk_1", ok, f"timestamped={chunk_has_ts} len={len(text_blob)}")
        except Exception as exc:
            record("f_get_chunk_1", False, str(exc))

    try:
        call = probe.tools_call(
            base,
            access,
            req_id,
            "video_reader_get_transcript_chunk",
            {"job_id": "00000000-0000-0000-0000-000000000000", "chunk_number": 1},
        )
        req_id += 1
        res = call.get("result") or {}
        ok = bool(res.get("isError"))
        record("g_neg_bad_job_id", ok, f"isError={res.get('isError')}")
    except Exception as exc:
        record("g_neg_bad_job_id", False, str(exc))

    try:
        call = probe.tools_call(
            base,
            access,
            req_id,
            "video_reader_prepare_transcript",
            {
                "url": "https://www.youtube.com/playlist?list=PLBCF2DAC6FFB574DE",
                "language": "en",
            },
        )
        res = call.get("result") or {}
        text_blob = " ".join(
            c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text"
        ).lower()
        ok = bool(res.get("isError")) and ("playlist" in text_blob or "unsupported" in text_blob)
        record("h_neg_playlist_prepare", ok, f"isError={res.get('isError')} text={text_blob[:120]!r}")
    except Exception as exc:
        record("h_neg_playlist_prepare", False, str(exc))

    all_ok = all(r[1] for r in results)
    log(f"E2E_PASS={1 if all_ok else 0}")
    log(f"MCP_URL={base}/mcp")
    log(f"PIN={pin}")
    log(f"RECOMMENDED_CAPTION_TEST_URL={caption_url or CANDIDATE_VIDEOS[0]}")
    log(f"CAPTION_SOURCE={caption_source}")
    log(f"CHUNK_TIMESTAMPS={chunk_has_ts}")
    write_report()
    return 0 if all_ok else 1


def write_report() -> None:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    REPORT.chmod(0o600)


if __name__ == "__main__":
    sys.exit(main())
