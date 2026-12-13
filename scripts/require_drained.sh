#!/usr/bin/env bash
# Accept a Compose command, including the exact project and overlay flags.
set -euo pipefail

if ! drained=$("$@" exec -T postgres psql -X -qAt -v ON_ERROR_STOP=1 \
  -U reposcope_migrator -d reposcope < "$(dirname "$0")/drained.sql") || [[ "$drained" != t ]]; then
  echo "Cannot verify zero queued or running jobs and runs. Refusing to proceed." >&2
  exit 1
fi
