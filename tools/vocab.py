"""Shared stance / decision vocabulary (stdlib only).

Single source of truth for seat stances, CIO decision tokens, the scoring direction
sets used by decision_scoring.py, and the verdict-block constants used by verdicts.py.
"""
import re

# --- Seat stances (what a seat writes in its VERDICT block) -----------------
SEAT_STANCES = ("LONG", "SHORT", "NEUTRAL", "AVOID", "NO_EDGE")

# --- CIO decision tokens (ORCHESTRATOR.md step 7); moved verbatim from decision_log ---
DECISION_TOKENS = ("BUY", "ADD", "HOLD", "TRIM", "EXIT", "SELL", "PASS", "AVOID",
                   "DE-RISK", "WAIT-FOR", "WATCH", "POLICY")

# --- Scoring direction sets (moved verbatim from decision_scoring) ---------
# Legacy aliases found in the historical DECISION_LOG; kept so legacy scoring is unchanged.
LEGACY_LONGISH = frozenset({"ACCUMULATE"})
LEGACY_SHORTISH = frozenset({"REDUCE"})
LEGACY_INFO = frozenset({"NO-EDGE"})

LONGISH = frozenset({"HOLD", "BUY", "LONG", "ADD"}) | LEGACY_LONGISH     # right if price up
SHORTISH = frozenset({"PASS", "AVOID", "TRIM", "DE-RISK", "EXIT",       # right if down/flat
                      "SELL", "SHORT"}) | LEGACY_SHORTISH
INFO = frozenset({"WAIT-FOR", "WATCH", "NEUTRAL"}) | LEGACY_INFO         # informational only

# Coined stance words in the frozen legacy DECISION_LOG, and the token each one is read as
# (decision_scoring.graded_stance). New entries may not coin them (ORCHESTRATOR.md step 7, decision_log.py
# check), so the table only covers legacy DEC-NNN entries. STAGGER is a buy in tranches (DEC-754: "STAGGER a 60-unit
# starter"), NEITHER a pass on every name the entry weighs (DEC-775: pass on both names), and WAIT a
# WAIT-FOR whose level is written later in the line or the Decision.
LEGACY_STANCE_ALIASES = {
    "BUY-STAGED": "BUY", "BUY-CONDITIONAL": "BUY", "STAGGER": "BUY",
    "HOLD-CORE": "HOLD", "TRIM-TO-CAP": "TRIM", "NEITHER": "PASS", "WAIT": "WAIT-FOR",
}
# A word the legacy log writes before the token (DEC-772): the token after it is the stance.
LEGACY_STANCE_PREFIXES = frozenset({"STAGED"})

# Fresh-capital calls: new money goes in. scorecard's passive_index_regret covers these only;
# HOLD (capital already deployed) is reported separately. LONGISH above is left untouched.
FRESH_CAPITAL = frozenset({"BUY", "ADD"})

# WATCH-FOR remains visible as written on legacy per-ticker calls, but behaves like WATCH in readers.
WATCH_STANCES = frozenset({"WAIT-FOR", "WATCH", "WATCH-FOR"})

# Extra roots thesis_summary accepts beyond the scoring sets.
THESIS_EXTRA_ROOTS = frozenset({"NO_EDGE", "WAIT", "HOLD", "PASS", "DE-RISK"})

# --- Committee structure ----------------------------------------------------
NON_VOTING = frozenset({"cro", "wrapper-tax", "trade-historian"})
CORE_SIX = ("fundamental", "macro-strategist", "technical", "quant-researcher",
            "tail-risk", "trade-historian")
OVERLAY_ADJUSTMENTS = {
    "cro": ("CLEAR", "CONSTRAIN", "HALT-ADDS"),
    "wrapper-tax": ("SUPPORTS", "NEUTRAL", "CAUTIONS"),
    "trade-historian": ("SUPPORTS", "NEUTRAL", "CAUTIONS"),
}
EXPRESSIONS = ("EXIT", "TRIM", "BLOCK-BUY", "INVERSE", "NONE")
REDTEAM_SEATS = ("redteam-bull", "redteam-bear", "redteam-tail", "quant-researcher-r2", "cro-postdraft")

# --- Ticker plausibility (scorecard) ----------------------------------------
# Prose words, currency/venue codes and decision tokens that appear upper-case in free-text
# Ticker(s) lines and must never be fetched as symbols. BOOK is deliberately NOT here: it is
# the book-level marker scorecard handles (and skips) on its own.
NON_TICKER_TOKENS = frozenset({
    "PORTFOLIO", "ISIN", "CLUSTER", "AI-INFRA", "CASH", "FX", "THEME", "SCREEN", "UNIVERSE",
    "BASKET", "SCAN", "NAV", "ETF", "ETFS", "N/A", "NONE", "TBD", "TBC",
    "USD", "EUR", "GBP", "GBX", "JPY", "HKD", "DKK", "KRW", "CAD", "AUD", "CHF", "SEK", "NOK",
    "TRY", "SGD", "CNY", "TWD", "INR",
    "NYSE", "NASDAQ", "TSX", "LSE", "XETRA", "SEHK", "ADR",
    "BUY", "SELL", "ADD", "HOLD", "EXIT", "TRIM", "PASS", "AVOID", "WATCH", "WAIT-FOR",
    "DE-RISK", "LONG", "SHORT",
})
_ISIN_RE = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")


def is_plausible_ticker(tok):
    """False for tokens that cannot be a Yahoo symbol: stop-list words, ISIN codes, and pure
    digits with no exchange suffix ('2026'; '0700.HK' and '3750.HK' are fine)."""
    t = (tok or "").strip().upper()
    if not t or t in NON_TICKER_TOKENS:
        return False
    if t.isdigit() or _ISIN_RE.fullmatch(t):
        return False
    return True


def seat_to_tokens(stance, held):
    """CIO decision tokens consistent with a seat stance, given whether the name is held."""
    table = {
        "LONG": (("ADD", "HOLD"), ("BUY",)),
        "NEUTRAL": (("HOLD",), ("PASS", "WATCH", "WAIT-FOR")),
        "AVOID": (("TRIM", "EXIT"), ("AVOID", "PASS")),
        "SHORT": (("EXIT", "SELL"), ("AVOID",)),
        "NO_EDGE": ((), ()),
    }
    pair = table.get(stance)
    if pair is None:
        raise ValueError(f"unknown seat stance: {stance!r}")
    return pair[0] if held else pair[1]


if __name__ == "__main__":  # library module; running it directly just prints usage
    import sys
    print("vocab.py is an import-only library (see verdicts.py for the CLI)", file=sys.stderr)
    sys.exit(1)
