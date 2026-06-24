#!/usr/bin/env bash
# Rebuild and restart the STABLE stack after applying a hotfix.
# Always run this from the main branch.
set -euo pipefail

BRANCH=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "unknown")
if [[ "$BRANCH" != "main" ]]; then
    echo "WARNING: current branch is '$BRANCH', not 'main'."
    read -rp "Rebuild stable from this branch? [y/N] " confirm
    [[ "$confirm" =~ ^[Yy]$ ]] || exit 1
fi

bash "$(dirname "${BASH_SOURCE[0]}")/start.sh"
