"""Extract a publishable summary of a committee run's recommendation.

Anchors on the DECISION_LOG entry, NOT on THESIS.md. Measured across the
corpus, THESIS.md has four competing verdict shapes, ~30 scenario-tree heading
variants and 11 files with no 'CIO hard call' heading at all, while every
DECISION_LOG entry carries the CI-enforced machine-readable contract
(Ticker(s) / Ref-price / Stance / Review-by, see ORCHESTRATOR.md) that
tools/decision_scoring.py already parses. run_log.md and THESIS.md are used as
enrichment, and as a fallback when no DEC entry exists yet (e.g. mid-branch).

The output struct is an ALLOWLIST -- it is the entire surface any downstream
publisher may see. Portfolio-derived material (NAV, cash, % NAV sizing, share
counts, wrapper/ISA/SIPP, IBKR) is removed here rather than filtered
downstream, because the source fields interleave it with the call itself:
  'Ref-price: 3317p (pack 2026-08-19); NAV <gbp>103,129 (IBKR CARRIED ...)'
  'Stance: WAIT-FOR / PASS at 3317p (0% NAV now). ... 3% hard at 2100-2300p'
Removal is best-effort; the fail-closed detection lives in x_post.py, so a
miss aborts the publish rather than leaking.

CLI:
  python thesis_summary.py --run ../theses/2026-08-19-BHP
  python thesis_summary.py --dec DEC-098
  python thesis_summary.py --latest
"""
import argparse
import os
import re

from common import jprint, main_guard
from decision_scoring import _INFO, _LONGISH, _SHORTISH, parse_log
from vocab import THESIS_EXTRA_ROOTS

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DISCLAIMER = "Decision support, not investment advice."

# Stance roots decision_scoring.py already knows how to classify. The corpus
# compounds them freely -- BUY-STAGED, BUY-CONDITIONAL, TRIM-TO-CAP,
# DE-RISK-THEN-DEPLOY, SELL/EXIT -- and sometimes leads with a qualifier
# ('STAGED BUY', 'STAY LONG'), so match a root rather than the whole token.
STANCE_ROOTS = _LONGISH | _SHORTISH | _INFO | THESIS_EXTRA_ROOTS
KNOWN_STANCES = STANCE_ROOTS  # back-compat alias


def normalise_stance(text):
    """Leading stance of a call, or None if it is not one the house uses.

    A token the committee never issues is a parse artifact, and publishing a
    parse artifact as a recommendation is a wrong call.
    """
    if not text:
        return None
    head = re.sub(r"[^A-Za-z0-9\-_/ ]", " ", str(text)).strip()
    words = head.split()[:2]
    for word in words:
        tok = word.upper().strip("/-")
        for root in sorted(STANCE_ROOTS, key=len, reverse=True):
            if tok == root or tok.startswith(root + "-") or tok.startswith(root + "/"):
                # Keep the compound (BUY-STAGED), not just the root.
                return tok if tok.split("/")[0] else root
            if tok == root.replace("_", "-"):
                return root
    return None

# Currency/dash literals by codepoint. This file is read on cp1252 hosts and a
# mangled character class silently stops a privacy rule from matching -- which
# is a leak, not a crash, so it must not depend on source encoding.
GBP = "£"
ENDASH = "–"
EMDASH = "—"
MIDDOT = "·"
ARROW = "→"
DASHCLASS = ENDASH + EMDASH

# --- Privacy scrubbing -----------------------------------------------------
# Deletion happens at WHOLE-SYNTACTIC-UNIT granularity -- a parenthetical aside
# or a whole clause -- never by excising a keyword from inside one.
#
# This matters more than the vocabulary. Removing just the keyword leaves a
# keyword-FREE numeric residue, which the downstream guards (which search for
# the same keywords) are then blind to by construction. That defect shipped
# real leaks: 'NAV GBP 100,786.86 ...; cash 25.05%; 27 positions' became the
# published string 'cash 25.05% 27 positions', and a reconciliation figure
# 'recon PASS 99.92%' became a dangling '.92%' appended to a real price.
# Dropping the entire unit leaves no residue for a guard to miss.
CCY_CODES = "DKK|USD|JPY|GBX|GBP|EUR|CHF|SEK|NOK|HKD|CNY|AUD|CAD|KRW|TWD"
# 'TRIM 13 AEM', 'TRIM (13 of 20 AEM)', 'HOLD residual 7' -- all position size.
_TRADE_INSTRUCTION = (r"\b(?:BUY|SELL|TRIM|ADD|CUT)\s+\d[\d,]*\s+[A-Z0-9.]{1,8}\b"
                      r"|\b\d{1,5}\s+of\s+\d{1,5}\b"
                      r"|\bresidual\s+\d")
