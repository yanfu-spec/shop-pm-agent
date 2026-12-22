#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/environment.sh"
cd "$YAN_MEETING_ROOT"
"$YAN_MEETING_ROOT/.venv/bin/python" scripts/service_process.py status
