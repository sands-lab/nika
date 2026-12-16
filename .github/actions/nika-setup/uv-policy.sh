#!/usr/bin/env bash
set -euo pipefail

if [[ -f uv.lock ]]; then
  echo "UV_LOCKED=true" >> "$GITHUB_ENV"
elif git rev-parse --verify HEAD >/dev/null 2>&1; then
  echo "UV_EXCLUDE_NEWER=$(git show -s --format=%cI HEAD)" >> "$GITHUB_ENV"
fi
