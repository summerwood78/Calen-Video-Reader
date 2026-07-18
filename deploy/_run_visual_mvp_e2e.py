#!/usr/bin/env python3
"""Public OAuth + MCP E2E for Calen Video Reader 1.0.0-rc1 (all 9 tools)."""
from __future__ import annotations

import base64
import importlib.util
import json
import re
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "deploy" / "_run_probe_e2e.py"
REPORT = ROOT / "deploy" / "visual-mvp-e2e-report.txt"
VIDEO_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

EXPECTED_TOOLS = {
    "video_reader_test_image",
    "video_reader_probe_url",
    "video_reader_prepare_transcript",
    "video_reader_get_transcript_chunk",
    "video_reader_prepare_frames",
    "video_reader_get_frame_batch",
    "video_reader_get_frames_near_timestamp",
    "video_reader_get_job_status",
    "video_reader_cleanup_job",
    "video_reader_get_evidence_manifest",
    "video_reader_get_evidence_timeline",
}

CTX = ssl.create_default_context()

spec = importlib.util.spec_from_file_location("probe_e2e", PROBE)
probe = importlib.util.module_from_spec(spec)
assert spec.loader
spec.loader.exec_module(probe)

lines: list[str] = []
results: list[tuple[str, bool, str]] = []
metrics: dict[str, Any] = {}


def log(msg: str) -> None:
    lines.append(msg)
    print(msg, flush=True)


def record(step: str, ok: bool, detail: str = "") -> None:
    results.append((step, ok, detail))
    log(f"{'PASS' if ok else 'FAIL'} {step}" + (f" — {detail}" if detail else ""))


def write_report() -> None:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    REPORT.chmod(0o600)


def http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
    timeout: int = 120,
) -> tuple[int, dict[str, str], bytes]:
    headers = dict(headers or {})
    if data is not None and "Content-Type" not in headers:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    if not follow_redirects:

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N803
                return None

        opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=CTX))
    else:
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=CTX))
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, body
    except urllib.error.HTTPError as e:
        body = e.read()
        hdrs = {k.lower(): v for k, v in e.headers.items()}
        return e.code, hdrs, body


def mcp_call(
    base: str,
    token: str,
    req_id: int,
    method: str,
    params: dict[str, Any] | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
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
        timeout=timeout,
    )
    if status != 200:
        raise RuntimeError(f"MCP {method} HTTP {status}: {body[:500]!r}")
    out = json.loads(body.decode("utf-8"))
    if "error" in out:
        raise RuntimeError(f"MCP {method} error: {out['error']}")
    return out


