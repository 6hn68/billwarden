#!/usr/bin/env bash
# Fresh-clone rehearsal for Billwarden.
# Clones the repo to /tmp, follows README.md only, times the whole thing,
# and reports every point of friction. Never run against the live repo dir.
#
# Usage: bash scripts/fresh_clone_check.sh [repo-url]
# Defaults to the public repo; pass a local path to rehearse an unpushed branch.
set -u

REPO_URL="${1:-https://github.com/6hn68/billwarden.git}"
CLONE_DIR="/tmp/billwarden-fresh-clone"
START="$(date +%s)"

echo "== fresh-clone check =="
echo "repo: $REPO_URL"
echo "dir:  $CLONE_DIR"

rm -rf "$CLONE_DIR"
if ! git clone "$REPO_URL" "$CLONE_DIR" 2>&1; then
  echo "FRICTION: git clone failed"
  exit 1
fi
cd "$CLONE_DIR" || exit 1

echo "== step 1: python version =="
python3 --version || { echo "FRICTION: python3 missing"; exit 1; }

echo "== step 2: pip install -r requirements.txt =="
# requirements.txt is empty (stdlib only): skip the install entirely.
# A bare `pip install` fails on PEP 668 systems (Debian/Ubuntu) even for
# an empty file, so only install when the file has real entries.
if grep -q -v -e '^\s*#' -e '^\s*$$' requirements.txt; then
  if ! python3 -m pip install --user -r requirements.txt 2>&1 \
      && ! python3 -m pip install --user --break-system-packages \
          -r requirements.txt 2>&1; then
    echo "FRICTION: pip install failed"
    exit 1
  fi
else
  echo "(requirements.txt is empty — nothing to install)"
fi

echo "== step 3: make demo (timed) =="
DEMO_START="$(date +%s)"
if ! make demo 2>&1; then
  echo "FRICTION: make demo failed"
  exit 1
fi
DEMO_END="$(date +%s)"
echo "make demo took $((DEMO_END - DEMO_START))s"

echo "== step 4: traces produced? =="
if ! ls traces/*/trace.jsonl >/dev/null 2>&1; then
  echo "FRICTION: no trace.jsonl under traces/"
  exit 1
fi
TRACE="$(ls traces/*/trace.jsonl | head -1)"
echo "trace: $TRACE"

echo "== step 5: verify-trace =="
if ! PYTHONPATH=src python3 -m billwarden verify-trace "$TRACE" 2>&1; then
  echo "FRICTION: verify-trace failed"
  exit 1
fi

END="$(date +%s)"
echo "== OK: fresh clone to verified trace in $((END - START))s (target: under 15 min) =="
