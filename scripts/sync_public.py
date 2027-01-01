"""Publish a sanitized public snapshot of this (private) repo.

Copies the git-tracked files that PUBLIC_PATHS names into a scratch git repo and
pushes them as a single fresh commit — the public repo's history is a rolling
snapshot, not a mirror of private commit history.

Private by default: a file that no PUBLIC_PATHS entry matches never goes out, so a
new folder or file stays private until someone lists it here. The run prints new
unlisted files that sit next to published ones, in case one was meant to be public.
Never list theses/ (except the synthetic theses/NVDA-smoketest/ fixture), decisions/,
DECISION_LOG.md, portfolio_data/, .kilo/plans/, output/, tmp/ or audits/.

Two listed files name private things this repo needs, so stage() writes a public version
of each (PUBLIC_VERSIONS): config/taxonomy.json without the whitelisted holdings, and
.gitleaksignore without the entries for unpublished files.

Second nets, applied to whatever the list lets through:
  tabular data       every .csv/.tsv/.xls/.xlsx/.parquet outside TABULAR_ALLOWLIST (synthetic
                     or public-market test fixtures) stays private, and the sync aborts if one
                     is staged. The staged tree also gets a .gitignore that ignores tabular
                     files and portfolio_data/.
  forbidden strings  the owner's name and email (config/private_strings.json) abort the sync.
  account columns    a CSV with the columns of a portfolio_data/ file aborts the sync.
  real fills         a fill copied from portfolio_data/trades.csv into any published file, such as
                     a test, aborts the sync.
  real values        a copied NAV or holding quantity from portfolio_data/ also aborts the sync.

The fill, NAV and holding scans require readable saved account history.

Usage:
  python3 scripts/sync_public.py --remote https://github.com/owner/repo.git [--branch main] --push

A push reads MIRROR_TOKEN from the environment. Without --push this is a dry run:
it reports what would be copied/excluded and leaves the staged tree on disk for
inspection, without needing a token or touching the remote.
"""
import argparse
import base64
import collections
import csv
import fnmatch
import functools
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from decimal import Decimal, DecimalException

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
MIRROR_REMOTE = re.compile(r"https://github\.com/[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+\.git")

# The allow list. "dir/" publishes everything below it; otherwise a glob in which `*` does not
# cross a "/". Folders of code and personas are globs, so a new tool or seat is published with
# the rest; folders that also hold private or generated records list each file.
PUBLIC_PATHS = (
    # root
    ".env.example", ".gitattributes", ".gitignore", ".gitleaksignore", "AGENTS.md", "ORCHESTRATOR.md", "README.md",
    "LJPY_MODEL_COMPARISON_ARTICLE_2026-08-02.md", "TOKEN_EFFICIENCY_MEMO_2026-08-11.md",
    "requirements.txt", "requirements-dev.txt", "requirements-openbb.txt", "requirements.lock", "ruff.toml",
    # code, personas, tests
    "agents/*.md", "agents/*/*.md",
    "tools/py", "tools/*.py", "tools/*.js", "tools/*.html",
    "scripts/*.py", "scripts/*.sh", "scripts/*.plist", "scripts/hooks/*.py",
    "tests/*.py", "tests/*.js", "tests/*.sh", "tests/*.ps1",
    "tests/fixtures/portfolio_perf/", "tests/fixtures/edgar/", "theses/NVDA-smoketest/",
    # Public market data only (Yahoo chart answers, SEC XBRL company facts), listed file by file so a new one
    # stays private until someone has checked it.
    "tests/fixtures/yahoo_chart/README.md",
    *(f"tests/fixtures/yahoo_chart/{n}_2024-06_1d.json" for n in ("AIR.NZ", "NVDA", "VOD.L")),
    *(f"tests/fixtures/companyfacts/{n}.json" for n in (
        "AAPL_2014_2015", "ABT_2013_shares", "BRK_2010_2012_shares", "BTI_20F_2019_2020_shares", "COP_2015_2016_shares",
        "CRM_2011_shares", "CVX_2022_shares", "GE_2018_2020", "GOOGL_2022_shares", "HON_2025_2026_shares",
        "KO_2023_2024Q1", "MA_2018_2019", "MCD_2024_2025_shares", "RELX_20F_shares", "RIO_20F_shares", "SHEL_20F_debt",
        "ULVR_20F_shares", "VOD_20F_2019_2022", "XOM_holding_2026", "XOM_old_2011_2013")),
    # host set-up
    ".claude/settings.json", ".claude/agents/*.md", ".claude/skills/portfolio-performance/SKILL.md",
    ".codex/environments/environment.toml", ".kilo/agents/*.md",
    # CI
    ".github/dependabot.yml", ".github/rulesets/main.json", ".github/scripts/changed_paths.sh",
    ".github/workflows/ci.yml", ".github/workflows/limits-gate.yml", ".github/workflows/live-smoke.yml",
    ".github/workflows/merge-audit.yml", ".github/workflows/pip-audit.yml",
    ".github/workflows/publish-public-mirror.yml", ".github/workflows/secret-scan.yml", ".github/workflows/watch.yml",
    # config the tools and tests read
    "config/costs.json", "config/data_defects.json", "config/decision.example.json", "config/digest_spec.json", "config/entities.json",
    "config/failure_modes.json", "config/ibkr_allowlist.json", "config/models.json", "config/peers.json",
    "config/policy.json", "config/roster.json", "config/sec_filers.json", "config/taxonomy.json", "config/uk_identifiers.json",
    "config/universe.json", "config/spawn_templates/*.md",
)

