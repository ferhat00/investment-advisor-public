"""Publish a sanitized public snapshot of this (private) repo.

Copies every git-tracked file EXCEPT the exclude list below into a scratch
git repo and pushes it as a single fresh commit — the public repo's history
is a rolling snapshot, not a mirror of private commit history.

Excluded from the public copy:
  theses/            real thesis outputs (NAV, positions, trade fills) —
                     except theses/NVDA-smoketest/, a synthetic fixture the
                     test suite needs and that carries no real data.
  DECISION_LOG.md    running log of real decisions/trades/NAV (frozen legacy archive).
  portfolio_data/    the account's own trades, NAV, holdings and performance reviews.
  output/, tmp/      root scratch output, incl. thesis PDFs rendered from theses/.
  .kilo/plans/       Kilo Code run plans, which quote positions, cost and % of NAV.
  decisions/         per-entry decision files (DEC-YYYYMMDD-HHMMSS.md) -- the same
                     real decisions/trades/NAV as DECISION_LOG.md.
  tabular data       every .csv/.tsv/.xls/.xlsx/.parquet outside TABULAR_ALLOWLIST (synthetic
                     or public-market test fixtures). A CSV added anywhere else never goes out,
                     and the sync aborts if one is staged. The staged tree also gets a
                     .gitignore that ignores tabular files and portfolio_data/.

Usage:
  python3 scripts/sync_public.py --remote <public-repo-git-url> [--branch main] [--push]

Without --push this is a dry run: it reports what would be copied/excluded
and leaves the staged tree on disk for inspection, without touching the
remote.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

EXCLUDE_PREFIXES = ("theses/", "decisions/", "portfolio_data/",
                    # Root scratch folders: rendered thesis PDFs and one-off downloads, built from the
                    # private theses/. The private .gitignore also lists them, but the mirror must not
                    # depend on that.
                    "output/", "tmp/",
                    # Kilo Code run plans: they quote held positions, average cost and % of NAV.
                    ".kilo/plans/",
                    # Measurement ledgers derived from private decisions and broker fills.
                    "audits/adherence-", "audits/seat_value-", "audits/book_attribution-", "audits/holdings_review-", "audits/fill_tags-")
EXCLUDE_FILES = {"DECISION_LOG.md",
                 # Working tickets that name held lines and quote the private adherence ledger.
                 "ENHANCEMENT_GAPS_TICKETS_2026-11-16.md",
                 # References theses/ paths that are stripped from the mirror,
                 # and names the X_* secrets. No values leak, but a live
                 # publishing workflow has no business in the public copy.
                 ".github/workflows/post-thesis-to-x.yml",
                 # Monthly scorecard of the private decisions and runs, which the mirror does not carry:
                 # there it would only post empty reports.
                 ".github/workflows/scorecard.yml",
                 # The owner's name and email, which the scans below look for.
                 "config/private_strings.json"}
KEEP_UNDER_EXCLUDED_PREFIX = ("theses/NVDA-smoketest/",)

# Tabular files are the shape account data takes (trades, NAV, positions, statistics). None goes
# out unless it sits under one of these folders of synthetic or public-market fixtures.
TABULAR_EXT = (".csv", ".tsv", ".xls", ".xlsx", ".parquet")
TABULAR_ALLOWLIST = ("tests/fixtures/portfolio_perf/", "tests/fixtures/edgar/", "theses/NVDA-smoketest/")

# Written into the public snapshot so the mirror ignores tabular data as well.
PUBLIC_GITIGNORE = """
# Added by scripts/sync_public.py: no account data or tabular files in the public mirror.
portfolio_data/
*.csv
*.tsv
*.xls
*.xlsx
*.parquet
!tests/fixtures/**
!theses/NVDA-smoketest/**
"""

# Safety net: if these ever show up in the staged tree, something regressed
# upstream of this script (e.g. a name/email reference was reintroduced). The strings live in
# config/private_strings.json, which is excluded from the mirror, so no published file spells them out.
PRIVATE_STRINGS_FILE = os.path.join(ROOT, "config", "private_strings.json")


def _load_forbidden():
    try:
        with open(PRIVATE_STRINGS_FILE, encoding="utf-8") as f:
            return tuple(s for s in json.load(f)["forbidden_strings"] if s)
    except (OSError, ValueError, KeyError, TypeError):
        return ()


FORBIDDEN_STRINGS = _load_forbidden()

# Second net for account data: a CSV with these columns is a copy of a portfolio_data/ file, wherever it
# sits. The synthetic fixtures are the only exception.
ACCOUNT_COLUMNS = ({"trade_id", "net_amount"}, {"nav_gbp"}, {"value_gbp", "weight"}, {"nav_last_gbp"},
                   {"as_of", "metric", "value"})
SYNTHETIC_PREFIX = "tests/fixtures/portfolio_perf/"


def tracked_files():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                          text=True, check=True).stdout
    return [line for line in out.splitlines() if line]


def is_blocked_tabular(path):
    return path.lower().endswith(TABULAR_EXT) and not path.startswith(TABULAR_ALLOWLIST)


def is_excluded(path):
    if is_blocked_tabular(path):
        return True
    if path in EXCLUDE_FILES:
        return True
    for prefix in EXCLUDE_PREFIXES:
        if path.startswith(prefix):
            if any(path.startswith(keep) for keep in KEEP_UNDER_EXCLUDED_PREFIX):
                return False
            return True
    return False


def scan_forbidden(staging, included):
    hits = []
    for rel in included:
        full = os.path.join(staging, rel)
        try:
            with open(full, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except (UnicodeDecodeError, IsADirectoryError):
            continue
        for needle in FORBIDDEN_STRINGS:
            if needle in text:
                hits.append((rel, needle))
    return hits


def scan_account_data(staging, included):
    """Staged paths that carry account history: anything under portfolio_data/, or a CSV with its columns."""
    hits = []
    for rel in included:
        if rel.startswith("portfolio_data/"):
            hits.append(rel)
        elif rel.lower().endswith((".csv", ".tsv", ".txt")) and not rel.startswith(SYNTHETIC_PREFIX):
            with open(os.path.join(staging, rel), encoding="utf-8-sig", errors="ignore") as f:
                cols = {c.strip().strip('"') for c in f.readline().replace("\t", ",").split(",")}
            if any(need <= cols for need in ACCOUNT_COLUMNS):
                hits.append(rel)
    return hits


def scan_tabular(included):
    """Staged tabular files outside the allowlist: a regression in is_excluded."""
    return [rel for rel in included if is_blocked_tabular(rel)]


def stage(files):
    staging = tempfile.mkdtemp(prefix="invadv-public-sync-")
    for rel in files:
        src = os.path.join(ROOT, rel)
        dst = os.path.join(staging, rel)
        os.makedirs(os.path.dirname(dst) or staging, exist_ok=True)
        shutil.copy2(src, dst)
    # Appends to the staged copy only; the private repo's .gitignore is never touched.
    with open(os.path.join(staging, ".gitignore"), "a", encoding="utf-8") as f:
        f.write(PUBLIC_GITIGNORE)
    return staging


def push(staging, remote, branch):
    def run(*args):
        subprocess.run(["git", *args], cwd=staging, check=True)

    run("init", "-q")
    run("checkout", "-q", "-b", branch)
    run("add", "-A")
    run("-c", "user.name=investment-advisor-sync",
        "-c", "user.email=noreply@example.com",
        "commit", "-q", "-m", "Public snapshot sync")
    run("remote", "add", "origin", remote)
    run("push", "--force", "origin", f"{branch}:{branch}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--remote", help="Public repo git URL (required with --push)")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--push", action="store_true",
                     help="Actually commit + force-push. Omit for a dry run.")
    args = ap.parse_args()

    if args.push and not args.remote:
        ap.error("--push requires --remote")

    if not FORBIDDEN_STRINGS:
        # Fail closed: without the list the name/email scan would pass everything.
        print(f"ABORT: no forbidden strings loaded from {PRIVATE_STRINGS_FILE}.")
        sys.exit(1)

    all_files = tracked_files()
    included = [f for f in all_files if not is_excluded(f)]
    excluded = [f for f in all_files if is_excluded(f)]

    hits = scan_tabular(included)
    if hits:
        print("ABORT: tabular files outside the fixture allowlist would be published:")
        for rel in hits:
            print(f"  {rel}")
        sys.exit(1)

    staging = stage(included)

    hits = scan_forbidden(staging, included)
    if hits:
        print("ABORT: forbidden strings found in staged files that would be published:")
        for rel, needle in hits:
            print(f"  {rel}: contains {needle!r}")
        shutil.rmtree(staging, ignore_errors=True)
        sys.exit(1)

    hits = scan_account_data(staging, included)
    if hits:
        print("ABORT: account data found in staged files that would be published:")
        for rel in hits:
            print(f"  {rel}")
        shutil.rmtree(staging, ignore_errors=True)
        sys.exit(1)

    print(f"{len(included)} files staged, {len(excluded)} excluded.")
    print(f"Staged tree: {staging}")

    if not args.push:
        print("Dry run (pass --push --remote <url> to publish). Staged tree left on disk for inspection.")
        return

    push(staging, args.remote, args.branch)
    shutil.rmtree(staging, ignore_errors=True)
    print(f"Pushed fresh snapshot to {args.remote} ({args.branch}).")


if __name__ == "__main__":
    main()
