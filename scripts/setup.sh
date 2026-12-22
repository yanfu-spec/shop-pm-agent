#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if /usr/bin/arch -arm64 /usr/bin/true 2>/dev/null; then
  # Reuse the project's checked Rosetta client tools and install the VZ tools natively.
  /usr/bin/arch -x86_64 /usr/bin/python3 scripts/install_tools.py
  /usr/bin/python3 scripts/install_tools.py --arm-runtime
else
  python3 scripts/install_tools.py
fi
source scripts/environment.sh
if [ ! -d vendor/joinly ]; then
  git clone --depth 1 --branch v0.5.4 https://github.com/joinly-ai/joinly.git vendor/joinly
fi
if [ -e vendor/joinly/.git ] && [ "$(git -C vendor/joinly rev-parse HEAD)" != aa729ff44bf7c3e9716e38adaeabd032d3258e21 ]; then
  printf '%s\n' '本地 joinly 源码版本与检查版本不同，请先核对后再继续。' >&2
  exit 1
fi
uv python install 3.12.16
UV_PROJECT_ENVIRONMENT="$YAN_MEETING_ROOT/.venv" uv sync --project vendor/joinly --package joinly-client --python 3.12.16 --locked --no-dev
uv pip install --python .venv/bin/python -r config/client-extra-requirements.txt
if [ ! -f config/client.env ]; then
  cp config/client.env.example config/client.env
  chmod 600 config/client.env
fi
bash scripts/start.sh
ollama pull qwen2.5:1.5b
printf '%s\n' '本机安装完成。尚未加入任何会议；本场授权卡需要单独填写。'
