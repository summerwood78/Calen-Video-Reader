#!/usr/bin/env python3
"""Offline tests for persistent hashed OAuth access and refresh tokens."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
os.environ.setdefault("GATEWAY_PIN", "oauth-persistence-test-pin")
os.environ.setdefault("STATE_DIR", "/tmp/calen-video-reader-oauth-test")

import server  # noqa: E402

SCHEMA_HASH = "09c455502bc4e2a9595550f3ee2bf0ff622a6fae013267902c610e7c08c16ba1"


class OAuthStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_token_file = server.TOKEN_STORE_FILE
        self.old_clients_file = server.CLIENTS_FILE
        self.old_pin = server.GATEWAY_PIN
        server.TOKEN_STORE_FILE = Path(self.tmp.name) / "oauth-tokens.json"
        server.CLIENTS_FILE = Path(self.tmp.name) / "oauth-clients.json"
        server.GATEWAY_PIN = "oauth-persistence-test-pin"
        with server._lock:
            server._clients.clear()
            server._auth_codes.clear()
            server._access_tokens.clear()
            server._refresh_tokens.clear()
            server._token_store_healthy = True
            server._clients["client-test"] = {
                "client_id": "client-test",
                "client_secret": None,
                "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
                "grant_types": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_method": "none",
                "client_name": "Test",
                "created_at": time.time(),
            }

    def tearDown(self) -> None:
        with server._lock:
            server._clients.clear()
            server._auth_codes.clear()
            server._access_tokens.clear()
            server._refresh_tokens.clear()
            server._token_store_healthy = True
        server.TOKEN_STORE_FILE = self.old_token_file
        server.CLIENTS_FILE = self.old_clients_file
        server.GATEWAY_PIN = self.old_pin
        self.tmp.cleanup()

    def issue(self, scope: str = "openid offline_access mcp", resource: str = "") -> dict:
        with server._lock:
            body = server._create_token_pair_locked(
                "client-test", scope, resource, issue_refresh="offline_access" in scope.split()
            )
            server._save_tokens_locked()
        return body

    def handler(self, form: dict[str, str] | None = None):
        handler = object.__new__(server.Handler)
        handler.headers = {}
        handler._parse_form = lambda _raw: dict(form or {})
        handler.sent = []
        handler._send = lambda status, body, content_type, extra=None: handler.sent.append(
            (status, json.loads(body or b"{}"), content_type)
        )
        return handler

    def test_access_token_survives_reload_and_authorizes(self):
        body = self.issue(resource="https://example.test/mcp")
        raw = body["access_token"]
        self.assertNotIn(raw, server.TOKEN_STORE_FILE.read_text())
        with server._lock:
            server._access_tokens.clear()
            server._refresh_tokens.clear()
        self.assertTrue(server._load_tokens())
        handler = self.handler()
        handler.headers = {
            "Authorization": f"Bearer {raw}",
            "Host": "example.test",
            "X-Forwarded-Proto": "https",
        }
        self.assertTrue(server.Handler._require_bearer(handler))

    def test_wrong_resource_is_rejected(self):
        raw = self.issue(resource="https://other.test/mcp")["access_token"]
        handler = self.handler()
        handler.headers = {
            "Authorization": f"Bearer {raw}",
            "Host": "example.test",
            "X-Forwarded-Proto": "https",
        }
        self.assertFalse(server.Handler._require_bearer(handler))

    def test_expired_access_is_rejected_and_cleaned(self):
        raw = self.issue()["access_token"]
        with server._lock:
            server._access_tokens[server._token_hash(raw)]["expires_at"] = time.time() - 1
            server._save_tokens_locked()
        server._cleanup_expired()
        self.assertNotIn(server._token_hash(raw), server._access_tokens)
        self.assertNotIn(server._token_hash(raw), server.TOKEN_STORE_FILE.read_text())

    def test_revoked_access_remains_rejected_after_reload(self):
        raw = self.issue()["access_token"]
        handler = self.handler({"token": raw})
        server.Handler._handle_revoke(handler, b"")
        self.assertEqual(handler.sent[-1][0], 200)
        with server._lock:
            server._access_tokens.clear()
        self.assertTrue(server._load_tokens())
        self.assertTrue(server._access_tokens[server._token_hash(raw)]["revoked"])

    def test_refresh_issued_only_with_offline_access(self):
        self.assertIn("refresh_token", self.issue("openid offline_access mcp"))
        self.assertNotIn("refresh_token", self.issue("mcp"))

    def test_refresh_rotation_and_replay_prevention(self):
        first = self.issue()
        old_refresh = first["refresh_token"]
        handler = self.handler(
            {"grant_type": "refresh_token", "refresh_token": old_refresh, "client_id": "client-test"}
        )
        server.Handler._handle_token(handler, b"")
        self.assertEqual(handler.sent[-1][0], 200)
        second = handler.sent[-1][1]
        self.assertIn("access_token", second)
        self.assertIn("refresh_token", second)
        self.assertNotEqual(second["refresh_token"], old_refresh)
        self.assertTrue(server._refresh_tokens[server._token_hash(old_refresh)]["revoked"])
        replay = self.handler(
            {"grant_type": "refresh_token", "refresh_token": old_refresh, "client_id": "client-test"}
        )
        server.Handler._handle_token(replay, b"")
        self.assertEqual(replay.sent[-1][0], 400)
        self.assertEqual(replay.sent[-1][1]["error"], "invalid_grant")

    def test_refresh_identity_scope_and_resource_cannot_broaden(self):
        first = self.issue("openid offline_access mcp", "https://example.test/mcp")
        handler = self.handler(
            {
                "grant_type": "refresh_token",
                "refresh_token": first["refresh_token"],
                "client_id": "client-test",
                "scope": "admin openid offline_access mcp",
                "resource": "https://evil.test/mcp",
            }
        )
        server.Handler._handle_token(handler, b"")
        body = handler.sent[-1][1]
        access_record = server._access_tokens[server._token_hash(body["access_token"])]
        self.assertEqual(access_record["scope"], "openid offline_access mcp")
        self.assertEqual(access_record["resource"], "https://example.test/mcp")
        wrong_client = self.handler(
            {
                "grant_type": "refresh_token",
                "refresh_token": body["refresh_token"],
                "client_id": "different-client",
            }
        )
        server.Handler._handle_token(wrong_client, b"")
        self.assertEqual(wrong_client.sent[-1][0], 400)

    def test_revoked_refresh_remains_rejected_after_reload(self):
        raw = self.issue()["refresh_token"]
        handler = self.handler({"token": raw})
        server.Handler._handle_revoke(handler, b"")
        with server._lock:
            server._refresh_tokens.clear()
        self.assertTrue(server._load_tokens())
        replay = self.handler({"grant_type": "refresh_token", "refresh_token": raw})
        server.Handler._handle_token(replay, b"")
        self.assertEqual(replay.sent[-1][0], 400)

    def test_malformed_store_fails_closed_without_secret_diagnostic(self):
        secret = "raw-secret-that-must-not-log"
        server.TOKEN_STORE_FILE.write_text("{malformed " + secret)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertFalse(server._load_tokens())
        self.assertEqual(server._access_tokens, {})
        self.assertEqual(server._refresh_tokens, {})
        self.assertNotIn(secret, output.getvalue())
        self.assertIn(secret, server.TOKEN_STORE_FILE.read_text())

    def test_non_sha256_store_key_fails_closed(self):
        record = {
            "client_id": "client-test",
            "scope": "mcp",
            "resource": "",
            "issued_at": time.time(),
            "expires_at": time.time() + 60,
            "revoked": False,
        }
        server.TOKEN_STORE_FILE.write_text(
            json.dumps({"version": 1, "access_tokens": {"z" * 64: record}, "refresh_tokens": {}})
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(server._load_tokens())
        self.assertEqual(server._access_tokens, {})

    def test_atomic_failure_preserves_previous_file(self):
        self.issue()
        before = server.TOKEN_STORE_FILE.read_bytes()
        with server._lock, mock.patch("server.os.replace", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                server._save_tokens_locked()
        self.assertEqual(server.TOKEN_STORE_FILE.read_bytes(), before)

    def test_token_and_client_store_permissions_are_0600(self):
        self.issue()
        with server._lock:
            server._save_clients()
        self.assertEqual(stat.S_IMODE(server.TOKEN_STORE_FILE.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(server.CLIENTS_FILE.stat().st_mode), 0o600)

    def test_raw_tokens_never_persisted(self):
        body = self.issue()
        persisted = server.TOKEN_STORE_FILE.read_text()
        self.assertNotIn(body["access_token"], persisted)
        self.assertNotIn(body["refresh_token"], persisted)
        self.assertIn(server._token_hash(body["access_token"]), persisted)

    def test_metadata_and_tool_schema_compatibility(self):
        metadata = server._oauth_metadata("https://example.test")
        self.assertIn("authorization_code", metadata["grant_types_supported"])
        self.assertIn("refresh_token", metadata["grant_types_supported"])
        self.assertIn("offline_access", metadata["scopes_supported"])
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        serialized = json.dumps(server._mcp_tools_list(), sort_keys=True, separators=(",", ":"))
        self.assertEqual(hashlib.sha256(serialized.encode()).hexdigest(), SCHEMA_HASH)


class OAuthHTTPFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_token_file = server.TOKEN_STORE_FILE
        self.old_clients_file = server.CLIENTS_FILE
        self.old_pin = server.GATEWAY_PIN
        server.TOKEN_STORE_FILE = Path(self.tmp.name) / "oauth-tokens.json"
        server.CLIENTS_FILE = Path(self.tmp.name) / "oauth-clients.json"
        server.GATEWAY_PIN = "oauth-persistence-test-pin"
        with server._lock:
            server._clients.clear()
            server._auth_codes.clear()
            server._access_tokens.clear()
            server._refresh_tokens.clear()
            server._token_store_healthy = True
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        with server._lock:
            server._clients.clear()
            server._auth_codes.clear()
            server._access_tokens.clear()
            server._refresh_tokens.clear()
            server._token_store_healthy = True
        server.TOKEN_STORE_FILE = self.old_token_file
        server.CLIENTS_FILE = self.old_clients_file
        server.GATEWAY_PIN = self.old_pin
        self.tmp.cleanup()

    def request(self, path: str, *, data: bytes | None = None, follow: bool = True):
        req = urllib.request.Request(self.base + path, data=data, method="POST" if data is not None else "GET")
        if data is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        handlers = []
        if not follow:
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl): return None
            handlers.append(NoRedirect())
        try:
            with urllib.request.build_opener(*handlers).open(req, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_dcr_pin_pkce_code_refresh_and_mcp_flow(self):
        registration = json.dumps(
            {
                "client_name": "Persistence test",
                "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
                "grant_types": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_method": "none",
            }
        ).encode()
        req = urllib.request.Request(
            self.base + "/register",
            data=registration,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            client = json.loads(response.read())
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        state = secrets.token_urlsafe(8)
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
                "scope": "openid offline_access mcp",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        status, headers, _ = self.request(
            "/authorize?" + query,
            data=urllib.parse.urlencode({"pin": server.GATEWAY_PIN}).encode(),
            follow=False,
        )
        self.assertEqual(status, 302)
        parsed = urllib.parse.urlparse(headers["Location"])
        code = urllib.parse.parse_qs(parsed.query)["code"][0]
        token_form = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
                "client_id": client["client_id"],
                "code_verifier": verifier,
            }
        ).encode()
        status, _, raw = self.request("/token", data=token_form)
        tokens = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertIn("refresh_token", tokens)
        with server._lock:
            server._access_tokens.clear()
            server._refresh_tokens.clear()
        self.assertTrue(server._load_tokens())
        rpc = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
        req = urllib.request.Request(
            self.base + "/mcp",
            data=rpc,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + tokens["access_token"]},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            tools = json.loads(response.read())["result"]["tools"]
        self.assertEqual(len(tools), 11)


if __name__ == "__main__":
    unittest.main()
