#!/usr/bin/env bash
set -euo pipefail
if [ "$#" -gt 1 ] || { [ "$#" -eq 1 ] && [ "$1" != '--join-only' ] && [ "$1" != '--transcribe-only' ]; }; then
  printf '%s\n' '用法：bash scripts/start.sh [--join-only | --transcribe-only]' >&2
  exit 2
fi
source "$(dirname "$0")/environment.sh"
cd "$YAN_MEETING_ROOT"
if [ "$YAN_COLIMA_ARCH" = aarch64 ] && { [ ! -x .tools/arm64/bin/colima ] || [ ! -x .tools/arm64/bin/limactl ]; }; then
  /usr/bin/python3 scripts/install_tools.py --arm-runtime
fi
mkdir -p "$LIMA_HOME/_config"
if ! cmp -s config/lima-loopback.yaml "$LIMA_HOME/_config/override.yaml"; then
  cp config/lima-loopback.yaml "$LIMA_HOME/_config/override.yaml"
fi
if ! docker version --format '{{.Server.Version}}' >/dev/null 2>&1; then
  colima start --vm-type vz --arch "$YAN_COLIMA_ARCH" --cpu 4 --memory 6 --disk 40 --runtime docker --mount none --ssh-config=false --activate=false
fi
# BuildKit reuses unchanged layers; changed voice fixes must not use an old image.
docker compose --progress plain build
docker compose up -d --wait --wait-timeout 180
if [ "${1:-}" = '--join-only' ]; then
  printf '%s\n' '本机入会服务已就绪。'
  exit 0
fi
if [ "${1:-}" = '--transcribe-only' ]; then
  printf '%s\n' '本机转录服务已就绪。'
  exit 0
fi
YAN_MEETING_PROVIDER="$("$YAN_MEETING_ROOT/.venv/bin/python" -c 'from dotenv import load_dotenv; load_dotenv("config/client.env"); from scripts.llm_backend import provider; print(provider())')"
if [ "$YAN_MEETING_PROVIDER" = ollama ]; then
  "$YAN_MEETING_ROOT/.venv/bin/python" scripts/service_process.py start-ollama
else
  "$YAN_MEETING_ROOT/.venv/bin/python" scripts/check_codex.py
fi
"$YAN_MEETING_ROOT/.venv/bin/python" scripts/service_process.py wait-ready
"$YAN_MEETING_ROOT/.venv/bin/python" scripts/service_process.py status
printf '%s\n' '本机服务已就绪；此脚本不会加入会议。'
