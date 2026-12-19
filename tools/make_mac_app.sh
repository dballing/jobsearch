#!/bin/bash
set -euo pipefail

# Builds ~/Applications/Jobsearch.app, which opens this repo's app in its own window.
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [ ! -d "$REPO_ROOT/.venv" ]; then
    echo "Error: .venv not found. Follow the setup instructions in README.md before running this script." >&2
    exit 1
fi

# No `cd`: a relative --dest means relative to where you typed it.
"$REPO_ROOT/.venv/bin/python3" "$REPO_ROOT/tools/make_mac_app.py" "$@"
