#!/usr/bin/env bash
set -euo pipefail

# Runs RealWorld Hurl specs using native `hurl` when installed, or falls back
# cleanly to the official Docker image `ghcr.io/orange-opensource/hurl` pinned
# by release tag and multi-arch OCI index digest.
HURL_IMAGE="${HURL_IMAGE:-ghcr.io/orange-opensource/hurl:8.1.0@sha256:f8aed33658ba793ed53c5a5b2e57cadd9ec9322c8b56c550652c1f4cbaa241c5}"

if command -v hurl >/dev/null 2>&1; then
  exec hurl "$@"
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "error: neither 'hurl' nor 'docker' is available in PATH" >&2
  exit 127
fi

exec docker run --rm --network host -v "$PWD:/work" -w /work "$HURL_IMAGE" "$@"
