#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
GATEWAY_URL="${GATEWAY_URL:-http://127.0.0.1:8887}"
CF_BIN="$(command -v cloudflared)"

read_pin() {
  local envf="${ROOT}/deploy/.env"
  if [[ -f "$envf" ]]; then
    grep -E '^GATEWAY_PIN=' "$envf" | head -1 | cut -d= -f2-
  fi
}

update_public_url() {
  local url="$1"
  url="${url%/}"
  [[ -n "$url" ]] || return 0
  local envf="${ROOT}/deploy/.env"
  if [[ -f "$envf" ]]; then
    if grep -q '^PUBLIC_BASE_URL=' "$envf"; then
      sed -i "s|^PUBLIC_BASE_URL=.*|PUBLIC_BASE_URL=${url}|" "$envf"
    else
      echo "PUBLIC_BASE_URL=${url}" >>"$envf"
    fi
    chmod 600 "$envf"
  fi
  local pin
  pin="$(read_pin)"
  umask 077
  {
    echo "Calen Video Reader remote MCP"
    echo "Remote MCP URL: ${url}/mcp"
    echo "Gateway PIN: ${pin:-<see deploy/.env>}"
    echo "Docker service: video-reader (docker compose)"
    echo "Tunnel systemd: calen-video-reader-tunnel.service"
    echo "Health: ${url}/healthz"
    echo "OAuth AS: ${url}/.well-known/oauth-authorization-server/mcp"
    echo "Updated: $(date -Is)"
  } >"${ROOT}/VIDEO_READER_CONNECTION.txt"
  chmod 600 "${ROOT}/VIDEO_READER_CONNECTION.txt"
  echo "[tunnel] public URL => ${url}" >&2
}

if [[ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]]; then
  echo "[tunnel] named tunnel via token" >&2
  if [[ -n "${PUBLIC_BASE_URL:-}" ]]; then
    update_public_url "$PUBLIC_BASE_URL"
  fi
  exec "$CF_BIN" tunnel run --token "$CLOUDFLARE_TUNNEL_TOKEN"
fi

CFG="${ROOT}/deploy/cloudflared-config.yml"
if [[ -f "$CFG" ]]; then
  echo "[tunnel] named tunnel via ${CFG}" >&2
  if [[ -n "${PUBLIC_BASE_URL:-}" ]]; then
    update_public_url "$PUBLIC_BASE_URL"
  fi
  exec "$CF_BIN" tunnel --config "$CFG" run
fi

echo "[tunnel] quick tunnel fallback (capture trycloudflare URL)" >&2
LOG="${ROOT}/deploy/cloudflared-quick.log"
: >"$LOG"
"$CF_BIN" tunnel --url "$GATEWAY_URL" --no-autoupdate 2>&1 | tee "$LOG" &
CF_PID=$!
for _ in $(seq 1 60); do
  if url=$(grep -oE 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com' "$LOG" | head -1); then
    update_public_url "$url"
    break
  fi
  sleep 1
done
wait "$CF_PID"
