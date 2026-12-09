#!/bin/sh
# March7thAssistant Headless Cloud Server Container Entrypoint
set -eu

cd "${APP_DIR:-/app}"

mkdir -p "${M7A_DATA_DIR:-/app/userdata}" /app/configs "${M7A_PROFILE_ROOT:-/app/browser_profiles}" /app/logs

echo "[entrypoint] Starting March7thAssistant Headless Cloud Server on ${M7A_HOST:-0.0.0.0}:${M7A_PORT:-5075}..."
exec python main_headless.py \
  --serve \
  --host "${M7A_HOST:-0.0.0.0}" \
  --port "${M7A_PORT:-5075}" \
  --data-dir "${M7A_DATA_DIR:-/app/userdata}" \
  --configs-dir /app/configs \
  --logs-dir /app/logs
