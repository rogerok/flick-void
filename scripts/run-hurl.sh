#!/usr/bin/env bash
set -euo pipefail

# Runs RealWorld Hurl specs using native `hurl` when installed, or falls back
# cleanly to the official Docker image `ghcr.io/orange-opensource/hurl`.
if command -v hurl >/dev/null 2>&1; then
  exec hurl "$@"
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "error: neither 'hurl' nor 'docker' is available in PATH" >&2
  exit 127
fi

exec docker run --rm --network host -v "$PWD:/work" -w /work ghcr.io/orange-opensource/hurl:latest "$@"
