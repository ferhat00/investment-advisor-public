#!/bin/sh
# Run the full test battery (POSIX). Pass --offline to skip the two live spot-checks.
# tests/run_all.py finds the test files; tools/py picks the repo .venv (or the main checkout's
# from a worktree), else python3 on PATH.
here="$(cd "$(dirname "$0")" && pwd)"
exec sh "$here/../tools/py" "$here/run_all.py" "$@"
