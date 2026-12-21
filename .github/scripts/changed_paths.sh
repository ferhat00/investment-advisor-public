#!/usr/bin/env bash
# Decide whether a workflow needs to run, from the files a PR touches.
#
# Usage:  EVENT=<github.event_name> BASE_REF=<pr base branch> [BASE_SHA=.. HEAD_SHA=..] \
#         changed_paths.sh '<ERE>'
# Writes  run=true|false  to $GITHUB_OUTPUT (and stdout when that is unset).
#
# Job-level filtering on purpose, not on.<event>.paths: a workflow skipped by `paths:` never
# reports its checks, so a required check would sit "pending" forever. A job skipped by `if:`
# counts as passing. Fails OPEN: anything other than a pull_request, or any git error, means
# "run it" -- and so does an EMPTY diff. A pull request with no changed files is not a thing; an
# empty range means the diff base was wrong (classically: the PR merged before this job started,
# so origin/<base>...HEAD collapsed to nothing and the limits gate skipped itself on #273/#274).
# BASE_SHA/HEAD_SHA are the immutable SHAs from the event payload and are preferred over the
# moving branch ref for the same reason. The caller must have checked out with fetch-depth: 0 on
# pull_request events.
set -uo pipefail

pattern="${1:?usage: changed_paths.sh <ERE>}"
out="${GITHUB_OUTPUT:-/dev/stdout}"

emit() { echo "run=$1" >> "$out"; echo "changed_paths: run=$1 ($2)"; exit 0; }

[ "${EVENT:-}" = "pull_request" ] || emit true "event is ${EVENT:-unset}, not pull_request"

if [ -n "${BASE_SHA:-}" ] && [ -n "${HEAD_SHA:-}" ] \
   && git cat-file -e "${BASE_SHA}^{commit}" 2>/dev/null \
   && git cat-file -e "${HEAD_SHA}^{commit}" 2>/dev/null; then
  range="${BASE_SHA}...${HEAD_SHA}"
else
  range="origin/${BASE_REF:?}...HEAD"
fi
files=$(git diff --name-only "$range") || emit true "git diff failed, failing open"
[ -n "$files" ] || emit true "0 changed files in $range, failing open"

if grep -Eq "$pattern" <<<"$files"; then
  emit true "matched: $(grep -E "$pattern" <<<"$files" | head -3 | tr '\n' ' ')"
fi
emit false "no matching paths among $(grep -c . <<<"$files") changed files"