def tools_call(
    base: str,
    token: str,
    req_id: int,
    name: str,
    arguments: dict[str, Any] | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    return mcp_call(
        base,
        token,
        req_id,
        "tools/call",
        {"name": name, "arguments": arguments or {}},
        timeout=timeout,
    )


def content_text(res: dict[str, Any]) -> str:
    return "\n".join(c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text")


def extract_json_blob(text: str) -> dict[str, Any] | None:
    # Prefer first top-level object in text
    start = text.find("{")
    if start < 0:
        return None
    try:
        return json.loads(text[start:])
    except json.JSONDecodeError:
        # brace-balance scan
        depth = 0
        for i, ch in enumerate(text[start:], start=start):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except json.JSONDecodeError:
                        return None
    return None


def has_timestamp_lines(text: str) -> bool:
    return bool(
        re.search(
            r"\[\d{1,2}:\d{2}(?::\d{2})?\.\d{3}\s+[–-]\s+\d{1,2}:\d{2}(?::\d{2})?\.\d{3}\]",
            text,
        )
    )


def oauth_token(base: str, pin: str) -> str:
    verifier, challenge = probe.pkce_pair()
    reg_body = json.dumps(
        {
            "client_name": "e2e-visual-mvp",
            "redirect_uris": [probe.REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "none",
        }
    ).encode("utf-8")
    status, _, body = http_request(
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
    status, hdrs, body = http_request(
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
    status, _, body = http_request(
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


def local_health() -> dict[str, Any]:
    status, _, body = http_request("http://127.0.0.1:8887/healthz", timeout=30)
    if status != 200:
        raise RuntimeError(f"local healthz HTTP {status}")
    return json.loads(body.decode("utf-8"))


def main() -> int:
    ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    log(f"=== Video Reader visual MVP E2E {ts} ===")
    log("TARGET_VIDEO=" + VIDEO_URL)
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

    try:
        hz = local_health()
        metrics["health_before"] = hz
        ok = (
            hz.get("status") == "ok"
            and hz.get("version") == "1.0.0-rc1"
            and hz.get("ffmpeg") is True
            and hz.get("yt_dlp") is True
            and (hz.get("worker") or {}).get("worker_alive") is True
        )
        record(
            "healthz_local",
            ok,
            f"version={hz.get('version')} ffmpeg={hz.get('ffmpeg')} "
            f"yt_dlp={hz.get('yt_dlp')} worker={hz.get('worker')}",
        )
    except Exception as exc:
        record("healthz_local", False, str(exc))

    try:
        status, _, body = http_request(f"{base}/healthz", timeout=60)
        pub = json.loads(body.decode("utf-8"))
        ok = status == 200 and pub.get("version") == "1.0.0-rc1"
        record("healthz_public", ok, f"status={status} version={pub.get('version')}")
    except Exception as exc:
        record("healthz_public", False, str(exc))

    as_url = f"{base}/.well-known/oauth-authorization-server/mcp"
    try:
        status, _, body = http_request(as_url)
        meta = json.loads(body.decode("utf-8"))
        ok = status == 200 and meta.get("issuer") == base
        record("oauth_as_discover", ok, f"status={status}")
    except Exception as exc:
        record("oauth_as_discover", False, str(exc))

    try:
        access = oauth_token(base, pin)
        record("oauth_dcr_pin_token", True, f"token_len={len(access)}")
    except Exception as exc:
        record("oauth_dcr_pin_token", False, str(exc))
        write_report()
        return 1

    req_id = 1
    try:
        init = mcp_call(
            base,
            access,
            req_id,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "e2e-visual-mvp", "version": "1"},
            },
        )
        req_id += 1
        record("mcp_initialize", "result" in init, str((init.get("result") or {}).get("serverInfo")))
    except Exception as exc:
        record("mcp_initialize", False, str(exc))

    try:
        lst = mcp_call(base, access, req_id, "tools/list")
        req_id += 1
        names = {t.get("name") for t in (lst.get("result") or {}).get("tools", [])}
        ok = EXPECTED_TOOLS <= names and len(names) == 11
        record("tools_list_9", ok, f"count={len(names)} tools={sorted(names)}")
        metrics["tools"] = sorted(names)
    except Exception as exc:
        record("tools_list_9", False, str(exc))

    # 1) test_image
    try:
        t0 = time.perf_counter()
        call = tools_call(base, access, req_id, "video_reader_test_image")
        req_id += 1
        res = call.get("result") or {}
        img = next((c for c in (res.get("content") or []) if c.get("type") == "image"), None)
        raw = base64.b64decode((img or {}).get("data", "") or "")
        magic, kind = probe.image_magic_ok(raw)
        ok = (not res.get("isError")) and kind == "png" and (img or {}).get("mimeType") == "image/png"
        record(
            "tool_test_image",
            ok,
            f"mime={(img or {}).get('mimeType')} magic={kind} bytes={len(raw)} "
            f"dt={time.perf_counter()-t0:.2f}s",
        )
    except Exception as exc:
        record("tool_test_image", False, str(exc))

    # 2) probe_url
    try:
        t0 = time.perf_counter()
        call = tools_call(base, access, req_id, "video_reader_probe_url", {"url": VIDEO_URL}, timeout=180)
        req_id += 1
        res = call.get("result") or {}
        text = content_text(res)
        img = next((c for c in (res.get("content") or []) if c.get("type") == "image"), None)
        raw = base64.b64decode((img or {}).get("data", "") or "")
        magic, kind = probe.image_magic_ok(raw)
        mime = (img or {}).get("mimeType", "")
        ok = (not res.get("isError")) and bool(img) and magic and mime.startswith("image/")
        record(
            "tool_probe_url",
            ok,
            f"mime={mime} magic={kind} bytes={len(raw)} dt={time.perf_counter()-t0:.2f}s "
            f"snip={text[:160]!r}",
        )
        metrics["probe_dt_s"] = round(time.perf_counter() - t0, 2)
    except Exception as exc:
        record("tool_probe_url", False, str(exc))

    transcript_job_id = ""
    # 3) prepare_transcript
    try:
        t0 = time.perf_counter()
        call = tools_call(
            base,
            access,
            req_id,
            "video_reader_prepare_transcript",
            {"url": VIDEO_URL, "language": "en"},
            timeout=180,
        )
        req_id += 1
        res = call.get("result") or {}
        text = content_text(res)
        summary = extract_json_blob(text) or {}
        transcript_job_id = str(summary.get("job_id") or "")
        ok = (
            (not res.get("isError"))
            and bool(transcript_job_id)
            and int(summary.get("segment_count") or 0) >= 1
        )
        record(
            "tool_prepare_transcript",
            ok,
            f"job_id={transcript_job_id} segments={summary.get('segment_count')} "
            f"chunks={summary.get('chunk_count')} source={summary.get('caption_source')} "
            f"dt={time.perf_counter()-t0:.2f}s",
        )
        metrics["transcript_job_id"] = transcript_job_id
        metrics["caption_source"] = summary.get("caption_source")
        metrics["segment_count"] = summary.get("segment_count")
    except Exception as exc:
        record("tool_prepare_transcript", False, str(exc))

    # 4) get_transcript_chunk
    try:
        if not transcript_job_id:
            raise RuntimeError("no transcript job_id")
        t0 = time.perf_counter()
        call = tools_call(
            base,
            access,
            req_id,
            "video_reader_get_transcript_chunk",
            {"job_id": transcript_job_id, "chunk_number": 1},
        )
        req_id += 1
        res = call.get("result") or {}
        text = content_text(res)
        ok = (not res.get("isError")) and has_timestamp_lines(text) and len(text) > 20
        record(
            "tool_get_transcript_chunk",
            ok,
            f"timestamped={has_timestamp_lines(text)} len={len(text)} dt={time.perf_counter()-t0:.2f}s",
        )
    except Exception as exc:
        record("tool_get_transcript_chunk", False, str(exc))

    frame_job_id = ""
    # 5) prepare_frames (attach to transcript job when possible)
    try:
        args: dict[str, Any] = {"url": VIDEO_URL, "frame_mode": "combined"}
        if transcript_job_id:
            args["job_id"] = transcript_job_id
        hz0 = local_health()
        storage0 = int(hz0.get("jobs_root_bytes") or 0)
        t0 = time.perf_counter()
        call = tools_call(
            base,
            access,
            req_id,
            "video_reader_prepare_frames",
            args,
            timeout=600,
        )
        req_id += 1
        prepare_dt = time.perf_counter() - t0
        res = call.get("result") or {}
        text = content_text(res)
        if res.get("isError"):
            log(f"prepare_frames_error_text={text[:800]!r}")
        summary = extract_json_blob(text) or {}
        frame_job_id = str(summary.get("job_id") or transcript_job_id or "")
        state = str(summary.get("state") or "")
        if res.get("isError") and summary.get("error"):
            metrics["prepare_frames_error"] = summary.get("error")

        # Poll if processing
        poll_count = 0
        while state in {"processing", "queued", "downloading_video", "extracting_frames", "probing"} and poll_count < 90:
            time.sleep(2)
            poll_count += 1
            st = tools_call(
                base,
                access,
                req_id,
                "video_reader_get_job_status",
                {"job_id": frame_job_id},
                timeout=60,
            )
            req_id += 1
            st_res = st.get("result") or {}
            st_sum = extract_json_blob(content_text(st_res)) or {}
            state = str(st_sum.get("state") or "")
            if state in {"frames_ready", "completed", "failed"}:
                summary = st_sum
                break

        hz1 = local_health()
        storage1 = int(hz1.get("jobs_root_bytes") or 0)
        metrics["prepare_frames_dt_s"] = round(prepare_dt, 2)
        metrics["prepare_frames_wall_s"] = round(time.perf_counter() - t0, 2)
        metrics["storage_before_bytes"] = storage0
        metrics["storage_after_prepare_bytes"] = storage1
        metrics["storage_peak_delta_bytes"] = max(0, storage1 - storage0)
        metrics["total_selected_frames"] = summary.get("total_selected_frames") or summary.get("frame_count")
        metrics["total_frame_batches"] = summary.get("total_frame_batches") or summary.get("frame_batch_count")
        metrics["duplicates_removed"] = summary.get("duplicates_removed")
        metrics["frame_state"] = state
        metrics["frame_job_id"] = frame_job_id
        metrics["batch_ranges"] = summary.get("batch_ranges") or summary.get("extras", {}).get("frame_batches")

        frames_n = int(metrics["total_selected_frames"] or 0)
        batches_n = int(metrics["total_frame_batches"] or 0)
        ok = (
            (not res.get("isError") or state in {"frames_ready", "completed"})
            and bool(frame_job_id)
            and frames_n >= 1
            and batches_n >= 1
            and state in {"frames_ready", "completed"}
        )
        record(
            "tool_prepare_frames",
            ok,
            f"job_id={frame_job_id} state={state} frames={frames_n} batches={batches_n} "
            f"dupes={metrics.get('duplicates_removed')} prepare_dt={prepare_dt:.2f}s "
            f"wall={metrics['prepare_frames_wall_s']}s storage_delta={metrics['storage_peak_delta_bytes']}",
        )
    except Exception as exc:
        record("tool_prepare_frames", False, str(exc))

    # 6) get_job_status
    try:
        if not frame_job_id:
            raise RuntimeError("no frame job_id")
        t0 = time.perf_counter()
        call = tools_call(
            base,
            access,
            req_id,
            "video_reader_get_job_status",
            {"job_id": frame_job_id},
        )
        req_id += 1
        res = call.get("result") or {}
        summary = extract_json_blob(content_text(res)) or {}
        ok = (not res.get("isError")) and summary.get("job_id") == frame_job_id and summary.get("frames_available")
        record(
            "tool_get_job_status",
            ok,
            f"state={summary.get('state')} frames_available={summary.get('frames_available')} "
            f"storage_job_bytes={summary.get('storage_job_bytes')} dt={time.perf_counter()-t0:.2f}s",
        )
        metrics["status_storage_job_bytes"] = summary.get("storage_job_bytes")
        metrics["expires_at"] = summary.get("expires_at")
        if summary.get("storage_job_bytes"):
            metrics["storage_peak_bytes"] = int(summary["storage_job_bytes"])
    except Exception as exc:
        record("tool_get_job_status", False, str(exc))

    # 7) get_frame_batch — JPEG magic + ImageContent
    jpeg_ok_count = 0
    image_count = 0
    try:
        if not frame_job_id:
            raise RuntimeError("no frame job_id")
        t0 = time.perf_counter()
        call = tools_call(
            base,
            access,
            req_id,
            "video_reader_get_frame_batch",
            {"job_id": frame_job_id, "batch_number": 1},
            timeout=180,
        )
        req_id += 1
        res = call.get("result") or {}
        content = res.get("content") or []
        images = [c for c in content if c.get("type") == "image"]
        image_count = len(images)
        mime_set = set()
        magic_set = set()
        for img in images:
            mime_set.add(img.get("mimeType"))
            raw = base64.b64decode(img.get("data") or "")
            magic, kind = probe.image_magic_ok(raw)
            magic_set.add(kind)
            if magic and kind == "jpeg" and img.get("mimeType") == "image/jpeg":
                jpeg_ok_count += 1
        ok = (not res.get("isError")) and image_count >= 1 and jpeg_ok_count == image_count
        record(
            "tool_get_frame_batch",
            ok,
            f"images={image_count} jpeg_ok={jpeg_ok_count} mimes={sorted(mime_set)} "
            f"magic={sorted(magic_set)} ImageContent=yes dt={time.perf_counter()-t0:.2f}s",
        )
        metrics["batch1_images"] = image_count
        metrics["batch1_jpeg_magic_ok"] = jpeg_ok_count
        metrics["imagecontent_confirmed"] = image_count > 0 and jpeg_ok_count == image_count
    except Exception as exc:
        record("tool_get_frame_batch", False, str(exc))

    # 8) evidence timeline — bounded JSON/text only
    try:
        if not frame_job_id:
            raise RuntimeError("no frame job_id")
        t0 = time.perf_counter()
        call = tools_call(
            base,
            access,
            req_id,
            "video_reader_get_evidence_timeline",
            {"job_id": frame_job_id, "max_entries": 8},
        )
        req_id += 1
        res = call.get("result") or {}
        content = res.get("content") or []
        summary = extract_json_blob(content_text(res)) or {}
        timeline = summary.get("timeline") or []
        gaps = summary.get("evidence_gaps") or []
        blob = content_text(res)
        ok = (
            (not res.get("isError"))
            and summary.get("tool") == "video_reader_get_evidence_timeline"
            and len(timeline) <= 8
            and len(gaps) <= 8
            and all(len(entry.get("visual_evidence") or []) <= 2 for entry in timeline)
            and all(item.get("type") == "text" for item in content)
            and '"filename"' not in blob
            and '"phash"' not in blob
            and '"mimeType"' not in blob
        )
        record(
            "tool_get_evidence_timeline",
            ok,
            f"entries={len(timeline)} gaps={len(gaps)} text_only=yes dt={time.perf_counter()-t0:.2f}s",
        )
        metrics["timeline_entries"] = len(timeline)
        metrics["timeline_gaps"] = len(gaps)
    except Exception as exc:
        record("tool_get_evidence_timeline", False, str(exc))

    # 9) get_frames_near_timestamp
    try:
        if not frame_job_id:
            raise RuntimeError("no frame job_id")
        t0 = time.perf_counter()
        call = tools_call(
            base,
            access,
            req_id,
            "video_reader_get_frames_near_timestamp",
            {
                "job_id": frame_job_id,
                "timestamp_seconds": 5.0,
                "window_seconds": 5,
                "frame_count": 3,
            },
            timeout=180,
        )
        req_id += 1
        res = call.get("result") or {}
        images = [c for c in (res.get("content") or []) if c.get("type") == "image"]
        near_ok = 0
        for img in images:
            raw = base64.b64decode(img.get("data") or "")
            magic, kind = probe.image_magic_ok(raw)
            if magic and kind == "jpeg" and img.get("mimeType") == "image/jpeg":
                near_ok += 1
        ok = (not res.get("isError")) and len(images) >= 1 and near_ok == len(images)
        record(
            "tool_get_frames_near_timestamp",
            ok,
            f"images={len(images)} jpeg_ok={near_ok} dt={time.perf_counter()-t0:.2f}s",
        )
        metrics["near_ts_images"] = len(images)
    except Exception as exc:
        record("tool_get_frames_near_timestamp", False, str(exc))

    # 10) cleanup_job (+ idempotent second call)
    try:
        if not frame_job_id:
            raise RuntimeError("no frame job_id")
        t0 = time.perf_counter()
        call = tools_call(
            base,
            access,
            req_id,
            "video_reader_cleanup_job",
            {"job_id": frame_job_id},
        )
        req_id += 1
        res = call.get("result") or {}
        summary = extract_json_blob(content_text(res)) or {}
        call2 = tools_call(
            base,
            access,
            req_id,
            "video_reader_cleanup_job",
            {"job_id": frame_job_id},
        )
        req_id += 1
        res2 = call2.get("result") or {}
        summary2 = extract_json_blob(content_text(res2)) or {}
        ok = (not res.get("isError")) and (not res2.get("isError")) and summary.get("ok") is True
        record(
            "tool_cleanup_job",
            ok,
            f"first={summary} second={summary2} dt={time.perf_counter()-t0:.2f}s",
        )
        hz2 = local_health()
        metrics["storage_after_cleanup_bytes"] = hz2.get("jobs_root_bytes")
        metrics["cleanup_runs"] = (hz2.get("worker") or {}).get("cleanup_runs")
        metrics["ttl_seconds_note"] = "JOB_TTL_SECONDS default 7200 (2h); explicit cleanup verified"
    except Exception as exc:
        record("tool_cleanup_job", False, str(exc))

    # Metrics block
    log("--- METRICS ---")
    for k in sorted(metrics.keys()):
        log(f"{k}={metrics[k]}")

    all_ok = all(r[1] for r in results)
    passed = sum(1 for r in results if r[1])
    failed = sum(1 for r in results if not r[1])
    log(f"STEPS_PASSED={passed}/{len(results)} FAILED={failed}")
    log(f"E2E_PASS={1 if all_ok else 0}")
    log(f"MCP_URL={base}/mcp")
    log(f"PIN={pin}")
    log(
        "RECOMMENDED_PROMPT=Use prepare_frames on https://www.youtube.com/watch?v=jNQXAC9IVRw "
        "(frame_mode=combined), poll get_job_status if needed, then get_frame_batch batch_number=1 "
        "and describe the JPEG frames; finish with cleanup_job."
    )
    write_report()
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