PORTFOLIO_TOKENS = re.compile(
    r"\bNAV\b|\bISA\b|\bSIPP\b|\bGIA\b|\bIBKR\b|\bcash\b|\bpositions?\b|\bholdings?\b|"
    r"\brecon(?:ciliation)?\b|\bavg\b|\bcost basis\b|\bsleeve\b|\bcluster\b|\bbook\b|"
    r"\bshares?\b|\bsizing\b|\bwrapper\b|" + GBP + r"\s?\d|\bGBP\s*\d|" + _TRADE_INSTRUCTION,
    re.I)
# A ticket list -- 'CUT DENSITY (NBIS 10, HY9H 4, BE 10)' -- is TICKER-then-count,
# which the VERB-first rule above misses. Too broad for price_only (it would
# swallow 'DKK 317'), so it gates whole clauses only, and never a currency code.
# The trailing [,)] lookahead is what makes this a LIST rather than any
# ticker-then-number pair. Without it 'BHP.L 3-5y owner's view' matched and the
# whole run descriptor was silently dropped.
TICKET_LIST = re.compile(r"\b(?!(?:" + CCY_CODES + r")\b)[A-Z][A-Z0-9.]{1,7}\s+\d{1,4}\b(?=\s*[,)])")


def has_portfolio(text, clause_level=False):
    """Portfolio-token test. clause_level adds the ticket-list shape."""
    if not text:
        return False
    return bool(PORTFOLIO_TOKENS.search(text)
                or (clause_level and TICKET_LIST.search(text)))
# Sizing language, dropped from prose fields but kept in level fields where a
# percentage is the point ('WAIO C1 >$24', 'GM <40%').
_SIZING = re.compile(r"%", re.I)

_PAREN_ASIDE = re.compile(r"\([^)]*\)")
_CLAUSE_SPLIT = re.compile(r"\s*(?:;|" + MIDDOT + r"|" + EMDASH + r"|(?<=[.!?])\s)\s*")

_TIDY = [
    (re.compile(r"\*+|__"), ""),
    (re.compile(r"`"), ""),
    (re.compile(r"\(\s*\)"), ""),
    (re.compile(r"\s{2,}"), " "),
    (re.compile(r"\s+([.;,])"), r"\1"),
    (re.compile(r"[;,]\s*(?=[.;,])"), ""),
    (re.compile(r"^[\s;,.\-" + DASHCLASS + r"]+|[\s;,\-" + DASHCLASS + r"]+$"), ""),
]


def balance_parens(text):
    """Drop parens orphaned by a dropped aside or by truncation."""
    out, depth = [], 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                continue
            depth -= 1
        out.append(ch)
    while depth > 0:                       # an opener left dangling by truncation
        idx = "".join(out).rfind("(")
        if idx < 0:
            break
        out = list("".join(out)[:idx].rstrip())
        depth -= 1
    return "".join(out)


def tidy(text):
    """Markdown and whitespace normalisation only -- no privacy logic."""
    if not text:
        return None
    out = balance_parens(str(text))
    for pat, repl in _TIDY:
        out = pat.sub(repl, out)
    return out.strip() or None


def strip_portfolio(text, drop_sizing=False):
    """Remove portfolio-derived material by dropping whole units.

    1. a parenthetical aside carrying a portfolio token goes entirely
       ('WAIT-FOR / PASS at 3317p (0% NAV now).' keeps the call, loses the aside)
    2. any clause still carrying one is dropped whole
    3. with drop_sizing, clauses carrying a percentage go too -- used for prose
       fields, not for level fields where a percentage is the substance
    """
    if not text:
        return None
    out = _PAREN_ASIDE.sub(
        lambda m: "" if has_portfolio(m.group(0), True) else m.group(0), str(text))
    kept = []
    for clause in _CLAUSE_SPLIT.split(out):
        if not clause.strip():
            continue
        if has_portfolio(clause, clause_level=True):
            continue
        if drop_sizing and _SIZING.search(clause):
            continue
        kept.append(clause.strip())
    return tidy(" ".join(kept))