# Private on purpose although it sits beside published files. This never decides what is published:
# it only keeps the "not on the list" report down to files nobody has looked at yet.
KNOWN_PRIVATE = (
    "DECISION_LOG.md", "ENHANCEMENT_GAPS_TICKETS_2026-11-16.md", "theses/", "decisions/", ".kilo/plans/",
    # Records of the private runs, decisions and fills. A noise audit quotes run folder names and seat verdicts.
    "audits/", "config/decision_check_exempt.json",
    # Workflows that write, publish or score private runs.
    ".github/workflows/finish-run.yml", ".github/workflows/post-thesis-to-x.yml", ".github/workflows/scorecard.yml",
    # The owner's name and email, which the scans below look for.
    "config/private_strings.json",
)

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

# Third net for account data: a fill copied out of the trade history. A fill is five facts: day, symbol,
# side, size and price. Four of them on one line are a copy even when the fifth was changed; three are not
# enough, because a run date, a held ticker and its market price often share a line. A record spread over
# several lines collects unrelated numbers, so there all five must agree.
TRADES_FILE = os.path.join(ROOT, "portfolio_data", "trades.csv")
RECORD_LINES = 12
SIDES = {"BUY": "BUY", "BOT": "BUY", "BOUGHT": "BUY", "SELL": "SELL", "SLD": "SELL", "SOLD": "SELL"}
AMOUNT_COLUMNS = ("size", "price", "unit_price", "net_amount", "commission", "transfer_tax", "realized_pnl",
                  "net_gbp", "commission_gbp", "realized_pnl_gbp")
# An amount this long identifies its fill alone. At six digits real fills already share prices with the
# published market closes.
EXACT_DIGITS = 7
_DAY = re.compile(r"(?<!\d)(20\d\d)(?:([-/]|, ?)(\d{1,2})\2(\d{1,2})|(\d\d)(\d\d))(?!\d)")
_NUMBER = re.compile(r"(?<![\w.])\d+(?:[,_]\d+)*(?:\.\d+)?(?!\w)")
_DIGIT = re.compile(r"\d")
_WORD = re.compile(r"[A-Za-z0-9.]+")
_HYPHENATED = re.compile(r"[A-Za-z0-9]+-[A-Za-z0-9.]+")

Fill = collections.namedtuple("Fill", "day names side sizes prices")
History = collections.namedtuple("History", "fills by_day by_name ids amounts")

