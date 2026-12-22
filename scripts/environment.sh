#!/usr/bin/env bash
# Source this file; all persistent files remain in this project.
YAN_MEETING_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export YAN_MEETING_ROOT
export PATH="$YAN_MEETING_ROOT/.tools/bin:$PATH"
YAN_RUNTIME_LINK="/private/tmp/yan-joinly-$(printf '%s' "$YAN_MEETING_ROOT" | shasum -a 256 | cut -c1-10)"
mkdir -p "$YAN_MEETING_ROOT/.runtime"
chmod 700 "$YAN_MEETING_ROOT/.runtime"
if [ -L "$YAN_RUNTIME_LINK" ]; then
  if [ "$(readlink "$YAN_RUNTIME_LINK")" != "$YAN_MEETING_ROOT/.runtime" ]; then
    printf '%s\n' 'Runtime path points to another project.' >&2
    return 1
  fi
elif [ -e "$YAN_RUNTIME_LINK" ]; then
  printf '%s\n' 'Runtime path already exists and is not a project link.' >&2
  return 1
else
  ln -s "$YAN_MEETING_ROOT/.runtime" "$YAN_RUNTIME_LINK"
fi
# Detect the hardware even when a translated Python or shell starts the bot.
# The ARM guest has its own disk and Docker state. The old Intel disk is kept.
if /usr/bin/arch -arm64 /usr/bin/true 2>/dev/null; then
  export PATH="$YAN_MEETING_ROOT/.tools/arm64/bin:$PATH"
  # Lima resolves symlinks before checking its Unix socket path length.
  export COLIMA_HOME="$YAN_MEETING_ROOT/.c-arm"
  export DOCKER_CONFIG="$YAN_RUNTIME_LINK/docker-arm64"
  export YAN_COLIMA_ARCH="aarch64"
  export JOINLY_CONTAINER_PLATFORM="linux/arm64"
else
  export COLIMA_HOME="$YAN_MEETING_ROOT/.c"
  export DOCKER_CONFIG="$YAN_RUNTIME_LINK/docker"
  export YAN_COLIMA_ARCH="x86_64"
  export JOINLY_CONTAINER_PLATFORM="linux/amd64"
fi
export LIMA_HOME="$COLIMA_HOME/_lima"
export XDG_CACHE_HOME="$YAN_RUNTIME_LINK/cache"
export UV_CACHE_DIR="$YAN_RUNTIME_LINK/uv-cache"
export UV_PYTHON_INSTALL_DIR="$YAN_RUNTIME_LINK/python"
export UV_PYTHON_BIN_DIR="$YAN_MEETING_ROOT/.tools/bin"
export OLLAMA_MODELS="$YAN_RUNTIME_LINK/models"
export OLLAMA_HOST="127.0.0.1:11434"
export OLLAMA_NO_CLOUD=1
export OLLAMA_NUM_PARALLEL=1
export OLLAMA_MAX_LOADED_MODELS=1
export OLLAMA_CONTEXT_LENGTH=4096
export DOCKER_HOST="unix://$COLIMA_HOME/default/docker.sock"
YAN_CODEX_APP_BIN="/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
if [ -z "${JOINLY_CODEX_BIN:-}" ] && ! command -v codex >/dev/null 2>&1 && [ -x "$YAN_CODEX_APP_BIN" ]; then
  export JOINLY_CODEX_BIN="$YAN_CODEX_APP_BIN"
fi
# Colima falls back to its global default if COLIMA_HOME does not yet exist.
mkdir -p "$COLIMA_HOME" "$DOCKER_CONFIG/cli-plugins" "$XDG_CACHE_HOME"
for YAN_DOCKER_PLUGIN in docker-compose docker-buildx; do
  if [ -x "$YAN_MEETING_ROOT/.tools/bin/$YAN_DOCKER_PLUGIN" ]; then
    ln -sf "$YAN_MEETING_ROOT/.tools/bin/$YAN_DOCKER_PLUGIN" "$DOCKER_CONFIG/cli-plugins/$YAN_DOCKER_PLUGIN"
  fi
done