def strip_portfolio_intact(text, drop_sizing=False):
    """strip_portfolio, but None if anything had to be dropped.

    For descriptive prose a partial result is fine. For the CALL itself it is
    not: filtering 'TRIM (13 of 20 AEM) + TRIM (25 of 100 SGLN)' leaves
    'TRIM + TRIM', which is not a recommendation. Better to fall back to the
    bare stance token than to publish a fragment.
    """
    if not text:
        return None
    kept = strip_portfolio(text, drop_sizing=drop_sizing)
    return kept if kept and kept == tidy(text) else None


# A reference price is positively matched, never subtractively cleaned: an
# optional ticker, an optional currency symbol or code, a number, an optional
# unit. Anything that does not open with that shape (a BOOK entry's
# 'NAV GBP 100,786.86 ...') yields no price at all, which is correct -- a book
# NAV is not a reference price and must never be published as one.
_PRICE = re.compile(
    r"^\s*(?P<ticker>[A-Z][A-Z0-9.]{0,9}\s+)?"
    r"(?P<ccy>[$€¥" + GBP + r"]|" + CCY_CODES + r")?\s?"
    r"(?P<num>\d[\d,]*(?:\.\d+)?)\s?"
    r"(?P<unit>p\b|¢|bn\b|m\b|k\b)?")


def price_only(raw):
    """Leading reference price, or None. Positive allowlist -- see _PRICE."""
    if not raw:
        return None
    m = _PRICE.match(str(raw).strip())
    if not m:
        return None
    out = "".join(g for g in (m.group("ticker"), m.group("ccy") or "",
                              (" " if m.group("ccy") and len(m.group("ccy")) > 1 else ""),
                              m.group("num"), m.group("unit") or "") if g)
    out = " ".join(out.split())
    return None if has_portfolio(out) else (out or None)


def resolve_run(run_dir):
    """Accept a cwd-relative path (tools/ is the usual cwd) or a repo-relative
    one; tools are invoked from both."""
    if not run_dir:
        return None
    for cand in (run_dir, os.path.join(ROOT, run_dir)):
        if os.path.isdir(cand):
            return os.path.normpath(cand)
    raise FileNotFoundError(f"run folder not found: {run_dir}")


def first_sentence(text, limit=140):
    """Leading clause of a field, so a long Stance line becomes a headline."""
    if not text:
        return None
    part = re.split(r"(?<=[.!?])\s+", str(text).strip())[0]
    if len(part) > limit:
        part = part[:limit].rsplit(" ", 1)[0] + "…"
    return part or None


# --- Run folder ------------------------------------------------------------
_RUN_DIR = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})-(?P<id>.+)$")


def run_key(run_dir):
    """theses/2026-08-19-BHP -> ('BHP', '2026-08-19'). Date may be absent."""
    base = os.path.basename(os.path.normpath(run_dir))
    m = _RUN_DIR.match(base)
    return (m.group("id"), m.group("date")) if m else (base, None)


def find_entry(entries, run_dir=None, dec_id=None):
    """DEC entry for this run. Newest-by-POSITION, never max(id): the log holds
    duplicate ids (two DEC-054, two DEC-091) and the append protocol guarantees
    newest-first ordering."""
    if dec_id:
        for e in entries:
            if (e.get("id") or "").upper() == dec_id.upper():
                return e
        return None
    if run_dir:
        base = os.path.basename(os.path.normpath(run_dir))
        for e in entries:
            if base and base in (e.get("link_raw") or ""):
                return e
        return None
    return entries[0] if entries else None


def attach_links(log_path, entries):
    """Make sure every entry carries 'link_raw' (the '- Link:' line, which is how a
    run folder maps to its entry). parse_log now captures Link per entry for both
    the legacy log and decisions/*.md, so timestamp ids (DEC-20261007-143205) are
    never truncated and duplicate legacy ids keep their own link; this only
    backfills the key for entries that lack a Link line."""
    for e in entries or []:
        e.setdefault("link_raw", None)


# --- run_log.md ------------------------------------------------------------
def parse_run_log(path):
    """run_log.md is near-structured and present in 108/117 runs."""
    if not os.path.isfile(path):
        return {}
    text = open(path, encoding="utf-8", errors="ignore").read()
    out = {}
    for key, field in (("Ticker", "ticker"), ("Horizon", "horizon"),
                       ("Profile", "profile"), ("Vote", "vote")):
        m = re.search(r"^\*\*" + key + r":\*\*\s*(.+)$", text, re.M)
        if m:
            out[field] = tidy(m.group(1))
    m = re.search(r"^##\s*Hard call\s*$\n(.+?)(?=^\s*##\s|\Z)", text, re.M | re.S)
    if m:
        out["hard_call"] = tidy(" ".join(m.group(1).split()))
    m = re.search(r"^##\s*Seats\s*\((\d+)", text, re.M)
    if m:
        out["seats"] = int(m.group(1))
    return out