# Exact decimal equality preserves signed quantities and does not conflate prices that differ by a digit.
_VALUE = r"[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d(?:_?\d)*)(?:\.\d(?:_?\d)*)?|\.\d(?:_?\d)*)(?:[eE][+-]?\d{1,3})?(?!\w|\.\d)"
_VALUE_START = r"(?<![\w.+\-])"
_ACCOUNT_NUMBER = re.compile(rf"{_VALUE_START}({_VALUE})")
_NAV_NUMBER = re.compile(
    rf"\b(?:nav(?:_(?:last_)?gbp)?|net[ _]asset[ _]value)[\"']?(?:\s+(?:was|is|of)\b|\s*[:=])?"
    rf"\s*(?:GBP\s*|£\s*)?[\"'`]?({_VALUE})", re.I)
_QUANTITY_LABEL = re.compile(
    rf"\b(?:qty|quantity|shares?|units?|(?:position|holding)[_ ]size)[\"']?\s*[:=]\s*[\"']?({_VALUE})", re.I)
_QUANTITY_UNIT = re.compile(rf"{_VALUE_START}({_VALUE})\s+(?:shares?|units?)\b", re.I)
_TICKER = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9._-]*\b")
_TICKER_FIELD = r"\b(?:ticker|symbol|yahoo)[\"']?\s*[:=]\s*[\"']?([A-Z0-9][A-Z0-9._-]*)"
_INLINE_TICKER = re.compile(_TICKER_FIELD, re.I)
_ADJACENT_TICKER = re.compile(rf"{_TICKER_FIELD}[\"']?\s*,?\s*$", re.I)

AccountValues = collections.namedtuple("AccountValues", "nav quantities distinctive_nav distinctive_quantities")


def tracked_files():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                          text=True, check=True).stdout
    return [line for line in out.splitlines() if line]


def is_blocked_tabular(path):
    return path.lower().endswith(TABULAR_EXT) and not path.startswith(TABULAR_ALLOWLIST)


def _matches(path, entries):
    for e in entries:
        if e.endswith("/"):
            if path.startswith(e):
                return True
        elif path.count("/") == e.count("/") and all(
                fnmatch.fnmatchcase(p, g) for p, g in zip(path.split("/"), e.split("/"), strict=True)):
            return True
    return False


def is_excluded(path):
    """True unless PUBLIC_PATHS lists the path (and it is not tabular data outside the fixtures)."""
    return is_blocked_tabular(path) or not _matches(path, PUBLIC_PATHS)


def unlisted_neighbours(files):
    """Files kept private only because nobody has listed them, in a folder that publishes others."""
    public_tops = {f.split("/")[0] for f in files if "/" in f and not is_excluded(f)}
    return [f for f in files if is_excluded(f) and not _matches(f, KNOWN_PRIVATE)
            and ("/" not in f or f.split("/")[0] in public_tops)]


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


def _digits(number):
    return len(Decimal(str(number)).normalize().as_tuple().digits)


