#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/environment.sh"
cd "$YAN_MEETING_ROOT"
exec "$YAN_MEETING_ROOT/.venv/bin/python" scripts/shirley_bot_meeting.py "$@"