# --- THESIS.md fallback ----------------------------------------------------
# Hard-call row labels are free text with a long singleton tail ('Sizing if
# triggered', 'Kill (now, 0% line)', 'Stop / invalidation'), so match on a
# normalised prefix rather than equality.
_ALIASES = (
    ("conviction", ("conviction",)),
    ("horizon", ("horizon",)),
    ("entry", ("entry", "trigger")),
    ("invalidation", ("invalidation", "stop", "kill")),
)
_HARD_CALL_HEADS = (r"CIO\s+hard\s+call", r"Verdict", r"Recommendation")


def _label_field(label):
    lab = re.sub(r"[^a-z /]", "", (label or "").lower()).strip()
    for field, prefixes in _ALIASES:
        if any(lab.startswith(p) for p in prefixes):
            return field
    return None


def parse_thesis(path):
    """Fuzzy-parse the hard-call block. Handles the 2-col table, the bullet
    key/value list and the blockquote-with-inline-fields shapes."""
    if not os.path.isfile(path):
        return {}
    text = open(path, encoding="utf-8", errors="ignore").read()
    block = None
    for head in _HARD_CALL_HEADS:
        m = re.search(r"^#{2,3}\s*[\d.\s" + MIDDOT + r"]*" + head + r"[^\n]*$\n(.+?)(?=^#{1,3}\s|\Z)",
                      text, re.M | re.S | re.I)
        if m:
            block = m.group(1)
            break
    if block is None:
        return {}
    out = {}
    m = re.search(r"^>\s*(?:###\s*)?(?:\*\*)?(?:VERDICT:\s*)?(?:\*\*)?\s*(.+?)$", block, re.M | re.I)
    if not m:
        m = re.search(r"^\s*\*\*Verdict:?\s*(.+?)\*\*", block, re.M | re.I)
    if m:
        out["hard_call"] = tidy(m.group(1))
    patterns = (
        r"^\|\s*([^|]{1,40}?)\s*\|\s*(.+?)\s*\|\s*$",       # 2-col table
        r"^[-*]\s*\*\*([^:*]{1,40}?):?\*\*:?\s*(.+?)$",     # bullet key/value
        r"^>?\s*\*\*([^:*]{1,40}?):\*\*\s*(.+?)$",          # blockquote inline
    )
    for pat in patterns:
        for label, value in re.findall(pat, block, re.M):
            field = _label_field(label)
            if field and field not in out:
                out[field] = tidy(value)
    return out


# --- Whole-file label scan -------------------------------------------------
# The hard-call block is only locatable in 89 of 117 runs, but a labelled
# Conviction/Horizon appears in 105. When the block is missing or differently
# shaped, fall back to scanning the whole file for the label -- markdown
# decoration around it varies ('| Conviction |', '- **Conviction:**',
# '> **Conviction: 4/10**'), so match the label then the value pattern.
_CONV_ANY = re.compile(r"Conviction\D{0,25}?(\d{1,2}(?:\.\d)?)\s*/\s*10", re.I)
_HORIZON_ANY = re.compile(r"Horizon\**:?\**\s*\|?\s*\**([^\n|]{2,60})", re.I)


def scan_labeled(run_dir):
    """Label scan over THESIS.md + run_log.md, for runs whose hard-call block
    could not be located."""
    if not run_dir:
        return {}
    text = ""
    for name in ("THESIS.md", "run_log.md"):
        path = os.path.join(run_dir, name)
        if os.path.isfile(path):
            text += open(path, encoding="utf-8", errors="ignore").read() + "\n"
    out = {}
    m = _CONV_ANY.search(text)
    if m:
        out["conviction"] = m.group(1) + "/10"
    m = _HORIZON_ANY.search(text)
    if m:
        out["horizon"] = tidy(m.group(1))
    return out


# --- Assembly --------------------------------------------------------------
_CONVICTION = re.compile(r"(\d{1,2}(?:\.\d)?)\s*/\s*10")
_THEME_ID = re.compile(r"-(?:SCAN|AI)$|^PORTFOLIO$")
_ARROW_SPLIT = re.compile(r"\s*(?:" + ARROW + r"|->)\s*")


