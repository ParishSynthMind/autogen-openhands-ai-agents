#!/usr/bin/env bash
# Install OpenClaw into a sandbox folder inside this repo (no sudo, nothing global).
# HOME is pointed at the sandbox while it runs, so npm caches and OpenClaw state stay out of your real home.
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION="${OPENCLAW_VERSION:-2026.10.10}"
SANDBOX="${AGENTFW_OPENCLAW_SANDBOX:-$PWD/.openclaw-sandbox}"
mkdir -p "$SANDBOX/home" "$SANDBOX/pkg"
node --version
HOME="$SANDBOX/home" npm install --prefix "$SANDBOX/pkg" "openclaw@$VERSION" --no-fund --no-audit
HOME="$SANDBOX/home" DO_NOT_TRACK=1 "$SANDBOX/pkg/node_modules/.bin/openclaw" --version
echo "OpenClaw installed in $SANDBOX"
