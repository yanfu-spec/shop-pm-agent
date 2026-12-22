#!/usr/bin/env bash
set -uo pipefail
source "$(dirname "$0")/environment.sh"
cd "$YAN_MEETING_ROOT"
YAN_STOP_RESULT=0
"$YAN_MEETING_ROOT/.venv/bin/python" scripts/service_process.py stop-meeting || YAN_STOP_RESULT=1
if docker info >/dev/null 2>&1; then
  docker compose down --timeout 20 || YAN_STOP_RESULT=1
fi
"$YAN_MEETING_ROOT/.venv/bin/python" scripts/service_process.py stop-ollama || YAN_STOP_RESULT=1
if [ -f "$LIMA_HOME/colima/lima.yaml" ]; then
  colima stop || YAN_STOP_RESULT=1
fi
"$YAN_MEETING_ROOT/.venv/bin/python" scripts/service_process.py status
exit "$YAN_STOP_RESULT"