def summarize(run_dir=None, dec_id=None, log_path=None):
    log_path = log_path or os.path.join(ROOT, "DECISION_LOG.md")
    entries = parse_log(log_path) if os.path.isfile(log_path) else []
    attach_links(log_path, entries)
    entry = find_entry(entries, run_dir=run_dir, dec_id=dec_id) or {}

    run_dir = resolve_run(run_dir)
    if not run_dir and entry.get("link_raw"):
        cand = os.path.join(ROOT, entry["link_raw"].strip().strip("`/"))
        run_dir = cand if os.path.isdir(cand) else None

    rid, rdate = run_key(run_dir) if run_dir else (None, None)
    rl = parse_run_log(os.path.join(run_dir, "run_log.md")) if run_dir else {}
    th = parse_thesis(os.path.join(run_dir, "THESIS.md")) if run_dir else {}

    ticker_line = _PAREN_ASIDE.sub("", entry.get("tickers") or "")
    tickers = [t.strip() for t in ticker_line.split(",") if t.strip()]
    tickers = [t for t in tickers if t.upper() != "BOOK" and len(t) <= 14]

    stance_raw = entry.get("stance_raw")
    hard_call = th.get("hard_call") or rl.get("hard_call")

    # The DEC title is '<descriptor> -> **<the call>**'. The right-hand side
    # duplicates stance_full and is where the sizing language lives.
    title = entry.get("title")
    if title:
        title = _ARROW_SPLIT.split(title)[0]
        title = re.sub(r"\s*\((?:thesis|trade|theme|process|risk)\)\s*$", "", title, flags=re.I)
        title = tidy(title)

    m = (_CONVICTION.search(th.get("conviction") or "") or _CONVICTION.search(hard_call or "")
         or _CONVICTION.search(rl.get("hard_call") or ""))
    conviction = m.group(1) + "/10" if m else None

    if not (conviction and rl.get("horizon")):
        scanned = scan_labeled(run_dir)
        conviction = conviction or scanned.get("conviction")
        th.setdefault("horizon", scanned.get("horizon"))

    theme = bool(rid and _THEME_ID.search(rid)) or len(tickers) > 1
    if theme:
        headline = rid or (tickers[0] if tickers else None)
    else:
        headline = (tickers[0] if tickers else None) or rl.get("ticker") or rid

    # Only a stance the committee actually uses may be published. A collapsed
    # multi-name theme stance, or stance_token's first-uppercase-run fallback
    # picking a bare 'A' out of 'Accumulate below 60p', is a wrong call -- and a
    # wrong call is worse than no post.
    stance = normalise_stance(stance_raw) or normalise_stance(hard_call)
    multi_name = len(tickers) > 1

    return {
        "id": entry.get("id"),
        "date": entry.get("date") or rdate,
        "run": rid,
        "headline": headline,
        "tickers": tickers[:4],
        "kind": "theme" if theme else "single-equity",
        "stance": stance,
        "multi_name": multi_name,
        "stance_full": strip_portfolio_intact(
            first_sentence(stance_raw) or first_sentence(hard_call), drop_sizing=True),
        "ref_price": price_only(entry.get("ref_price_raw")),
        "conviction": conviction,
        "horizon": first_sentence(strip_portfolio(rl.get("horizon") or th.get("horizon")), limit=40),
        "entry_zone": first_sentence(strip_portfolio(th.get("entry")), limit=90),
        "invalidation": first_sentence(strip_portfolio(th.get("invalidation")), limit=120),
        "review_by": first_sentence(strip_portfolio(entry.get("review_by")), limit=80),
        "one_liner": strip_portfolio(title, drop_sizing=True),
        "vote": strip_portfolio(rl.get("vote")),
        "seats": rl.get("seats"),
        "profile": strip_portfolio(rl.get("profile")),
        "source": "decision_log" if entry else ("thesis_md" if th else "run_log"),
        "disclaimer": DISCLAIMER,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", help="Run folder, e.g. ../theses/2026-08-19-BHP")
    g.add_argument("--dec", help="Decision id, e.g. DEC-098")
    g.add_argument("--latest", action="store_true", help="Newest decision entry")
    ap.add_argument("--log", help="Path to DECISION_LOG.md")
    args = ap.parse_args()
    jprint(summarize(run_dir=args.run, dec_id=args.dec, log_path=args.log))


if __name__ == "__main__":
    main_guard(main)
