#!/usr/bin/env bash
set -euo pipefail

if [[ -f uv.lock ]]; then
  echo "UV_LOCKED=true" >> "$GITHUB_ENV"
elif git rev-parse --verify HEAD >/dev/null 2>&1; then
  parents=$(git cat-file -p HEAD 2>/dev/null | awk '/^parent / {print $2}; /^$/ {exit}')
  set -- $parents
  if (( $# > 1 )); then
    for p in "$@"; do
      if ! git cat-file -e "${p}^{commit}" 2>/dev/null; then
        git fetch -q --no-tags --depth=1 origin "$p" 2>/dev/null || true
      fi
    done
  fi
  best_epoch=-1
  cutoff=""
  for rev in HEAD "$@"; do
    if ts=$(git show -s --format='%ct %cI' "$rev" 2>/dev/null); then
      epoch=${ts%% *}
      iso=${ts#* }
      if [[ "$epoch" =~ ^[0-9]+$ ]] && (( epoch > best_epoch )); then
        best_epoch=$epoch
        cutoff=$iso
      fi
    fi
  done
  if [[ -n "$cutoff" ]]; then
    echo "UV_EXCLUDE_NEWER=$cutoff" >> "$GITHUB_ENV"
  fi
fi