def load_history(path=None):
    """The trade history as scan_fills compares it, or None when there are no fills to read."""
    try:
        with open(path or TRADES_FILE, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        rows = []
    if not rows:
        return None
    ids = {r[c] for r in rows for c in ("trade_id", "order_id")} - {""}
    amounts = {abs(float(r[c])) for r in rows for c in AMOUNT_COLUMNS if r[c] and _digits(r[c]) >= EXACT_DIGITS}
    groups = collections.defaultdict(list)
    for r in rows:
        groups[r["trade_time"][:10], r["symbol"], r["side"]].append(r)
    fills, by_day, by_name = [], collections.defaultdict(set), collections.defaultdict(set)
    for (day, symbol, side), rs in groups.items():
        # A sale filled in parts is quoted by its total as often as by its parts.
        orders = collections.defaultdict(float)
        for r in rs:
            orders[r["order_id"]] += float(r["size"])
        sizes = {round(x, 8) for x in (*(float(r["size"]) for r in rs), *orders.values(), sum(orders.values()))}
        names = {symbol.strip("."), rs[0]["yahoo"]} - {""}
        if rs[0]["sec_type"] == "CASH":
            # The broker sweeps currency many times a day in sizes of a few units, which any test may use.
            sizes = {x for x in sizes if x >= 100 or _digits(x) >= 3}
            names.add(symbol.replace(".", ""))
        prices = {float(r[c]) for r in rs for c in ("price", "unit_price") if r[c]}
        by_day[day].add(len(fills))
        for name in names:
            by_name[name].add(len(fills))
        fills.append(Fill(day, names, side, sizes, prices))
    return History(fills, by_day, by_name, ids, amounts)


@functools.lru_cache(maxsize=4096)
def _facts(line):
    """(days, words, sides, numbers) of a line; a number is (value, decimals, digits) as it was written."""
    days = set()

    def take_day(m):
        month, day = int(m[3] or m[5]), int(m[4] or m[6])
        if not (1 <= month <= 12 and 1 <= day <= 31):
            return m[0]
        days.add(f"{m[1]}-{month:02d}-{day:02d}")
        return " "

    rest = _DAY.sub(take_day, line)
    words = {w.strip(".") for w in _WORD.findall(line) + _HYPHENATED.findall(line)}
    sides = {SIDES[w.upper()] for w in words if w.upper() in SIDES}
    words |= {w.split(".")[0] for w in words}
    numbers = set()
    for text in _NUMBER.findall(rest):
        # "20,150" is one number in prose and two in a CSV row.
        for t in {re.sub("[,_]", "", text), *text.split(",")}:
            t = t.replace("_", "")
            numbers.add((float(t), len(t.partition(".")[2]), len(t.replace(".", "").lstrip("0"))))
    return days, words, sides, numbers


def _is_copy(facts, history, need):
    days, words, sides, numbers = facts
    near = set().union(*(history.by_day[d] for d in days if d in history.by_day),
                       *(history.by_name[w] for w in words if w in history.by_name))
    for f in (history.fills[i] for i in near):
        named = (f.day in days) + bool(f.names & words) + (f.side in sides)
        if named + 2 < need:
            continue
        size = any(round(v, 8) in f.sizes for v, _, _ in numbers)
        price = any(v in f.prices or n >= 3 and any(round(p, d) == v for p in f.prices) for v, d, n in numbers)
        if named + size + price >= need:
            return True
    return False


def scan_fills(staging, included, history):
    """(path, line, reason) for each fill of the trade history found in a staged file. The reason never
    quotes the fill, because the output ends up in a CI log."""
    hits = []
    for rel in included:
        with open(os.path.join(staging, rel), encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
        for i, line in enumerate(lines):
            if not _DIGIT.search(line):
                continue
            facts = days, words, _, numbers = _facts(line)
            if words & history.ids:
                hits.append((rel, i + 1, "a fill's trade or order id"))
            elif any(v in history.amounts for v, _, _ in numbers):
                hits.append((rel, i + 1, "a fill's exact amount"))
            elif _is_copy(facts, history, 4):
                hits.append((rel, i + 1, "four or more of a fill's day, symbol, side, size and price"))
            elif days & history.by_day.keys():
                record = map(_facts, lines[max(0, i - RECORD_LINES):i + RECORD_LINES + 1])
                if _is_copy([set().union(*x) for x in zip(*record, strict=True)], history, 5):
                    hits.append((rel, i + 1, f"a fill's day, symbol, side, size and price within {RECORD_LINES} lines"))
    return hits


def _account_rows(directory, name, columns):
    with open(os.path.join(directory, name), encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, strict=True)
        if not set(columns) <= set(reader.fieldnames or ()):
            raise ValueError("Missing account columns")
        rows = list(reader)
    if not rows or any(None in row or any(row[c] is None for c in columns) for row in rows):
        raise ValueError("Empty or incomplete account history")
    return rows


def _decimal(text):
    number = Decimal(text.replace(",", "").replace("_", ""))
    if not number.is_finite():
        raise ValueError("Non-finite account value")
    return number


def load_account_values(directory):
    """Load the saved reference values; callers must fail closed on unreadable or invalid history."""
    nav = {_decimal(row["nav_gbp"]) for row in _account_rows(directory, "nav.csv", ("nav_gbp",))}
    quantities = collections.defaultdict(set)
    for row in _account_rows(directory, "positions.csv", ("symbol", "yahoo", "qty")):
        if not row["symbol"].strip():
            raise ValueError("Missing holding symbol")
        if row["symbol"].strip().upper() == "CASH":
            continue
        qty = _decimal(row["qty"])
        if qty:
            for name in (row["symbol"], row["yahoo"]):
                if name.strip(" ."):
                    quantities[name.strip(" .").upper()].add(qty)
    distinctive_nav = {value for value in nav if _digits(value) >= EXACT_DIGITS}
    distinctive_quantities = {value for sizes in quantities.values() for value in sizes if _digits(value) >= EXACT_DIGITS}
    return AccountValues(nav, quantities, distinctive_nav, distinctive_quantities)


def scan_account_values(staging, included, values):
    """Return the file, numeric line and kind of each match, never the matched text."""
    hits = []
    for rel in included:
        with open(os.path.join(staging, rel), encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
        for i, line in enumerate(lines):
            if not _DIGIT.search(line):
                continue
            bare = {_decimal(n) for n in _ACCOUNT_NUMBER.findall(line)}
            if bare & values.distinctive_nav or any(_decimal(n) in values.nav for n in _NAV_NUMBER.findall(line)):
                hits.append((rel, i + 1, "copied NAV"))
            labelled = _QUANTITY_LABEL.findall(line)
            sizes = {_decimal(n) for n in labelled + _QUANTITY_UNIT.findall(line)}
            # Arbitrary small numbers repeat in tests and at market prices; look for a quantity paired with its ticker.
            names = {name for name in _TICKER.findall(line) if name == name.upper()} if sizes else set()
            if labelled:
                inline = _INLINE_TICKER.findall(line)
                if inline:
                    names = {name.upper() for name in inline}
                else:
                    for adjacent in lines[max(0, i - 1):i] + lines[i + 1:i + 2]:
                        names.update(name.upper() for name in _ADJACENT_TICKER.findall(adjacent))
            if bare & values.distinctive_quantities or any(sizes & values.quantities.get(name, set()) for name in names):
                hits.append((rel, i + 1, "copied holding quantity"))
    return hits


def scan_tabular(included):
    """Staged tabular files outside the allowlist: a second check on is_excluded."""
    return [rel for rel in included if is_blocked_tabular(rel)]


def public_taxonomy(text, _files):
    """config/taxonomy.json without `unclassified_ok`, which spells out holdings as the broker describes them."""
    return json.dumps({**json.loads(text), "unclassified_ok": [], "unclassified_ok_reasons": {}},
                      indent=2, ensure_ascii=False) + "\n"


def public_gitleaksignore(text, files):
    """The file:rule:line entries of published files. An entry with a commit in front can never match in the
    snapshot, which has its own history."""
    kept = [line for line in text.splitlines() if line.count(":") == 2 and line.split(":")[0] in files]
    return "\n".join(["# Reviewed gitleaks false positives (file:rule:line).", *kept]) + "\n"


PUBLIC_VERSIONS = {"config/taxonomy.json": public_taxonomy, ".gitleaksignore": public_gitleaksignore}


def stage(files):
    staging = tempfile.mkdtemp(prefix="invadv-public-sync-")
    for rel in files:
        src = os.path.join(ROOT, rel)
        dst = os.path.join(staging, rel)
        os.makedirs(os.path.dirname(dst) or staging, exist_ok=True)
        if rel in PUBLIC_VERSIONS:
            with open(src, encoding="utf-8") as f:
                text = PUBLIC_VERSIONS[rel](f.read(), files)
            with open(dst, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        else:
            shutil.copy2(src, dst)
    # Appends to the staged copy only; the private repo's .gitignore is never touched.
    with open(os.path.join(staging, ".gitignore"), "a", encoding="utf-8") as f:
        f.write(PUBLIC_GITIGNORE)
    return staging


def remove_push_staging(staging):
    def retry_readonly(remove, path, error):
        if not isinstance(error[1], PermissionError):
            raise error[1]
        # Git marks its objects read-only, which prevents unlink on Windows.
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        remove(path)

    shutil.rmtree(staging, onerror=retry_readonly)


def push(staging, remote, branch, token):
    # On a shared runner, inherited Git config can enable helpers, rewrite URLs or trace credentials.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "SSH_ASKPASS"}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

    def run(*args):
        subprocess.run(["git", *args], cwd=staging, env=env, check=True)

    run("init", "-q", "--template=")
    run("checkout", "-q", "-b", branch)
    run("add", "-A")
    run("-c", "user.name=investment-advisor-sync",
        "-c", "user.email=noreply@example.com",
        "commit", "-q", "-m", "Public snapshot sync")

    # --config-env reads the header from the child environment, not argv or .git/config.
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    subprocess.run(
        ["git", "-c", "credential.helper=", "-c", "credential.interactive=false", "-c", "http.followRedirects=false",
         f"--config-env=http.{remote}.extraHeader=MIRROR_AUTH_HEADER", "push", "--force", "--", remote, f"{branch}:{branch}"],
        cwd=staging, env={**env, "MIRROR_AUTH_HEADER": f"Authorization: Basic {auth}"}, check=True,
        # Remote error text is untrusted and may reflect the authorization header.
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--remote", help="GitHub HTTPS URL without credentials (required with --push)")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--push", action="store_true",
                     help="Actually commit + force-push. Omit for a dry run.")
    args = ap.parse_args()

    token = os.environ.pop("MIRROR_TOKEN", "")
    if args.push:
        if not MIRROR_REMOTE.fullmatch(args.remote or ""):
            ap.error("--push requires a URL of the form https://github.com/owner/repo.git without credentials")
        if not token:
            ap.error("--push requires MIRROR_TOKEN in the environment")

    if not FORBIDDEN_STRINGS:
        # Fail closed: without the list the name/email scan would pass everything.
        print(f"ABORT: no forbidden strings loaded from {PRIVATE_STRINGS_FILE}.")
        sys.exit(1)

    history = load_history()
    if history is None:
        # Fail closed: without the trade history the fill scan would pass everything.
        print(f"ABORT: no fills loaded from {TRADES_FILE}.")
        sys.exit(1)

    try:
        values = load_account_values(os.path.join(ROOT, "portfolio_data"))
    except (OSError, ValueError, csv.Error, DecimalException):
        # CSV and decimal exceptions can include account data: never print them to the publication log.
        print("ABORT: could not load NAV or holding quantities from portfolio_data/nav.csv and portfolio_data/positions.csv.")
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

    hits = scan_fills(staging, included, history)
    if hits:
        print("ABORT: real fills from the trade history found in staged files that would be published:")
        for rel, line, reason in hits:
            print(f"  {rel}:{line}: {reason}")
        print("Replace each with invented data.")
        shutil.rmtree(staging, ignore_errors=True)
        sys.exit(1)

    hits = scan_account_values(staging, included, values)
    if hits:
        print("ABORT: real account values found in staged files that would be published:")
        for rel, line, reason in hits:
            print(f"  {rel}:{line}: {reason}")
        print("Replace each with invented data.")
        shutil.rmtree(staging, ignore_errors=True)
        sys.exit(1)

    print(f"{len(included)} files staged, {len(excluded)} excluded.")
    print(f"Staged tree: {staging}")
    new = unlisted_neighbours(all_files)
    if new:
        print(f"Kept private because PUBLIC_PATHS does not list them ({len(new)}); add any that should be public:")
        for rel in new:
            print(f"  {rel}")

    if not args.push:
        print("Dry run (pass --push --remote <url> to publish). Staged tree left on disk for inspection.")
        return

    try:
        push(staging, args.remote, args.branch, token)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"ABORT: could not publish the snapshot (Git exit {exc.returncode}). "
                 "Check the target, branch, and token's write access.")
    finally:
        remove_push_staging(staging)
    print(f"Pushed fresh snapshot to {args.remote} ({args.branch}).")


if __name__ == "__main__":
    main()
