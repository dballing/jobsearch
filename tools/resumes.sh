#!/bin/bash
set -euo pipefail

# This wrapper lives in tools/, but everything it touches (.venv, config.toml, jobs.db) is
# keyed to the REPO ROOT, so resolve that — one level up — rather than the script's own dir.
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Unlike the other wrappers, this one takes a FILE argument — and the `cd` below would
# silently re-resolve a relative one against the repo root instead of against wherever you
# typed it, which reads as "that file isn't there" for a file plainly in front of you. Hand
# the original directory through so the tool can anchor a relative path to it.
JOBSEARCH_CWD="$PWD"
export JOBSEARCH_CWD
cd "$REPO_ROOT"

if [ ! -d .venv ]; then
    echo "Error: .venv not found. Follow the setup instructions in README.md before running this script." >&2
    exit 1
fi

# The modules these tools import (config, viability, ai_config…) live in lib/, and running
# a script in tools/ puts tools/ on sys.path, not lib/ — so point Python at it.
export PYTHONPATH="$REPO_ROOT/lib${PYTHONPATH:+:$PYTHONPATH}"

source .venv/bin/activate

python3 tools/resumes.py "$@"
