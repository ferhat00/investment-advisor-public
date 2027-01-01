"""Review sweep + close for the one-file-per-entry decision log (decisions/DEC-*.md).

  python decision_review.py sweep [--asof YYYY-MM-DD] [--dir decisions] [--all] [--data-dir portfolio_data] [--no-fills]
  python decision_review.py digest [--asof YYYY-MM-DD] [--out watch_digest.json] [--md watch_digest.md]
                                   [--events] [--near-pct 3] [--no-legacy] [--since YYYY-MM-DD]
                                   [--fail-on-unchecked] [--trades trade_history.json ...] [--min-repeats 3]
                                   [--data-dir portfolio_data] [--no-fills]
  python decision_review.py resolve <DEC-YYYYMMDD-HHMMSS> F1 yes|no [--date YYYY-MM-DD] [--note "..."] [--dir decisions]
  python decision_review.py close <DEC-YYYYMMDD-HHMMSS> --outcome "<token> ..." [--dir decisions]
                                  [--lesson "..." --theme T --failure-mode F] [--checked YYYY-MM-DD]
  python decision_review.py close-legacy <rows.json> [--log DECISION_LOG.md]
      rewrites the Outcome line of named legacy entries (rows: id, tickers, outcome); refuses closed or ambiguous rows

`sweep` is read-only. For every entry whose Outcome is still 'open', or that has no Outcome line (and,
unless --all, that is past its Review-by, carries price Trigger/Kill lines or one that does not parse, has
a level in its kill prose, or is incomplete as below) it evaluates
each machine-readable price line against daily closes from the entry date to asof (weekly-close =
last close of each ISO week), then runs six checks and reports each on the row. Closes are the prices
that traded, adjusted for splits only: a later dividend never moves a close through a level.
A Trigger / Kill line that does not parse ('ACME weekly close < 50 USD -> EXIT') is never skipped
(unparsed_levels): its price levels are read as the kill prose is and reported under `kill_levels` (with
the whole line as `kill_line`) or `levels` (`trigger_line`). What cannot be read is listed in the row's
`unchecked`, as is an entry with no Outcome line and no readable kill rule. An explicit Stop table cell or
Hard stop bullet can also supply a price level. A standalone US equity memo with its id and ticker in the heading
is read only for that stop and its Outcome; `unread_files` lists files that still lack a usable heading.
  kill_levels    price and macro levels written in the Kill / invalidation prose (kill_levels): on the
                 entry's own close, a named ticker, an FX pair, a commodity, VIX, DXY or a FRED yield,
                 spread or index ('weekly close below $74', '10y yield above 4.5%', 'HY OAS > 380bp').
                 Each alternative of an 'A, B, or C' clause is `reached` (with the date and close),
                 `clear`, `at-entry` (already past when the entry was written, so not a hit until it
                 crosses again), `checked` (reached at or before the check date recorded in an open
                 Outcome line, so it is not marked again until it crosses anew after that date) or
                 `unread` (named, but in another currency, tied to no one ticker, or with no daily
                 source). A level a Kill line restates is left to that line
  levels         price levels in a Trigger line that does not parse, and those written in the Stance
                 sentence (when there is no price Trigger line that parses),
                 for any stance and per ticker on a multi-ticker entry (stance_levels): '<=$345',
                 'at or below 142p', 'below 142p', '8,500p or below', a band with or without a
                 currency sign ('$310-340', 'price 25-27'); a level it cannot tie to one ticker or
                 currency is listed as unread, never converted
  fills          broker orders on the entry's tickers since the entry date and the line held in the
                 newest snapshot, read from portfolio_data/trades.csv and positions.csv (--data-dir;
                 local files only, never the broker); `through` is the date the trade sync covers
  process_kills  clauses of the Kill / invalidation prose that are rules about orders (a buy before a
                 gate, a re-buy, an unfilled sell), checked against those fills
  event_kills    the other kill clauses on a print, a filing or a corporate commitment (event_kills),
                 which only a person can check: ahead while a date they write is after asof, due once
                 it has passed, undated otherwise
  superseded_by  later entries that write 'Supersedes <id>' (named), name it with words between
                 (named-in-part), or sit on exactly the same tickers (same-tickers)
plus the dated `event:` Trigger/Kill lines (ahead / due / undated). It PROPOSES an outcome:
killed > triggered (price-hit-unconfirmed when the fired lines carry `requires:`) >
kill-hit-unconfirmed (a level in the kill prose was reached; a person confirms the rest of its
sentence, so it is never `killed` on the level alone) > price-hit-unconfirmed from a Stance level >
superseded:<id> (named only) > open (Review-by not reached, or a dated event line or event kill
still ahead) > review > expired. Every finding that
stands in the way of `expired` is listed in the row's `reasons`; `expired` is proposed only when
there is none: no level reached or left unread, fills read (through Review-by) with no order and
no unfilled call to act now, no event line or event kill, no later entry on the tickers, and the
Horizon-days elapsed (or, with no Horizon-days line, a WAIT-FOR / WATCH / PASS / AVOID stance).
With no fills read (--no-fills, or no trades.csv) `expired` is never proposed. Kill clauses with no
level the sweep can read are shown in `notes`, not checked, and do not hold `expired` back. Sentences
in the kill field that are not kills (what confirms the call, when to re-enter, a cost, a note) are
listed in `not_kills` and not checked. Nothing is ever written by sweep.
A currency mismatch between a line and the ticker's quote currency (GBp/GBX vs GBP included) is
reported as a gap and never auto-converted; a failed price fetch degrades to a gap string.

`digest` is the watcher: the same read-only evaluation, laid out as the list a person acts on --
FIRED (a Trigger closed through its level; hits on a level read from prose are listed apart as
"possible fills"), STOP-HIT (a Kill fired), NEAR (within 3% of a level),
LAPSED (open past Review-by), DUE (Review-by within 7 days), REPEATED-UNEXECUTED (book-level sell
calls reissued without a matching fill; only with --trades, see tools/escalation.py), GATE CHECKS (dated `event:` lines
whose date has passed) and, with --events, earnings inside 7 days. An entry with no price Trigger
line is watched on the levels in its Stance sentence, read as `levels` above (any stance, each
ticker, ranges and 'below' included) and flagged `parsed_from_prose`; one that cannot be tied to a
ticker or currency is listed under the data gaps. An open entry through its Review-by (or without
one) is also checked for the price and macro levels in its kill prose; a level already checked in
the Outcome line is reported only when crossed anew after its check date. Hits are unconfirmed: read
the rest of the sentence before acting. A Trigger or Kill line that does not parse is read the same way
for as long as the entry is open: its hits are listed with the levels read from prose, never as FIRED or
STOP-HIT. The digest warns when an active unparsed Kill level is near but not reached; other conditions are not
confirmed. Explicit standalone stops remain watched while open. Each LAPSED row carries the sweep's proposed outcome
and its `reasons`, from the same checks (evaluate_entry) against the fills in --data-dir (--no-fills:
never `expired`); there an order is named by date and side only, never its size or price. It covers
decisions/ and the frozen legacy log, writes watch_digest.json/.md when asked, and never calls a
broker: it notifies, the user acts.
A price line may carry `| after: YYYY-MM-DD` (evaluated from that date) and `| requires: tok, tok`
(echoed as "confirm before acting", never evaluated). A Kill line that fires on a WAIT-FOR / WATCH
entry is listed as PLAN-CANCEL (no position held). A level that cannot be evaluated is listed as
UNCHECKED (treat as unmonitored; --fail-on-unchecked exits 2 after writing the outputs when the
cause is a fetch / no-data failure), and so is a Trigger / Kill line or a record the sweep cannot read.
--since marks items `new` (fired/stop/unconfirmed kill: first hit on/after the date; gate: date after
it; near: not already near at that date; a line or record that cannot be read: written on/after it) so a
daily run notifies only what changed.

`resolve <DEC-ID> <F-id> yes|no [--date] [--note]` records the result of an EVENT `- Forecast:` line (G-10) as a
'- Forecast-result:' line after the Outcome line (or replaces that id's line); `excess` forecasts are resolved
from prices by tools/scorecard.py and refused here. The digest lists event forecasts whose `by` date has passed
with no result (`forecasts_due`) and those falling due within 7 days (`forecasts_upcoming`), for ALL entries
(open or closed: calibration evidence outlives the call).

`close` rewrites or appends ONLY the '- Outcome:' line of decisions/<ID>.md, byte-for-byte elsewhere
(line endings preserved). The text must start with an allowed outcome token
(open | triggered | killed | expired | closed-right | closed-wrong | declined | superseded:<DEC id>).
An `open` outcome also carries a trailing `[checked: YYYY-MM-DD]` marker (today, or --checked DATE),
which the sweep and digest read: a kill-prose level reached on or before that date is reported as
`checked` instead of `reached`, and is reached again only by a crossing anew after the check. A check
date before the entry date is ignored.
`declined` closes a call the owner chose not to execute and must carry a reason
(`declined - owner keeps the line`); it is no longer open and is not graded as right or wrong.
With --lesson it also appends one line to decisions/LESSONS.md (append-only), which
tools/prior_context.py feeds back into the next run on the same name.
Legacy DEC-NNN entries live in the frozen DECISION_LOG.md; their Outcome lines are rewritten there by `close-legacy`, never by `close`.
"""
import argparse
import datetime
import functools
import json
import os
import re
import sys

import pandas as pd

from common import (IBKR_YAHOO, fred, jprint, main_guard, quote_units, safe, split_events, split_factor_after,
                    traded_history, yahoo_symbol)
from decision_scoring import (OUTCOME_TOKENS, _HEADER, _OPS, _parse_lines, _period_for, ccy_matches, in_quote_units,
                              entry_leg_stances, entry_leg_texts, entry_symbols, graded_stance, outcome_valid,
                              ref_listing)
from macro_data import SERIES as _FRED
from vocab import WATCH_STANCES, is_plausible_ticker

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_NEW_ID = re.compile(r"^DEC-\d{8}-\d{6}$")
_LEGACY_ID = re.compile(r"^DEC-\d{3,}$")
_CHECKED_MARK = re.compile(r"\[checked:\s*(\d{4}-\d{2}-\d{2})\]")
_CHECKED_TRAIL = re.compile(r"\s*\[checked:\s*(\d{4}-\d{2}-\d{2})\]\s*$")


def _parse_checked(checked):
    """A check date given as date/datetime/ISO string; None means today."""
    if checked is None:
        return datetime.date.today()
    if isinstance(checked, datetime.datetime):
        return checked.date()
    if isinstance(checked, datetime.date):
        return checked
    try:
        return datetime.date.fromisoformat(str(checked).strip())
    except ValueError:
        raise ValueError(f"--checked must be a valid YYYY-MM-DD date, got {checked!r}")


def outcome_checked_date(outcome_raw):
    """The latest valid '[checked: YYYY-MM-DD]' date in an Outcome line, or None. A malformed date is skipped."""
    for m in reversed(list(_CHECKED_MARK.finditer(outcome_raw or ""))):
        try:
            return datetime.date.fromisoformat(m.group(1))
        except ValueError:
            continue
    return None


def _stamp_checked(text, checked=None):
    """Give an open Outcome text one trailing '[checked: YYYY-MM-DD]'. A valid trailing marker already in
    `text` is kept unless `checked` names another date."""
    m = _CHECKED_TRAIL.search(text)
    valid = None
    if m:
        try:
            valid = datetime.date.fromisoformat(m.group(1))
        except ValueError:
            valid = None
    if m and checked is None and valid is not None:
        return text
    day = _parse_checked(checked)
    base = text[:m.start()].rstrip() if m and valid is not None else text
    return f"{base} [checked: {day.isoformat()}]"


def weekly_closes(closes, asof=None):
    """Last close of each ISO week -> Series indexed by that last trading date.

    The final week is dropped while it is still in progress (its last bar is before Friday and
    `asof` has not passed that week's Sunday) so a mid-week print is never a 'weekly close'."""
    s = closes.dropna()
    if s.empty:
        return s
    iso = s.index.isocalendar()
    key = pd.Series((iso["year"].astype(int) * 100 + iso["week"].astype(int)).values, index=s.index)
    out = s[(key != key.shift(-1)).values]  # last bar of each ISO week
    if asof is not None and len(out):
        last = out.index[-1]
        sunday = last + pd.Timedelta(days=6 - last.weekday())
        if last.weekday() < 4 and pd.Timestamp(asof) <= sunday:
            out = out.iloc[:-1]
    return out


def eval_price_line(line, closes, start, asof):
    """Evaluate one parsed price Trigger/Kill against a daily close Series.

    -> {fired: True|False|None, first_date, close, gap}. `start`/`asof` are datetime.date; the
    window is [max(start, line['after']), asof]. A line whose `after` date is still in the future is
    not yet active (fired False, no gap). Pure (no network): the Series is injected."""
    res = {"line": line["raw"], "fired": None, "first_date": None, "close": None, "gap": None}
    after = line.get("after")
    if after:
        after_d = datetime.date.fromisoformat(after)
        start = max(start, after_d)
    if after and start > asof:
        res.update(fired=False, inactive_until=start.isoformat())
        return res
    s = closes.dropna() if closes is not None else None
    if s is None or s.empty:
        res["gap"] = f"no price data for {line['ticker']}"
        return res
    line = _level_in_quote_units(line, s)
    if gap := _currency_gap(line, s):
        res["gap"] = gap
        return res
    s = s[(s.index >= pd.Timestamp(start)) & (s.index <= pd.Timestamp(asof))]
    if s.empty:
        # A window opened in the last few days simply has no bar yet (entry logged today, weekend,
        # holiday): that is "nothing to evaluate yet", not missing data. An older empty window is.
        if (asof - start).days > PENDING_DAYS:
            res["gap"] = f"no {line['series']} observations between {start} and {asof}"
        else:
            res.update(fired=False, pending=f"no {line['series']} bar yet since {start}")
        return res
    if line["series"] == "weekly-close":
        s = weekly_closes(s, asof)
        if s.empty:   # daily bars exist but no week has completed inside the window
            res.update(fired=False, pending=f"no completed week yet since {start}")
            return res
    hit = s[_OPS[line["op"]](s, line["level"])]
    res["fired"] = bool(len(hit))
    if len(hit):
        res["first_date"] = hit.index[0].strftime("%Y-%m-%d")
        res["close"] = round(float(hit.iloc[0]), 4)
    return res


def _quote_label(ticker):
    q = quote_units(ticker)
    return "GBp (pence)" if q == "GBp" else q


def _currency_gap(line, closes):
    ticker, ccy = line["ticker"], line["ccy"]
    unit = quote_units(ticker, closes)
    if unit is None:
        return f"{ticker}: quote currency missing from price source"
    if not ccy_matches(ccy, ticker, closes):
        label = "GBp (pence)" if unit == "GBp" else unit
        return f"currency mismatch: line says {ccy}, {ticker} quotes in {label}; not evaluated (no auto-conversion)"
    return None


def _level_in_quote_units(ln, closes):
    if ln.get("label") or ln.get("unit"):
        return ln
    tk, ccy = ln["ticker"], ln["ccy"]
    _, units = in_quote_units(0.0, ccy, tk, closes)
    if units == ccy:
        return ln if ccy else dict(ln, ccy=quote_units(tk, closes))
    out = dict(ln, ccy=units)
    if ln.get("level") is not None:
        out["level"] = in_quote_units(ln["level"], ccy, tk, closes)[0]
    if ln.get("band"):
        out["band"] = [in_quote_units(v, ccy, tk, closes)[0] for v in ln["band"]]
    return out


def propose_outcome(kills, triggers):
    """What the fired Trigger / Kill lines alone say: killed > triggered (price-hit-unconfirmed when every
    fired line carries `requires:`) > open. Whether an entry has `expired` is checked_outcome's call."""
    if any(k.get("fired") for k in kills):
        return "killed"
    fired = [t for t in triggers if t.get("fired")]
    if fired:   # a PROPOSED token only (never a valid closing Outcome): price hit but conditions unconfirmed
        return "price-hit-unconfirmed" if all(t.get("requires") for t in fired) else "triggered"
    return "open"


def _fetch_closes(ticker, start):
    """Daily closes from `start` to now at the prices that traded (common.traded_history), which levels are
    written in; the published values for a 'FRED:<series>' name, which a kill level on a yield or a spread is
    read against."""
    if ticker.startswith("FRED:"):
        return fred(ticker[len("FRED:"):], start=start.isoformat())
    return traded_history(ticker, _period_for(start))["Close"]


# ----------------------------------------------------------------------------- sweep checks
# Stances that call for an order at once; with no fill on the entry's tickers the call was not executed.
_ORDER_NOW = frozenset({"BUY", "ADD", "TRIM", "EXIT", "SELL", "DE-RISK", "REDUCE"})
# Stances that only wait or stay out; with every check clean and Review-by passed they lapse as `expired`.
_WAITING = WATCH_STANCES | {"PASS", "AVOID"}
_NUM = r"([0-9](?:[\d,]*\d)?(?:\.\d+)?)"
# Sizes, money totals, share and ticket counts, ratios, bp and days written after a number: not prices. Totals
# count in either case ('$40-45M', '$85bn'). A lone letter after a space may start a word instead ('≤$31 T-bill
# funded', '≤$31 M&A'), so there it may not run on.
_SIZE_UNIT = (r"%|×|(?i:(?:[bmt]n|mm|(?:b|m|tr)illion)\b|[bmkt]\b(?:(?<=\d.)|(?![&-])))|x\b|/sh|sh\b|shares?\b|"
              r"lots?\b|tickets?\b|GW|MW|bps?\b|d\b|days?\b")
# In a range the unit follows the top figure ('≤4–6% NAV', '≤$40–45M'). No space around the dash here: in
# '<=$31 – 2% NAV' it parts a real level from its size.
_NOT_PRICE = r"(?!(?:[\d.,]*\d)?(?:[-–](?:HK\$|A\$|[$€£¥])?\d(?:[\d.,]*\d)?)?\s*(?:" + _SIZE_UNIT + r"))"
# A currency written after the number ('410 USD', '438 GBp', '142p'). A closed list, so 'NAV' or 'EMA' is never one.
_CCY_AFTER = (r"(p\b|(?:USD|EUR|GBP|GBp|GBX|JPY|HKD|AUD|CAD|CHF|SEK|NOK|DKK|TRY|KRW|CNY|RMB|INR|SGD|TWD|ZAR|BRL|"
              r"MXN|PLN|NZD)\b)?")
# A Stance level: '<=EUR62', '≤HK$21', '<=$345', '<= 45 USD', 'at or below 142p', 'below 142p', and an upside
# one only when it is written on a close ('GC weekly close >2450').
_STANCE_LEVEL = re.compile(r"(?:\b(weekly|daily)[- ])?(\bclose\s*)?"
                           r"(≤|<=|<|>=|>|\bat or below|\bbelow|\bsub-(?=HK\$|A\$|[$€£¥]))\s*"
                           r"(HK\$|A\$|[$€£¥]|[A-Z]{3}(?=\s*\d))?\s*" + _NUM + _NOT_PRICE + r"\s*" + _CCY_AFTER)
# The operator written after the level: 'at 8,500p or below', 'a daily close of 47 USD or below'.
_STANCE_OR_BELOW = re.compile(r"(?:\b(weekly|daily)[- ])?(\bclose\s+(?:of\s+|at\s+)?)?"
                              r"(HK\$|A\$|[$€£¥]|\b[A-Z]{3}\s+(?=\d))?(?<![\d.,])" + _NUM + r"\s*" + _CCY_AFTER
                              + r"\s*or below\b")
# A price band with no operator: 'WAIT-FOR $310-340', 'post-print $18-21 flush'. Which side it is on is read
# from the price at entry, so the caller resolves it.
_STANCE_BAND = re.compile(r"(?<![≤<=>])(?<![≤<=>]\s)(HK\$|A\$|[$€£¥])\s*([0-9](?:[\d,]*\d)?(?:\.\d+)?)\s*[-–]\s*"
                          r"(?:HK\$|A\$|[$€£¥])?([0-9](?:[\d,]*\d)?(?:\.\d+)?)" + _NOT_PRICE)
# The same band with no currency sign: 'WAIT-FOR price 25-27 then 21-23', 'initiate at 185-200', '@ 925-960p'.
# Bare 'a-b' is also how dates, day spans and counts are written ('2026-12-01', '4-6 Nov', 'GTD 11-04',
# '2-3 tickets'), so the number may not touch a word, sign, operator or another date part, and may not be
# followed by a unit or a month; stance_levels also drops a band wider than _BARE_BAND_MAX or after a date word.
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b"
_STANCE_BARE_BAND = re.compile(
    r"(?:\b(USD|EUR|GBP|GBp|GBX|JPY|HKD|AUD|CAD|CHF|SEK|NOK|DKK|TRY|KRW|CNY|INR|SGD|TWD|ZAR|BRL|MXN|PLN|NZD)\s+)?"
    r"(?<![\w$€£¥.,/\-–≤<=>])(?<![≤<=>]\s)" + _NUM + r"\s*[-–]\s*" + _NUM
    + r"(?!(?:[\d.,]*\d)?\s*(?:" + _SIZE_UNIT + r"|[wy]\b|weeks?\b|"
      r"months?\b|years?\b|yrs?\b|trading\b|sessions?\b|quarters?\b|names?\b|lines?\b|seats?\b|"
      r"times\b|prints?\b|" + _MONTH + r"))(?![\-–/]?\d)\s*" + _CCY_AFTER)
_BARE_BAND_MAX = 1.35   # top / bottom: a price zone is narrow; '10-15', '2-3' and '12-17' are wider
_DATE_WORD = re.compile(r"(?i)(?:\b(?:on|by|until|till|GTD|GTC|DAY|after|before|post|pre|from|since|ends?|"
                        r"expir\w*|dated)|" + _MONTH + r")\s*$")
# What a statistical threshold is on, straight before the figure: 'OS HR ≤0.75', 'upper CI <0.95', 'p <0.05'.
# Only an unsigned figure can be one. HR, CI, OS and others are listed symbols too, so _is_statistic spares a
# figure written on a close or on an entry of that ticker.
_STATISTIC = re.compile(
    r"(?:\b(HR|CI|OS|RFS|DFS|PFS|EFS|DMFS)\b|(?i:\b(?:hazard ratio|confidence interval|p[- ]value)\b)"
    r"|(?<!\w)(?<!\d\s)p)[\s*:)]*(?:(?i:upper|lower|bound|limit|of|is)\b\s*)*$")
_LEVEL_OP = {"≤": "<=", "at or below": "<=", "below": "<", "sub-": "<"}
_SYM_CCY = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "HK$": "HKD", "A$": "AUD", "C$": "CAD", "¥": "JPY",
            "₩": "KRW"}
# 'after the 2027-02-01 print', 'not before 2027-01-18', 'post-2027-02-08': the level counts from that date.
_AFTER_DATE = re.compile(r"(?i)\b(?:after|post|not before|from)\b[^;]{0,16}?(\d{4}-\d{2}-\d{2})")
# 'the 1 Feb WAIT-FOR at or below 42.50 USD is not carried forward', '<=$58 buy condition withdrawn': the clause
# names an older level only to drop it.
_DROPPED = re.compile(r"(?i)\b(?:not carried forward|condition withdrawn)\b")
# A band the sentence rules out as a buy level: 'no chase in the $118–124 middle', '$130–145 as a standing bid
# CUT', '$4.20–4.90 is not an automatic bid'. Scoped to the band's own sentence so a 'no chase' in another
# sentence does not drop a separate entry level.
_SENTENCE_BREAK = re.compile(r"(?<!\d)\.\s+|;\s*|\n")
_BAND_RULED_OUT_BEFORE = re.compile(
    r"(?i)(?:\b(?:no|do not|don't|never)\s+(?:chas(?:e|es|ed|ing)|buy|bid|pay)\b[^.;:\n]{0,30}"
    r"|\b(?:bid|buy)\s+(?:cut|withdrawn|dropped|cancell?ed)\b[^.;:\n]{0,24}"
    r"|\b(?:not|n't|no)\s+(?:an?\s+)?(?:(?:automatic|standing|resting|value|fresh)\s+)?(?:bid|buy|entry|level)\b"
    r"[^.;:\n]{0,24})$")
_BAND_RULED_OUT_AFTER = re.compile(
    r"(?i)^[\s,;:–—*_()\[\]-]*(?:"
    r"(?:is|are|was|were)?\s*(?:not|n't)\s+(?:an?\s+)?(?:(?:automatic|standing|resting|value|fresh)\s+)?(?:bid|buy|entry|level)\b"
    r"|(?:as\s+)?(?:an?\s+)?(?:(?:standing|pre-committed|resting|automatic)\s+)?(?:bid|buy)\s+"
    r"(?:cut|withdrawn|dropped|cancell?ed)\b"
    r"|\b(?:bid|buy)\s+(?:cut|withdrawn|dropped|cancell?ed)\b"
    r"|(?:no|do not|don't|never)\s+chas(?:e|es|ed|ing)\b)")
_KILL_PROSE = re.compile(r"^- Kill / invalidation:[ \t]*(.*)$")
# A kill clause about the committee's own orders, checkable only against the fills.
_PROCESS = re.compile(r"(?i)\b(?:process kill|buy(?:s|ing)?|bought|re-?buys?|re-?bought|sells?|selling|sold|"
                      r"added|average[ds]?[- ]up|fills?|filled|unfilled|unexecuted|executed|orders?|"
                      r"unordered|tickets?)\b")
# ... and the ones that fire when the order did NOT happen.
_NOT_DONE = re.compile(r"(?i)\b(?:unfilled|unexecuted|not executed|never fill(?:s|ed)?|not filled)\b")
# Kill clauses on a company event the sweep cannot read: a print (results, guidance, a reported figure), a filing
# (10-K, KAP, RNS, a regulator's notice) or a corporate commitment (a raise, a guarantee, a deal). Acronyms match
# in capitals only ('GM', 'SEC'); words in any case.
_KILL_EVENT = {
    "print": re.compile(r"\b(?:(?i:prints?|results?|earnings|reports?|reported|reporting|quarters?|quarterly|qtrs?|"
                        r"guid(?:e|es|ed|ance)|guide-?downs?|outlook|targets?|revenues?|sales|margins?|"
                        r"cash ?flow|backlog|bookings|order intake|impairments?|write-?downs?|beat|miss(?:es|ed)?)|"
                        r"Q[1-4]|[1-4]Q\d{0,4}|FQ[1-4]|[12]H\d{0,4}|H[12]|9M|FY\d{0,4}|EBITDA|EBIT|EPS|GM|FCF|"
                        r"CFO|CFFO|RPO|cRPO|ROTE|CET1|AISC|NRR)\b"),
    "filing": re.compile(r"\b(?:(?i:filings?|filed|prospectus|disclos\w*|announce\w*|notices?|ruling)|"
                         r"10-?[QK]|8-?K|20-?F|6-?K|S-[14]|14A|KAP|SPK|RNS|SEC|FDA|FTC|DOJ|SAMR|ASIC)\b"),
    "corporate commitment": re.compile(
        r"\b(?:(?i:commitments?|commit(?:s|ted)?|rights issue|capital increase|placement|raises?|equity|"
        r"converts?|convertibles?|dilut\w*|share count|issuance|buy-?backs?|dividends?|mergers?|acquisitions?|"
        r"takeover|tender|deals?|contracts?|agreements?|offtake|covenants?|cross-default|refinanc\w*|"
        r"debt-funded|net debt|guarantees?|capital markets day|investor day|signing|signed|unsigned)|"
        r"CMD|AGM)\b"),
}
# Sentences in the kill field that no event or price can fire: they confirm the call, gate a later entry, deny
# being a stop, state a cost or add a note. 'The call is wrong if ...' is a kill: it invalidates the call.
_NOT_KILL = re.compile(
    r"(?i)\b(?:stays|remains) right\b|\bis strengthened by\b|"
    r"\bonly becomes placeable\b|\blifts? (?:for review )?only (?:if|on|after|once)\b|\blong only if\b|"
    r"^re-?(?:open\w*|entry)\b.*\bonly\b|^upgrade to\b|^raise the ladder\b|"
    r"^(?:upside|positive)\s*:.*\b(?:add|revisit)\b|"
    r"\bnot (?:an invalidation|grounds to|a resting (?:bid|order))\b|\b(?:is|are) not an? (?:automatic )?buy\b|"
    r"\bdoes not (?:by itself )?flip\b|\bis a separate memo\b|^no price stop\b|"
    r"^(?:do not|don't|never) (?:short|chase)\b|^re-underwrite rather than chase\b|"
    r"^that would (?:cost|mean)\b|^the missed upside\b|"
    r"^(?:unverified|(?:process )?lesson|note)\s*:|^review (?:on )?\d{4}-\d{2}-\d{2}")
# ... or point to rules kept elsewhere ('see the Kill lines'). With a figure of its own the sentence is a kill.
_KILL_POINTER = re.compile(r"(?i)^[^\d]*\b(?:(?:see|are|is|by)\b[^\d]*\bkill (?:lines?|criteria)|"
                           r"triggers are in the stance)\b[^\d]*$")
# ... or call a level a prompt to look; it stays a kill when the level is written in a way the sweep can check.
_SOFT_STOP = re.compile(r"(?i)\bnot an? (?:loss|risk) limit\b")

# --- price and macro levels in the kill prose (kill_levels)
_MON_YEAR = r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[- ]\d{2,4}\s+"
# A yield of another country, or of the euro area: '10y' alone is the US one.
_NON_US = (r"(?:euro(?:[- ]?(?:area|zone))?|UK|British|German\w*|French|France|Ital(?:y|ian)|Spa(?:in|nish)|Swiss|"
           r"Japan(?:ese)?|Chin(?:a|ese)|Austral\w+|Canad\w+|Korean?|Indian?|Turk(?:ey|ish)|Brazil\w*)")
_BOND_WORD = r"(?:\s+(?:real|nominal|sovereign|government)\b)*"
_UST = r"(?i:\b(?:(?:US|UST|Treasury)\s+)?%d(?:y|yr|-year)\b)"
# How a clause writes a series, what to fetch for it, its label, and the unit its figure carries: '%' for a FRED
# series in percent ('bp' is 1/100 of it), or the '/unit' a commodity is quoted in. None in place of a series
# marks one with no free daily source, so it is named as unchecked and never read as the series it resembles.
_KILL_SERIES = [(re.compile(rx), sid, label, unit) for rx, sid, label, unit in (
    (r"(?i:\b(?:gilt|bund|JGB|OAT|BTP)s?\s+\d+(?:y|yr|-year)\b|\b\d+(?:y|yr|-year)\s+(?:(?:UK|German|Japanese)\s+)?"
     r"(?:gilt|bund|JGB|OAT|BTP)s?\b|\b" + _NON_US + _BOND_WORD + r"\s+(?:\d+(?:y|yr|-year)\b" + _BOND_WORD
     + r"|yields?\b)|\b\d+(?:y|yr|-year)\s+" + _NON_US + r"\b" + _BOND_WORD + r")",
     None, "non-US government yield", "%"),
    (r"(?i:" + _MON_YEAR + r"(?:WTI|brent|gold|silver|copper|henry hub)\b|\b(?:WTI|brent)\s+strip\b)",
     None, "one futures contract month", None),
    (r"(?i:\breal\s+(?:US\s+)?10(?:y|yr|-year)\b|\b10(?:y|yr|-year)\s+(?:US\s+)?(?:real|TIPS)\b|\breal yields?\b)",
     "FRED:" + _FRED["real_10y"], "US 10y real yield", "%"),
    (r"(?i:\b10(?:y|yr|-year)\s+(?:US\s+)?break-?evens?\b)",
     "FRED:" + _FRED["breakeven_10y"], "US 10y breakeven", "%"),
    (_UST % 2, "FRED:" + _FRED["ust_2y"], "US 2y yield", "%"),
    (_UST % 10 + r"|\^TNX\b", "FRED:" + _FRED["ust_10y"], "US 10y yield", "%"),
    (_UST % 30, "FRED:" + _FRED["ust_30y"], "US 30y yield", "%"),
    (r"\b(?:HY|(?i:high[- ]yield)) (?:OAS|(?i:spreads?))\b", "FRED:" + _FRED["hy_oas"], "HY OAS", "%"),
    (r"\bIG (?:OAS|(?i:spreads?))\b", "FRED:" + _FRED["ig_oas"], "IG OAS", "%"),
    (r"(?i:\bbroad (?:USD|dollar)\b)", "FRED:" + _FRED["dxy_broad"], "broad dollar index", None),
    (r"\bSahm\b", "FRED:" + _FRED["sahm"], "Sahm rule", None),
    (r"\bNFCI\b", "FRED:" + _FRED["nfci"], "NFCI", None),
    (r"\bDXY\b", "DX-Y.NYB", "DXY", None),
    (r"\bVIX\b", "^VIX", "VIX", None),
    (r"\bGC\b|(?i:\bgold\b)", "GC=F", None, "oz"),
    (r"(?i:\bsilver\b)", "SI=F", None, "oz"),
    (r"(?i:\bcopper\b)", "HG=F", None, "lb"),
    (r"\bWTI\b", "CL=F", None, "bbl"),
    (r"(?i:\bbrent\b)", "BZ=F", None, "bbl"),
    (r"(?i:\bhenry hub\b)", "NG=F", None, "mmbtu"))]
_ISO_CCY = ("USD|EUR|GBP|JPY|CHF|AUD|NZD|CAD|SEK|NOK|DKK|HKD|CNY|KRW|INR|TRY|ZAR|BRL|MXN|PLN|SGD|TWD")
_FX_PAIR = re.compile(rf"\b({_ISO_CCY})/?({_ISO_CCY})\b")
_SYMBOL_CLOSE = re.compile(r"\b[A-Z][A-Z0-9]{1,5}(?:\.[A-Z]{1,2})?(?=(?:\s+(?:weekly|daily))?[\s-]+clos(?:e|es|ing)\b)")
# Words that may stand between what a level is on and the level itself: 'gold sustained above', 'ACME weekly close <'.
_LEVEL_FILL = re.compile(
    r"(?i)(?:[\s*]|-(?=clos)|\([^()]*\)|\b(?:weekly|daily|close[sd]?|closing|prices?|stock|shares|yields?|spreads?|UST|"
    r"US|Treasury|Treasuries|crude|futures|spot|index|rule|inflation|is|at|a|the|week|trad(?:es|ing)|hold(?:s|ing)?|"
    r"[rd]e-?rates?|to|makes?|tak(?:es|ing)|posts?|prints?|"
    r"stays?|back|sustain(?:s|ed)?|falls?|drops?|rises?|moves?|goes|runs?|breaks?|gaps?|settles?|again)\b)*")
# What may stand before 'close' or 'price' when no ticker is named: then the level is on the entry's own ticker.
# After any other word ('urea price below', 'Acme weekly close below') it is on something else and stays unread.
_OWN_PRICE = re.compile(
    r"(?i)(?:(?:^|[,:(–—→]|\b(?:any|if|when|on|or|and|at|by|with|in|for|to|after|until|unless|once|either|one|first|"
    r"its|own|hard|stop|kill|exit|entry|held|post-print|means|while|a|an|the))[\s-]*"
    r"(?:(?:the|a|an)\s+)?(?:(?:weekly|daily)[\s-]+)?(?:close[sd]?|closing|price)|\b(?:the|its)\s+(?:stock|shares))\b")
_KILL_OP = {"≤": "<=", "<=": "<=", "<": "<", "≥": ">=", ">=": ">=", ">": ">", "below": "<", "under": "<", "less": "<",
            "lower": "<", "above": ">", "over": ">", "more": ">", "higher": ">"}
_OR_SIDE = r"\s*(?i:or\s+(below|under|less|lower|above|over|more|higher))\b"
_KILL_NUM = (r"\s*(?:~|(?i:about|around)\b)?\s*(US\$|HK\$|A\$|C\$|[$€£¥₩]|\b[A-Z]{3}(?=\s*~?\d))?\s*~?\s*" + _NUM
             + r"(?:\s*[-–]\s*" + _NUM + r")?")
# The figure may not go on ('200' of '2,000'), nor be an average's length ('close below 200-day') or a count.
_KILL_UNIT = (r"(?![\d,]*\d|\.\d)(?!\s*-?\s*(?i:d|days?|[DES]MA|weeks?|wks?|months?|quarters?|sessions?|sh|shares?|GW|MW)\b)"
              r"(?:\s*(%|bps?\b|bn\b|m\b|k\b|x\b)|(\s?/\s?[A-Za-z]+)|\s*" + _CCY_AFTER[:-1] + r")?")
# 'close <= $58', 'above 6.5%', 'at or below 135 USD', and 'reaches 82 EUR' or 'falls to 45-50p', whose side is read
# from the price at entry.
_KILL_LEVEL = re.compile(r"(?:(≤|<=|<|≥|>=|>)|\b(?:((?i:at or |at/))?((?i:below|under|above|over))|((?i:reach(?:es|ed)?|hits?|through|past|"
                         r"(?:falls?|drops?|rises?|runs?|re-?rates?) to))))"
                         + _KILL_NUM + _KILL_UNIT)
# '6.5% or more', 'a close of 58 USD or below'
_KILL_LEVEL_OR = re.compile(r"(?<![\w.,$€£¥₩<>=≤≥~-])" + _KILL_NUM + _KILL_UNIT + _OR_SIDE)
# Alternatives in one clause ('A, B, or C'); 'at or below' and '4.5% or more' are one level each.
_OR = re.compile(r"(?i),?\s+or\s+(?!(?:below|under|less|lower|above|over|more|higher)\b)")
_DATE_DMY = re.compile(r"\b(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* (20\d{2})\b")
_SUPERSEDE = re.compile(r"(?i)\bsupersed(?:es|e|ing)\b")


def _ticker_keys(tk):
    """Ways the Stance prose and the broker name one ticker: 'CAF.MC', 'CAF'; '0700.HK', '0700', '700';
    'GC=F', 'GC'; '000660.KS', its IBKR symbol 'HY9H'."""
    ks = {tk} | {ibkr for ibkr, yahoo in IBKR_YAHOO.items() if yahoo == tk}
    for sep in (".", "="):
        if sep in tk.rstrip(sep):
            base = tk.split(sep, 1)[0]
            ks.add(base)
            if base.isdigit():
                ks.add(base.lstrip("0") or "0")
    return ks


def _entry_tickers(e, book=None):
    """Tickers an entry speaks for. A book-level entry ('BOOK ...') speaks for the legs its stance names,
    read against the symbols in the fills (none without them)."""
    import fill_tags   # lazy: fill_tags -> adherence -> scorecard imports this module
    if (e.get("tickers") or "").upper().strip().startswith("BOOK"):
        known = {t.get("symbol") for t in (book or {}).get("trades") or [] if t.get("sec_type") == "STK"}
        return list(fill_tags.book_leg_dirs(e.get("tickers"), e.get("stance_raw"), known, None))
    return fill_tags.entry_tickers(e.get("tickers") or "")


def stance_levels(e, tickers):
    """Price levels written in the Stance sentence, for the sweep: any stance, any number of tickers.

    -> (levels, unread). `levels` are price-line dicts (the shape of a Trigger, flagged
    parsed_from_prose) with the matched `text`. Read: a buy-side level ('<=EUR70', '≤HK$27', '<= 60 USD',
    'at or below 142p', 'below 142p' as close < 142, 'sub-$95', 'at 8,500p or below'); an upside one only when
    written on a close ('GC weekly close >2450'; 'weekly' makes it a weekly-close line); and a band
    with no operator, with a currency sign ('$310-340', '¥21,000-24,000') or without one ('price 25-27',
    '925-960p'), returned with `band` [lo, hi] and no op or level, because which side it is on depends on the
    price at entry (resolve_band). A band with no currency sign must be narrow (top at most _BARE_BAND_MAX
    times the bottom) and not follow a date word or month, so dates, day spans and counts are not read.
    A date after 'after' / 'post' / 'not before' in the same ';' clause becomes the line's `after:`
    date. Skipped: a level after the word 'stop' (a stop, not an entry level), one whose clause says it
    was dropped (_DROPPED), a band its sentence rules out as a buy level (_band_ruled_out), and sizes
    (%, bn, m, k, x, bp, shares, lots, tickets, days; in a range the unit follows the top figure) and statistical
    thresholds ('HR ≤0.75', _STATISTIC). `unread` lists the mentions
    that could not be tied to a price: on a multi-ticker entry a level belongs to the ticker named last
    before it in the same clause, and one with no ticker before it is unread. In the ticker-led format,
    each clause belongs to its leading ticker. A currency that does not match how the ticker quotes is unread.
    What needs the closes (the side of a band, a figure far from the price) is place_levels' part."""
    s = e.get("stance_raw") or ""
    legs = entry_leg_texts(e)
    if not legs:
        if len(tickers) == 1:
            tickers = [ref_listing(e, tickers[0])]
        return _stance_levels(s, tickers)
    levels, unread = [], []
    for tk, text in legs.items():
        lines, gaps = _stance_levels(text, [tk])
        levels.extend(lines)
        unread.extend(gaps)
    return levels, unread


def _band_ruled_out(s, start, end):
    """Whether the sentence holding s[start:end] rules a band out as a buy level."""
    lo, hi = 0, len(s)
    for b in _SENTENCE_BREAK.finditer(s):
        if b.end() <= start:
            lo = b.end()
        elif b.start() >= end:
            hi = b.start()
            break
    return bool(_BAND_RULED_OUT_BEFORE.search(s[lo:start]) or _BAND_RULED_OUT_AFTER.search(s[end:hi]))


def _is_statistic(before, text, tickers):
    """Whether the unsigned figure `text` is a threshold on the statistic that ends `before`."""
    m = _STATISTIC.search(before)
    return bool(m) and "close" not in text and not any(m.group(1) in _ticker_keys(t) for t in tickers)


def _stance_levels(s, tickers):
    found = []
    series_of = lambda period: "weekly-close" if (period or "").lower() == "weekly" else "close"
    for m in _STANCE_LEVEL.finditer(s):
        period, on_close, op_raw, sym, num, after_ccy = m.groups()
        if op_raw in (">", ">=") and not on_close:
            continue   # '>=' outside a close is a condition on something else ('GM>=0', 'cash >=$15/sh')
        op = _LEVEL_OP.get(op_raw.lower(), op_raw)
        found.append((m, sym, after_ccy, op, series_of(period), float(num.replace(",", "")), None))
    for m in _STANCE_OR_BELOW.finditer(s):
        period, _, sym, num, after_ccy = m.groups()
        found.append((m, (sym or "").strip() or None, after_ccy, "<=", series_of(period),
                      float(num.replace(",", "")), None))
    for m in _STANCE_BAND.finditer(s):
        lo, hi = sorted(float(x.replace(",", "")) for x in (m.group(2), m.group(3)))
        found.append((m, m.group(1), None, None, "close", None, [lo, hi]))
    for m in _STANCE_BARE_BAND.finditer(s):
        lo, hi = sorted(float(x.replace(",", "")) for x in (m.group(2), m.group(3)))
        if lo <= 0 or hi == lo or hi > _BARE_BAND_MAX * lo or _DATE_WORD.search(s[:m.start()]):
            continue
        found.append((m, m.group(1), m.group(4), None, "close", None, [lo, hi]))
    levels, unread = [], []
    for m, sym, after_ccy, op, series, level, band in sorted(found, key=lambda f: f[0].start()):
        if re.search(r"stop[\w\- ]{0,20}$", s[:m.start()], re.I):
            continue
        text = m.group(0).strip()
        lo = s.rfind(";", 0, m.start()) + 1
        hi = s.find(";", m.end())
        clause = s[lo:hi if hi >= 0 else len(s)]
        if _DROPPED.search(clause):
            continue
        if band and _band_ruled_out(s, m.start(), m.end()):
            continue
        if not (sym or after_ccy) and _is_statistic(s[:m.start()], text, tickers):
            continue
        tk = tickers[0] if len(tickers) == 1 else None
        if tk is None and tickers:
            best = -1
            for t in tickers:
                for k in _ticker_keys(t):
                    for km in re.finditer(r"(?<![A-Za-z0-9.])" + re.escape(k) + r"(?![A-Za-z0-9])", s[lo:m.start()]):
                        if km.start() > best:
                            best, tk = km.start(), t
        if tk is None:
            unread.append(f"{text}: not tied to one ticker")
            continue
        code = after_ccy if after_ccy not in (None, "p") else sym
        if after_ccy == "p":
            ccy = "GBp"
        elif code in _SYM_CCY:
            ccy = _SYM_CCY[code]
        elif code:
            ccy = {"GBX": "GBp", "RMB": "CNY"}.get(code, code)
        else:
            ccy = quote_units(tk)
        if quote_units(tk) and not ccy_matches(ccy, tk):
            unread.append(f"{text}: {tk} quotes in {_quote_label(tk)}, the level is in {ccy}; not converted")
            continue
        am = _AFTER_DATE.search(clause)
        after = None
        if am:
            try:
                after = datetime.date.fromisoformat(am.group(1)).isoformat()
            except ValueError:
                after = None
        ln = {"kind": "price", "ticker": tk, "series": series, "op": op, "level": level, "ccy": ccy, "token": None,
              "after": after, "parsed_from_prose": True, "text": text}
        if band:
            ln["band"] = band
        else:
            ln["raw"] = _line_raw(ln)
        if band or ln["raw"] not in {x.get("raw") for x in levels}:
            levels.append(ln)
    return levels, unread


def _line_raw(ln):
    unit = "%" if ln.get("unit") == "%" else f" {ln['ccy']}" if ln["ccy"] else ""
    return (f"{ln.get('label') or ln['ticker']} {ln['series']} {ln['op']} {ln['level']:g}{unit}"
            + (f" | after: {ln['after']}" if ln.get("after") else ""))


def resolve_band(ln, ref):
    """Give a Stance band its side from the price at entry `ref`: wholly below it is a buy zone (close <=
    the top), wholly above it an upside level (close >= the bottom); a band the price already sat in
    counts as reached at its top. Lines that are not bands are returned unchanged."""
    if not ln.get("band"):
        return ln
    lo, hi = ln["band"]
    op, level = (">=", lo) if ref is not None and lo > ref else ("<=", hi)
    out = dict(ln, op=op, level=level)
    out["raw"] = _line_raw(out)
    return out


def split_factor(closes, day):
    """Product of split ratios dated after `day` on a closes Series fetched from traded_history (its attrs
    carry the series' Stock Splits); 1.0 when it carries none or `closes` is None."""
    if closes is None:
        return 1.0
    return split_factor_after(split_events(closes), day)


def on_closes_basis(ln, closes, written):
    """Price line `ln`, written on `written` (date), put on the share basis of `closes`: Yahoo restates
    earlier closes for every later split, so a typed level or band is divided by the split ratios dated
    after `written`. A yield, spread or index line (`label` / `unit`) is left as written. Returns a copy;
    `written_level` / `written_band` keep the typed values and `split_factor` marks it adjusted, so a
    second call leaves it unchanged."""
    if not isinstance(ln, dict) or ln.get("kind") != "price" or ln.get("label") or ln.get("unit"):
        return ln
    if ln.get("split_factor") is not None:
        return ln
    ln = _level_in_quote_units(ln, closes)
    factor = split_factor(closes, written)
    if factor == 1.0:
        return ln
    out = dict(ln)
    if ln.get("level") is not None:
        out["written_level"] = ln["level"]
        out["level"] = ln["level"] / factor
    if ln.get("band"):
        out["written_band"] = list(ln["band"])
        out["band"] = [x / factor for x in ln["band"]]
    out["split_factor"] = factor
    if "raw" in out:
        out["raw"] = _line_raw(out)
    return out


def place_levels(lines, closes, entry_d):
    """Lines read from prose (stance_levels, kill_levels) ready for eval_price_line, for the sweep and the
    digest alike: each line written before a later split is put on the closes' share basis, each band gets
    its side (resolve_band), a figure outside 0.3x-3x of the price at entry is
    dropped (it is about something else, 'JKM-HH<$9' on a $284 stock; not so for a yield, a spread or an
    index, whose line carries a `label` and can move that far) and repeats are dropped. `closes(ticker) -> Series |
    None`. The price at entry is the first close on or after `entry_d`; before one exists (an entry
    logged at a weekend) it is the last close known."""
    out = []
    for ln in lines:
        s = closes(ln["ticker"])
        s = s.dropna() if s is not None else None
        ref = None
        if s is not None and len(s):
            since = s[s.index >= pd.Timestamp(entry_d)]
            ref = float(since.iloc[0] if len(since) else s.iloc[-1])
        ln = on_closes_basis(ln, s, entry_d)
        ln = resolve_band(ln, ref)
        if (ref is not None and not ln.get("label") and not _currency_gap(ln, s)
                and not 0.3 * ref <= ln["level"] <= 3.0 * ref):
            continue
        if ln["raw"] not in {x["raw"] for x in out}:
            out.append(ln)
    return out


def kill_prose(text):
    """The '- Kill / invalidation:' sentence of an entry's text, with any indented continuation lines."""
    out, on = [], False
    for ln in (text or "").splitlines():
        m = _KILL_PROSE.match(ln)
        if m:
            out, on = [m.group(1).strip()], True
        elif on and ln.startswith("  "):
            out.append(ln.strip())
        elif on:
            break
    return " ".join(x for x in out if x)


def _kill_sentences(kill_text):
    parts = re.split(r";|\.\s|\n", re.sub(r"[*_`]", "", kill_text or ""))
    return [p for p in (re.sub(r"^(?:-\s+)+", "", x.strip(" .")) for x in parts) if p]


def _is_kill(sentence):
    return not (_NOT_KILL.search(sentence) or _KILL_POINTER.search(sentence)
                or (_SOFT_STOP.search(sentence) and not _KILL_LEVEL.search(sentence)))


def _kill_clauses(kill_text):
    return [p for p in _kill_sentences(kill_text) if _is_kill(p)]


def not_kills(kill_text):
    """Sentences of the kill field that are not kills (_NOT_KILL, _KILL_POINTER, _SOFT_STOP). No check reads them
    and they never hold back `expired`; the row lists them, so a sentence wrongly left out can be seen."""
    return [p for p in _kill_sentences(kill_text) if not _is_kill(p)]


def _level_subject(left, tickers):
    """What a level is on, read from the words before it: a dict with `ticker` (plus `label` / `unit` for a macro
    or market series), a dict with only `gap` when it is named but cannot be checked, or None when `left` does
    not end in a price or a series. Only filler words (_LEVEL_FILL) may stand between the two, so a figure on
    anything else in the clause ('net cash below $600M') is never taken for a price."""
    def names(rx):
        return next((m for m in rx.finditer(left) if _LEVEL_FILL.fullmatch(left, m.end())), None)

    for rx, sid, label, unit in _KILL_SERIES:
        if names(rx):
            return {"ticker": sid, "label": label, "unit": unit} if sid else {"gap": f"no daily source for {label}"}
    m = names(_FX_PAIR)
    if m and m.group(1) != m.group(2):
        return {"ticker": f"{m.group(1)}{m.group(2)}=X"}
    for keys, tk in [(_ticker_keys(t), t) for t in tickers] + [({k}, t) for k, t in IBKR_YAHOO.items()]:
        if any(k in left and names(re.compile(r"(?<![A-Za-z0-9.])" + re.escape(k) + r"(?![A-Za-z0-9])")) for k in keys):
            return {"ticker": tk}
    m = names(_SYMBOL_CLOSE)
    if m and is_plausible_ticker(m.group(0)):
        return {"ticker": m.group(0)}
    if names(_OWN_PRICE):
        return {"ticker": tickers[0]} if len(tickers) == 1 else {"gap": "not tied to one ticker"}
    return None


def _fragment_levels(frag, tickers, after):
    """Price and macro levels in one alternative of a kill clause, as price-line dicts (the shape of a Kill line
    plus `text`, and `gap` for one that is named but cannot be checked)."""
    found = []
    for m in _KILL_LEVEL.finditer(frag):
        sign, at, word, reach, sym, lo, hi, scale, per, after_ccy = m.groups()
        op = None if reach else _KILL_OP[(sign or word).lower()] + ("=" if at else "")
        found.append((m, op, sym, lo, hi, scale, per, after_ccy))
    for m in _KILL_LEVEL_OR.finditer(frag):
        sym, lo, hi, scale, per, after_ccy, side = m.groups()
        if not any(f[0].start() < m.end() and m.start() < f[0].end() for f in found):
            found.append((m, _KILL_OP[side.lower()] + "=", sym, lo, hi, scale, per, after_ccy))
    out, prev = [], 0
    for m, op, sym, lo, hi, scale, per, after_ccy in sorted(found, key=lambda f: f[0].start()):
        left, prev = frag[prev:m.start()], m.end()
        subj = _level_subject(left, tickers)
        if subj is None:
            continue
        weekly = re.search(r"(?i)\bweekly\b|\ba week\b", left) or re.match(r"(?i)\s*weekly\b", frag[m.end():])
        ln = {"kind": "price", "op": op, "ccy": None, "token": None, "after": after, "parsed_from_prose": True,
              "series": "weekly-close" if weekly else "close",
              "text": (left + m.group(0)).strip()[-60:], **subj}
        nums = sorted(float(x.replace(",", "")) for x in (lo, hi) if x)
        if ln.get("unit") == "%":
            if per or after_ccy or sym or scale not in (None, "%", "bp", "bps"):
                continue
            nums = [x / 100 for x in nums] if scale in ("bp", "bps") else nums
        elif "ticker" in ln:
            if scale or (per and per.strip(" /").lower() not in (ln.get("unit"), "b" if ln.get("unit") == "bbl" else None)):
                continue   # a ratio, a total or a price per something else ('$412/st'), not this price
            code = after_ccy or (sym or "").strip()
            ccy = "GBp" if code == "p" else {"GBX": "GBp", "RMB": "CNY"}.get(code, _SYM_CCY.get(code, code))
            ln["ccy"] = ccy or (None if ln.get("label") else quote_units(ln["ticker"]))
            if quote_units(ln["ticker"]) and not ccy_matches(ln["ccy"], ln["ticker"]):
                ln["gap"] = f"{ln['ticker']} quotes in {_quote_label(ln['ticker'])}, the level is in {ccy}; not converted"
        if op is None:
            ln["band"], ln["level"] = [nums[0], nums[-1]], None
        else:
            ln["level"] = nums[-1] if op[0] == "<" else nums[0]
            if "gap" not in ln:
                ln["raw"] = _line_raw(ln)
        out.append(ln)
    return out


def kill_levels(kill_text, tickers):
    """Price and macro levels written in the kill prose, whatever else its clauses hold.

    -> [{clause, levels, unread}]. `levels` holds one list per alternative of the clause ('A, B, or C'); the
    levels inside one alternative ('10y above 5% with VIX above 30') must all be reached for it to have fired.
    `unread` lists the alternatives of an 'or' clause that hold no level. A level is read only straight after
    what it is on (_level_subject): the entry's own close or price, a ticker, an FX pair, or a series in
    _KILL_SERIES. A date after 'after' / 'post' / 'not before' in the same alternative is the line's `after`."""
    return [k for k in (_clause_levels(c, tickers) for c in _kill_clauses(kill_text)) if k["levels"]]


def _clause_levels(clause, tickers):
    """One clause in the shape kill_levels returns, kept when it holds no level."""
    parts = _OR.split(clause)
    levels, unread = [], []
    for part in parts:
        m = _AFTER_DATE.search(part)
        after = next((d.isoformat() for d in _clause_dates(m.group(1))), None) if m else None
        for frag in re.split(r",\s+", part):
            got = _fragment_levels(frag, tickers, after)
            if got:
                levels.append(got)
            elif len(parts) > 1 and frag.strip():
                unread.append(frag.strip())
    return {"clause": clause, "levels": levels, "unread": unread}


def _own_listing(e, tickers):
    """On an entry of one name, a level on its own close is on the listing the Ref-price is quoted on
    (ref_listing), as stance_levels reads the Stance."""
    return [ref_listing(e, tickers[0])] if len(tickers) == 1 else tickers


_STOP_ROW = re.compile(r"^\|\s*(?:Hard )?Stop\s*\|([^|]+)\|", re.I)
_HARD_STOP = re.compile(r"^- (Hard stop(?: once filled)?):\s*(.+)", re.I)


def _standalone_stops(text, tickers):
    if len(tickers) != 1:
        return []
    out = []
    for line in (text or "").splitlines():
        line = line.replace("*", "")
        row, bullet = _STOP_ROW.match(line), _HARD_STOP.match(line)
        if not (row or bullet):
            continue
        # A Stop cell can continue with re-entry instructions; only its first sentence is the stop.
        body = bullet[2] if bullet else row[1].strip()
        first = re.split(r"\.\s+", body, maxsplit=1)[0]
        source = f"{bullet[1]}: {first}" if bullet else first
        out.extend(dict(group, stop_text=source) for group in kill_levels(first, tickers))
    return out


def entry_kill_levels(e, text, tickers):
    """Kill / invalidation field, or explicit standalone stops on records without that field."""
    own = _own_listing(e, tickers)
    prose = kill_prose(text)
    return kill_levels(prose, own) if prose else _standalone_stops(text, own)


def unparsed_levels(e, tickers):
    """Levels in the Trigger / Kill lines the line grammar refuses ('ACME weekly close < 50 USD -> EXIT'), read as
    the kill prose is.

    -> (triggers, kills, unread). `triggers` are price lines for place_levels, `kills` are kill_levels groups that
    carry the whole line as `kill_line`, and `unread` is [{kind, line, reason}]: a line with no level that can be
    read, or a part of one (a clause or an 'or' alternative) that compares a figure not tied to a price."""
    tickers = _own_listing(e, tickers)
    triggers, kills, unread = [], [], []
    for x in (e.get("v2") or {}).get("unparsed", []):
        kind, raw = x["kind"], x["raw"]
        failed = f"the {kind.capitalize()} line does not parse"
        event = raw.lower().startswith("event:")
        groups = [] if event else [_clause_levels(c, tickers) for c in _kill_sentences(raw)]
        if not any(g["levels"] for g in groups):
            unread.append({"kind": kind, "line": raw,
                           "reason": failed + ("" if event else " and no price level in it can be read")})
            continue
        for g in groups:
            unread += [{"kind": kind, "line": part, "reason": f"{failed} and this part is not tied to a price"}
                       for part in (g["unread"] if g["levels"] else [g["clause"]]) if _KILL_LEVEL.search(part)]
            if kind == "kill":
                if g["levels"]:
                    kills.append(dict(g, kill_line=raw))
                continue
            for alt in g["levels"]:
                gap = next((ln["gap"] for ln in alt if ln.get("gap")), None)
                if gap or len(alt) > 1:
                    unread.append({"kind": kind, "line": " with ".join(ln.get("raw") or ln["text"] for ln in alt),
                                   "reason": gap or f"{failed} and needs several levels at once"})
                else:
                    triggers.append(dict(alt[0], trigger_line=raw))
    return triggers, kills, unread


def unwatched_entry(e, text, groups):
    """Report what remains unchecked on an incomplete record, even when its price stop is readable."""
    if e.get("stop_only"):
        return {"kind": "entry", "line": "nonstandard decision heading",
                "reason": "only the explicit price stop is watched; other conditions need manual review"}
    v2 = e.get("v2") or {}
    if (e.get("outcome_raw") is not None or groups or kill_prose(text) or v2.get("kills")
            or any(x["kind"] == "kill" for x in v2.get("unparsed", []))):
        return None
    return {"kind": "entry", "line": "no Outcome line, Kill line or Kill / invalidation sentence",
            "reason": "the record is incomplete; a stop written elsewhere in it is not read"}


def process_clauses(kill_text):
    """Clauses of the kill prose that are rules about orders (buying before a gate, a re-buy, an
    unfilled sell): only the fills can say whether one fired."""
    return [p for p in _kill_clauses(kill_text) if _PROCESS.search(p)]


def _clause_dates(text):
    out = []
    for m in _ISO_DATE.finditer(text):
        try:
            out.append(datetime.date.fromisoformat(m.group(1)))
        except ValueError:
            pass
    for d, mon, y in _DATE_DMY.findall(text):
        try:
            out.append(datetime.datetime.strptime(f"{d} {mon} {y}", "%d %b %Y").date())
        except ValueError:
            pass
    return out


def event_kills(kill_text, asof_d):
    """Clauses of the kill prose on a print, a filing or a corporate commitment (_KILL_EVENT), other than
    the order rules process_clauses takes. -> [{text, kinds, date, status}]: `date` is the latest date the
    clause writes (ISO or '31 Jan 2027'), `status` 'ahead' when that date is after `asof_d` (the kill can
    still fire), 'due' when it has passed, 'undated' when it writes none. The sweep cannot read a print
    or a filing, so a person checks each one."""
    out = []
    for p in _kill_clauses(kill_text):
        if _PROCESS.search(p):
            continue
        kinds = [k for k, rx in _KILL_EVENT.items() if rx.search(p)]
        if not kinds:
            continue
        dates = _clause_dates(p)
        last = max(dates) if dates else None
        out.append({"text": p, "kinds": kinds, "date": last.isoformat() if last else None,
                    "status": "undated" if last is None else ("ahead" if last > asof_d else "due")})
    return out


@functools.lru_cache(maxsize=4096)
def _supersede_segments(text):
    """(verb, rest of its sentence) for each 'supersede(s)' in a text not preceded by 'not' / 'no'."""
    out = []
    for m in _SUPERSEDE.finditer(text):
        if re.search(r"(?:\bnot|n't|\bno)\s+$", text[max(0, m.start() - 12):m.start()], re.I):
            continue
        out.append((m.group(0), re.split(r"\.\s|;|\n", text[m.start():m.start() + 240])[0]))
    return tuple(out)


def superseded_by(dec_id, tickers, later):
    """Later entries that replace this one. `later` = [(id, text, tickers)] logged after it.

    -> [{id, how, text}]: how 'named' when the later entry writes 'supersedes <this id>' (a list of ids
    after the verb counts), 'named-in-part' when words come between ('supersedes the re-entry clause
    of <id>'), 'same-tickers' when it is on exactly the same tickers without naming this entry.
    'does not supersede' / 'no ... supersede' is ignored."""
    out = []
    for lid, text, ltk in later:
        how, snip = None, None
        for verb, seg in _supersede_segments(text or ""):
            km = re.search(re.escape(dec_id) + r"(?![\d-])", seg)   # 'DEC-77' is not named by 'DEC-779'
            if km is None:
                continue
            k = km.start()
            gap = seg[len(verb):k]
            kind = ("named" if re.fullmatch(r"[\s*_`,]*(?:(?:DEC-\d{8}-\d{6}|DEC-\d{3,}|and)[\s*_`,]*)*", gap)
                    else "named-in-part")
            if how != "named":
                how, snip = kind, seg[:k + len(dec_id)].strip(" *")
        if how is None and tickers and set(ltk) == set(tickers):
            how = "same-tickers"
        if how:
            out.append({"id": lid, "how": how, **({"text": snip} if snip else {})})
    return out


def entry_fills(tickers, book, start, end):
    """Stock orders on the entry's tickers from `start` to `end` (ISO dates, inclusive), one row per
    broker order: {date, symbol, side, qty, price (size-weighted), currency}. `book["trades"]` holds
    records in the portfolio_data/trades.csv schema; a fill matches a ticker by its symbol or its
    Yahoo symbol ('SEML' and 'SEML.MI' both match 'SEML.L')."""
    keys = set().union(*(_ticker_keys(t) for t in tickers)) if tickers else set()
    groups = {}
    for i, t in enumerate(book.get("trades") or []):
        day = str(t.get("trade_time") or "")[:10]
        if (t.get("sec_type") != "STK" or t.get("side") not in ("BUY", "SELL") or not day
                or not start <= day <= end or not ({t.get("symbol"), t.get("yahoo")} & keys)):
            continue
        groups.setdefault(t.get("order_id") if t.get("order_id") not in (None, "") else f"_fill{i}", []).append(t)
    out = []
    for fills in groups.values():
        first = min(fills, key=lambda f: str(f["trade_time"]))
        qty = sum(float(f.get("size") or 0) for f in fills)
        px = (sum(float(f.get("size") or 0) * float(f.get("price") or 0) for f in fills) / qty) if qty else None
        out.append({"date": str(first["trade_time"])[:10], "symbol": first.get("symbol"), "side": first["side"],
                    "qty": round(qty, 6), "price": None if px is None else round(px, 4),
                    "currency": first.get("currency")})
    out.sort(key=lambda o: (o["date"], o["symbol"] or ""))
    return out


def entry_held(tickers, book):
    """Lines of the newest positions snapshot on the entry's tickers: [{symbol, qty, date}]."""
    rows = [p for p in (book.get("positions") or []) if p.get("date")]
    if not rows or not tickers:
        return []
    last = max(str(p["date"]) for p in rows)
    keys = set().union(*(_ticker_keys(t) for t in tickers))
    return [{"symbol": p.get("symbol"), "qty": None if p.get("qty") is None else float(p["qty"]), "date": last}
            for p in rows
            if str(p["date"]) == last and ({p.get("symbol"), p.get("yahoo")} & keys)]


def _stance_fields(e):
    legs = entry_leg_stances(e)
    return {"stance": None, "leg_stances": legs} if legs else {"stance": graded_stance(e.get("stance_raw"))}


def _stance_label(row):
    legs = row.get("leg_stances") or {}
    return " · ".join(f"{tk} {token or 'no stance'}" for tk, token in legs.items()) or row.get("stance") or ""


def checked_outcome(kills, triggers, kill_hit, levels, superseders, events, overdue, horizon_days, elapsed, stance, reasons,
                    *, leg_stances=None):
    """The sweep's proposal once every check has run. `reasons` already holds every finding that stands
    in the way of `expired`. Order: killed > triggered (or price-hit-unconfirmed) > kill-hit-unconfirmed from
    a level in the kill prose (`kill_hit`; a proposed token only, never a closing Outcome) >
    price-hit-unconfirmed from a Stance level > superseded:<id> named by a later entry > open (Review-by not
    reached, or a dated Trigger/Kill event line or event kill clause still ahead) > review (a finding needs a
    read) > expired."""
    base = propose_outcome(kills, triggers)
    if base != "open":
        return base
    if kill_hit:
        return "kill-hit-unconfirmed"
    if any(x.get("fired") for x in levels):
        return "price-hit-unconfirmed"
    named = [s for s in superseders if s["how"] == "named"]
    if named:
        return f"superseded:{named[0]['id']}"
    if not overdue or any(ev["status"] == "ahead" for ev in events):
        return "open"
    if reasons:
        return "review"
    if horizon_days:
        if elapsed:
            return "expired"
        reasons.append("Horizon-days still running")
        return "review"
    if all(token in _WAITING for token in (leg_stances or {None: stance}).values()):
        return "expired"
    label = _stance_label({"stance": stance, "leg_stances": leg_stances or {}})
    reasons.append(f"{label or 'no'} stance with no Horizon-days: grade it (scorecard) rather than expire it")
    return "review"


def _line_observations(ln, s, start_d, asof_d):
    """The closes eval_price_line sees for this line, from start_d to asof_d, turned into weekly closes
    when the line is a weekly-close line."""
    if s is None:
        return pd.Series(dtype=float)
    t = s.dropna()
    t = t[(t.index >= pd.Timestamp(start_d)) & (t.index <= pd.Timestamp(asof_d))]
    if ln["series"] == "weekly-close" and len(t):
        t = weekly_closes(t, asof_d)
    return t


def _hit_after_check(ln, s, entry_d, asof_d, checked_d, r):
    """The hit in `r` is on or before checked_d: return the evaluation of the first crossing anew after
    the check (not fired when the level never cleared and crossed again), plus the old hit's date/close."""
    old = {"first_date": r["first_date"], "close": r["close"]}
    after = ln.get("after")
    start = max(entry_d, datetime.date.fromisoformat(after)) if after else entry_d
    full = _line_observations(ln, s, start, asof_d)
    pre = full[full.index <= pd.Timestamp(checked_d)]
    state_hit = bool(len(pre)) and bool(_OPS[ln["op"]](pre.iloc[-1], ln["level"]))
    if state_hit:
        clears = full[(full.index > pd.Timestamp(checked_d)) & ~_OPS[ln["op"]](full, ln["level"])]
        if not len(clears):
            return {**r, "fired": False, "first_date": None, "close": None}, old
        again = eval_price_line(ln, s, clears.index[0].date(), asof_d)
    else:
        again = eval_price_line(ln, s, checked_d + datetime.timedelta(days=1), asof_d)
    if again.get("gap") or again.get("fired"):
        return again, old
    return {**r, "fired": False, "first_date": None, "close": None}, old


def _kill_near(ln, closes, entry_d, asof_d, near):
    pct, since = near
    start = max(entry_d, datetime.date.fromisoformat(ln["after"])) if ln.get("after") else entry_d
    closes = closes.loc[closes.index >= pd.Timestamp(start)]

    def approaching(day):
        last, dist = _distance_pct(ln, closes, day)
        return dist is not None and round(abs(dist), 10) <= pct and not _OPS[ln["op"]](last, ln["level"])

    if approaching(asof_d):
        return {"near_new": since is None or not approaching(since)}
    return {}


def _read_level(ln, closes, entry_d, asof_d, kill=False, checked=None, near=None):
    """Row item for a level read from prose and placed (place_levels). A kill level already past on the
    entry date was known when it was written, so it fires only once the price has come back and crosses
    it again; until then the item carries `at_entry`. A kill level reached on or before the check date
    recorded in an open Outcome line is suppressed the same way: it is reached again only by a crossing
    anew after the check, and until then the item carries `prior_hit` and `checked_on`."""
    s = closes(ln["ticker"])
    r = eval_price_line(ln, s, entry_d, asof_d)
    at_entry = kill and r["first_date"] == entry_d.isoformat()
    prior_hit, checked_used = None, None
    if kill and checked is not None and entry_d <= checked <= asof_d:
        checked_used = checked
    if (checked_used is not None and r.get("fired") and r["first_date"]
            and r["first_date"] <= checked_used.isoformat()):
        r, prior_hit = _hit_after_check(ln, s, entry_d, asof_d, checked_used, r)
        at_entry = False
    elif at_entry:
        c = s.dropna()
        back = c[(c.index > pd.Timestamp(entry_d)) & ~_OPS[ln["op"]](c, ln["level"])]
        again = eval_price_line(ln, s, back.index[0].date(), asof_d) if len(back) else r
        if again["fired"] and again is not r:
            r, at_entry = again, False
    last, dist = (None, None) if r.get("gap") else _distance_pct(ln, s, asof_d)
    item = {"line": ln["text"] if r.get("gap", "") and r["gap"].startswith("currency mismatch") else ln["raw"],
            "text": ln["text"], "fired": r["fired"], "first_date": r["first_date"],
            "close": r["close"], "last_close": rnd4(last), "distance_pct": rnd4(dist)}
    if ln.get("trigger_line"):
        item["trigger_line"] = ln["trigger_line"]
    if checked_used is not None:
        item["checked_on"] = checked_used.isoformat()
    if prior_hit is not None:
        item["prior_hit"] = prior_hit
    if at_entry:
        item["at_entry"] = True
    if r.get("gap") or r["fired"] is None:
        item["gap"] = r.get("gap") or "evaluation unavailable"
    elif near is not None and not r["fired"] and not r.get("pending") and not r.get("inactive_until"):
        item.update(_kill_near(ln, s, entry_d, asof_d, near))
    return item


def _evaluate_kill_levels(groups, kills, closes, entry_d, asof_d, checked=None, near=None):
    """Evaluate each alternative separately. A Kill line takes precedence over matching prose; one that does not
    parse comes as a group with `kill_line`, ahead of the prose in `groups`."""
    def key(ln):
        # Pence and pound spellings can restate each other, but a dollar level cannot restate a pound level.
        ticker = ln.get("ticker")
        level, unit = ln["level"], ln["ccy"]
        if unit is None and ticker and not ln.get("gap") and not ln.get("label"):
            unit = quote_units(ticker) or quote_units(ticker, closes(ticker))
        if unit in ("GBp", "GBX") and level is not None:
            level, unit = round(level / 100, 6), "GBP"
        return ticker or ln.get("text"), ln["series"], (ln["op"] or "")[:1], level, unit

    ruled = {key(k) for k in kills if k["kind"] == "price"}
    rows = []
    for k in groups:
        for alt in k["levels"]:
            if all(key(ln) in ruled for ln in alt):
                continue
            if (k.get("kill_line") or k.get("stop_text")) and len(alt) == 1:
                ruled.add(key(alt[0]))
            items = []
            for ln in alt:
                placed = [] if ln.get("gap") else place_levels([ln], closes, entry_d)
                items.append(_read_level(placed[0], closes, entry_d, asof_d, kill=True, checked=checked,
                                         near=near if k.get("kill_line") else None)
                             if placed else
                             {"line": ln.get("raw") or ln["text"], "text": ln["text"], "fired": None,
                              "gap": ln.get("gap") or "far from the price at entry"})
            bad = [x for x in items if x.get("gap")]
            clear = [x for x in items if x["fired"] is False]
            status = ("checked" if clear and all(x.get("prior_hit") for x in clear) else "clear" if clear
                      else "unread" if bad else "at-entry" if all(x.get("at_entry") for x in items)
                      else "reached")
            rows.append({"clause": k["clause"], "status": status, "levels": items,
                         **{name: k[name] for name in ("kill_line", "stop_text") if name in k}})
    return rows


def evaluate_entry(e, asof, closes_fn=_fetch_closes, text=None, later=(), book=None, amounts=True, near=None):
    """Sweep row for one parsed entry. `closes_fn(ticker, start_date) -> Series` is injectable.

    `text` is the entry's markdown (for its kill prose), `later` the entries logged after it as
    [(id, text, tickers)], `book` the fills as {"trades": [records], "positions": [records],
    "through": "YYYY-MM-DD" | None} in the portfolio_data schemas, or None when no fills were read
    (then `expired` is never proposed: whether the call was acted on is unknown). With `amounts`
    False the reasons name an order by date and side only, never its size or price (the digest)."""
    asof_d = datetime.date.fromisoformat(asof)
    entry_d = datetime.date.fromisoformat(e["date"])
    rb = e.get("review_by")
    rb_d = review_date(e)
    overdue = bool(rb_d and rb_d <= asof_d)
    v2 = e.get("v2") or {}
    hz = v2.get("horizon_days")
    elapsed = bool(hz and entry_d + datetime.timedelta(days=hz) <= asof_d)
    cache, errs = {}, []

    def closes(tk):
        if tk not in cache:
            cache[tk] = safe(lambda: closes_fn(tk, entry_d), f"{tk} price fetch", errs)
        return cache[tk]

    def run(lines):
        out = []
        for ln in lines:
            if ln["kind"] != "price":
                continue
            s = closes(ln["ticker"])
            ln = on_closes_basis(ln, s, entry_d)
            r = eval_price_line(ln, s, entry_d, asof_d)
            if r["fired"] is None and r["gap"] is None:
                r["gap"] = "evaluation unavailable"
            if ln.get("token"):
                r["token"] = ln["token"]
            if ln.get("requires"):
                r["requires"] = ln["requires"]
            out.append(r)
        return out

    trig, kill = run(v2.get("triggers", [])), run(v2.get("kills", []))
    stances = _stance_fields(e)
    stance, legs = stances["stance"], stances.get("leg_stances")
    tickers = list(legs) if legs else _entry_tickers(e, book)
    reasons = [f"{x['line']}: not evaluated ({x['gap']})" for x in trig + kill if x.get("gap")]
    odd_triggers, odd_kills, unchecked = unparsed_levels(e, tickers)
    groups = entry_kill_levels(e, text, tickers)
    if incomplete := unwatched_entry(e, text, groups):
        unchecked.append(incomplete)
    reasons += [f"{x['line']}: not evaluated ({x['reason']})" for x in unchecked]

    kill_text = kill_prose(text)
    read = {k["clause"]: k["unread"] for k in groups}
    checked = outcome_checked_date(e.get("outcome_raw"))
    kill_lv = _evaluate_kill_levels(odd_kills + groups, v2.get("kills", []), closes, entry_d, asof_d,
                                    checked=checked, near=near)
    for row in kill_lv:
        hits = " and ".join(f"{x['line']} on {x['first_date']} at {x['close']:g}" for x in row["levels"] if x["fired"])
        if row["status"] == "reached":
            reasons.append(f"kill level reached: {hits}; conditions in the sentence are not checked")
        elif row["status"] == "checked":
            was = " and ".join(f"{x['line']} on {x['prior_hit']['first_date']} at {x['prior_hit']['close']:g}"
                                for x in row["levels"] if x.get("prior_hit"))
            day = next((x.get("checked_on") for x in row["levels"] if x.get("checked_on")), None)
            reasons.append(f"kill level checked on {day}: {was}; no new crossing after the check")
        elif row["status"] == "at-entry":
            reasons.append(f"kill level already past on the entry date: {hits}; the rest of the sentence decides")
        elif row["status"] == "unread":
            reasons += [f"kill level {x['line']}: not evaluated ({x['gap']})" for x in row["levels"] if x.get("gap")]

    # 2. Levels in a Trigger line that does not parse, then those in the Stance sentence when there is no machine
    # price Trigger to restate them.
    levels, lines, unread = [], [], []
    if not any(t["kind"] == "price" for t in v2.get("triggers", [])):
        lines, unread = stance_levels(e, tickers)
    for ln in place_levels(odd_triggers + lines, closes, entry_d):
        item = _read_level(ln, closes, entry_d, asof_d)
        source, where = ("Trigger line", "line") if ln.get("trigger_line") else ("Stance", "sentence")
        if item.get("gap"):
            reasons.append(f"{source} level {item['text']} ({item['line']}): not evaluated ({item['gap']})")
        elif item["fired"]:
            reasons.append(f"{source} level {item['text']} reached {item['first_date']} at {item['close']:g}; "
                           f"conditions in the {where} are not checked")
        levels.append(item)
    reasons += [f"Stance level {u}" for u in unread]

    # 3. Fills: was the call acted on? Any order on its tickers since the entry date needs a read.
    if book is None:
        fills = {"checked": False, "why": "no fills read (portfolio_data/trades.csv absent or --no-fills)"}
        reasons.append("fills not checked: whether the call was acted on is unknown")
    else:
        orders = entry_fills(tickers, book, entry_d.isoformat(), asof_d.isoformat())
        fills = {"checked": True, "through": book.get("through"), "orders": orders,
                 "held": entry_held(tickers, book)}
        if not tickers:
            reasons.append("no ticker on the entry to match fills against")
        if book.get("through") and rb_d and book["through"] < rb_d.isoformat():
            reasons.append(f"fills read only through {book['through']}, before Review-by {rb_d.isoformat()}")
        if orders:
            first = orders[0]
            px = "" if first["price"] is None else f" at {first['price']:g} {first['currency'] or ''}".rstrip()
            size = f" {first['qty']:g} {first['symbol']}{px}" if amounts else f" {first['symbol']}"
            reasons.append(f"{len(orders)} order(s) on its tickers since the entry, first {first['date']} "
                           f"{first['side']}{size}")
        if legs:
            for tk, token in legs.items():
                if token in _ORDER_NOW and not entry_fills([tk], book, entry_d.isoformat(), asof_d.isoformat()):
                    reasons.append(f"Stance calls for an order now ({tk} {token}) and no fill on that ticker was found")
        elif not orders and stance in _ORDER_NOW and tickers:
            reasons.append(f"Stance calls for an order now ({stance}) and no fill on its tickers was found")

    # 4. Kills that are process rules: checked against the fills above, never by price. Kills on a print, a
    # filing or a corporate commitment (step 5) need a person. What is left, with no level read in it, is shown in
    # `notes`; it does not hold back `expired`.
    procs = process_clauses(kill_text)
    corp = event_kills(kill_text, asof_d)
    rest = [q for p in _kill_clauses(kill_text) if p not in procs and p not in {c["text"] for c in corp}
            for q in read.get(p, [p])]
    notes = [f"kill prose not checked by the sweep (no level it can read): {'; '.join(rest)[:200]}"] if rest else []
    procs += [x["text"] for x in v2.get("kills", []) if x["kind"] == "event" and _PROCESS.search(x["text"])]
    if procs and fills["checked"]:
        if fills["orders"]:
            reasons += [f"process kill to check against the orders: {p}" for p in procs]
        else:
            reasons += [f"process rule on an order not placed, to check: {p}" for p in procs if _NOT_DONE.search(p)]

    # 5. Event lines, and kill clauses on a print, a filing or a corporate commitment: a dated one still ahead
    # keeps the entry open; a passed or undated one needs a read.
    events = []
    for kind, xs in (("trigger", v2.get("triggers", [])), ("kill", v2.get("kills", []))):
        for x in xs:
            if x["kind"] != "event":
                continue
            st = "undated" if not x.get("date") else ("ahead" if x["date"] > asof_d.isoformat() else "due")
            events.append({"kind": kind, "text": x["text"], "date": x.get("date"), "status": st})
            if st == "ahead":
                reasons.append(f"{kind} event runs to {x['date']}: {x['text']}")
            elif st == "due":
                reasons.append(f"{kind} event check due since {x['date']}: {x['text']}")
            else:
                reasons.append(f"{kind} event line not checked: {x['text']}")
    for c in corp:
        what = "kill on a " + " / ".join(c["kinds"])
        if c["status"] == "ahead":
            reasons.append(f"{what} runs to {c['date']}: {c['text']}")
        elif c["status"] == "due":
            reasons.append(f"{what} to check, dated {c['date']}: {c['text']}")
        else:
            reasons.append(f"{what} to check: {c['text']}")

    # 6. Later entries that replace this one.
    sup = superseded_by(e["id"], tickers, later)
    for s in sup:
        if s["how"] != "named":
            reasons.append(f"later entry {s['id']} " + ("names this one in part: " + s["text"]
                                                         if s["how"] == "named-in-part" else "is on the same tickers"))

    proposed = checked_outcome(kill, trig, any(x["status"] == "reached" for x in kill_lv), levels, sup,
                               events + corp, overdue, hz, elapsed, stance, reasons, leg_stances=legs)
    row = {"id": e["id"], "tickers": e.get("tickers"), **stances,
           "review_by": rb, "overdue_days": (asof_d - rb_d).days if overdue else 0,
           "triggers": trig, "kills": kill,
           "events": [x["text"] for x in v2.get("triggers", []) + v2.get("kills", []) if x["kind"] == "event"],
           "levels": levels, "kill_levels": kill_lv, "fills": fills, "process_kills": procs, "event_lines": events,
           "event_kills": corp, "not_kills": not_kills(kill_text),
           "superseded_by": sup, "unchecked": unchecked, "proposed_outcome": proposed, "reasons": reasons,
           "notes": notes}
    if hz:
        row["horizon_days"] = hz
        row["horizon_elapsed"] = elapsed
    if not v2.get("triggers") and not v2.get("kills") and overdue:
        row["note"] = "no v2 Trigger/Kill lines; overdue -> manual review"
    gaps = [x["gap"] for x in trig + kill if x.get("gap")] + [x["reason"] for x in unchecked] + errs
    if gaps:
        row["gap"] = "; ".join(sorted(set(gaps)))
    if v2.get("errors"):
        row["v2_errors"] = v2["errors"]
    return row


_STOP_ONLY_HEADER = re.compile(r"^# (DEC-\d{8}-\d{6}) [—–-]+ (.+) \((?:NASDAQ|NYSE): ([A-Z]{1,5})\)$")


def _stop_only_entry(dec_id, lines, text):
    """A standalone US equity memo can identify its stop without supplying the normal decision fields."""
    m = _STOP_ONLY_HEADER.fullmatch(lines[0]) if lines else None
    if not m or m[1] != dec_id or not _standalone_stops(text, [m[3]]):
        return None
    try:
        day = datetime.date.fromisoformat(f"{dec_id[4:8]}-{dec_id[8:10]}-{dec_id[10:12]}")
    except ValueError:
        return None
    entry, = _parse_lines([f"### {dec_id} — {day} — {m[2]}", f"- Ticker(s): {m[3]}",
                          *(line for line in lines if line.startswith("- Outcome:"))])
    return dict(entry, stop_only=True)


def _review_records(ddir):
    """Read the same records and text in the sweep and digest, without enrolling standalone memos in scoring."""
    entries, texts, unread = [], {}, []
    for fn in sorted(os.listdir(ddir)) if os.path.isdir(ddir) else []:
        if not fn.endswith(".md"):
            continue
        with open(os.path.join(ddir, fn), encoding="utf-8") as f:
            text = f.read()
        lines = text.splitlines()
        parsed = _parse_lines(lines)
        if parsed:
            entries.extend(parsed)
            texts.update(_text_blocks(lines))
        elif _NEW_ID.fullmatch(dec_id := fn[:-3]):
            entry = _stop_only_entry(dec_id, lines, text)
            if entry:
                entries.append(entry)
                texts[dec_id] = text
            else:
                unread.append({"id": dec_id, "kind": "file",
                               "line": next((ln.strip("# ") for ln in lines if ln.strip()), fn),
                               "reason": "no usable decision heading, so nothing in the record is read"})
    return sorted(entries, key=lambda e: e["id"], reverse=True), texts, unread


def _text_blocks(lines):
    """[(id, markdown)] for each entry header in `lines`, in order: the same split _parse_lines makes, so
    the n-th block is the n-th parsed entry (legacy ids can repeat)."""
    out = []
    for ln in lines:
        m = _HEADER.match(ln)
        if m:
            out.append((m.group(1), []))
        if out:
            out[-1][1].append(ln)
    return [(i, "\n".join(b)) for i, b in out]


def _order_key(e):
    """Log order: by date, legacy DEC-NNN before same-day new ids, then by id."""
    legacy = bool(_LEGACY_ID.match(e["id"]))
    return (e.get("date") or "", 0 if legacy else 1, int(e["id"][4:]) if legacy else e["id"])


def _has_price_lines(e):
    v2 = e.get("v2") or {}
    return any(x["kind"] == "price" for x in v2.get("triggers", []) + v2.get("kills", []))


def load_book(data_dir):
    """Fills and positions for the sweep from a portfolio_data folder (read-only), or None when it
    holds no trades.csv. `through` is the last date the trade sync covered (sync_log.csv), else the
    newest fill."""
    import perf_store
    if not os.path.isfile(perf_store.path_of("trades", data_dir)):
        return None
    rec = lambda df: [{k: (None if pd.isna(v) else v) for k, v in r.items()} for r in df.to_dict("records")]
    trades = rec(perf_store.read("trades", data_dir))
    through = perf_store.covered_to(perf_store.read("sync_log", data_dir))
    if through is None and trades:
        through = max(str(t.get("trade_time") or "")[:10] for t in trades) or None
    return {"trades": trades, "positions": rec(perf_store.read("positions", data_dir)),
            "through": through.isoformat() if hasattr(through, "isoformat") else through}


def sweep(ddir, asof, include_all=False, closes_fn=_fetch_closes, book=None):
    """`book`: fills and positions (see evaluate_entry / load_book); None -> fills not checked."""
    asof_d = datetime.date.fromisoformat(asof)
    entries, texts, unread = _review_records(ddir)
    tick = {e["id"]: list(entry_leg_stances(e)) or _entry_tickers(e) for e in entries}
    rows = []
    for e in entries:
        if not _is_open(e):
            continue
        rb = e.get("review_by") or ""
        try:
            past = datetime.date.fromisoformat(rb) <= asof_d
        except ValueError:
            past = False
        text = texts.get(e["id"], "")
        groups = entry_kill_levels(e, text, tick[e["id"]])
        if (include_all or past or _has_price_lines(e) or (e.get("v2") or {}).get("unparsed")
                or groups or unwatched_entry(e, text, groups)):
            later = [(x["id"], texts.get(x["id"], ""), tick[x["id"]]) for x in reversed(entries)
                     if x["id"] > e["id"] and x.get("date") and x["date"] <= asof and not x.get("stop_only")]
            rows.append(evaluate_entry(e, asof, closes_fn, text, later, book))
    summary = {}
    for r in rows:
        summary[r["proposed_outcome"]] = summary.get(r["proposed_outcome"], 0) + 1
    return {"asof": asof, "dir": ddir, "entries": rows, "n": len(rows), "summary": summary,
            "with_gaps": sum(1 for r in rows if r.get("gap")), "unread_files": unread,
            "fills": ({"checked": True, "through": book.get("through")} if book is not None
                      else {"checked": False}),
            "note": "read-only; proposed_outcome is a prompt for review (each row's reasons say what stands in "
                    "the way of expired), apply with: decision_review.py close <ID> --outcome ..."}


# ----------------------------------------------------------------------------- digest
NEAR_PCT = 3.0
PENDING_DAYS = 5   # an evaluation window this young may legitimately hold no bar yet
DUE_DAYS = 7


def _is_open(e):
    """Open unless the Outcome says otherwise, so an entry with no Outcome line is open; legacy entries bold the
    token ('**open')."""
    return (e.get("outcome_raw") or "open").strip().lstrip("*_` ").lower().startswith("open")


_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def review_date(e):
    """First valid ISO date in the Review-by value, or None. Legacy entries annotate it
    ('2026-10-28 (Q3 print)', 'first empty orders pull, or 2099-09-10, whichever is sooner')."""
    for m in _ISO_DATE.finditer(e.get("review_by") or ""):
        try:
            return datetime.date.fromisoformat(m.group(1))
        except ValueError:
            continue
    return None


def _distance_pct(line, closes, asof_d):
    """Signed % the last close sits from the level, or None."""
    if closes is None:
        return None, None
    s = closes.dropna()
    s = s[s.index <= pd.Timestamp(asof_d)]
    if s.empty or not line["level"]:
        return None, None
    last = float(s.iloc[-1])
    return last, (last / line["level"] - 1.0) * 100.0


def price_triggers_by_ticker(e, tickers):
    """Price Triggers are authoritative; only fall back to the Stance when there are none."""
    lines = [ln for ln in (e.get("v2") or {}).get("triggers", []) if ln["kind"] == "price"]
    if not lines:
        lines, _ = stance_levels(e, tickers)
    by_ticker = {}
    for ln in lines:
        listing = ln["ticker"]
        # A dollar level on ASML can govern the broker's ASML.AS line without using Amsterdam closes.
        ticker = listing if listing in tickers else yahoo_symbol(listing)
        if ticker in tickers:
            by_ticker.setdefault(ticker, []).append(ln)
    return by_ticker


def first_price_hit(lines, closes, start, asof):
    """First hit for one decision leg, fetching closes by the listing specified in each level."""
    closes = functools.cache(closes)
    if lines and lines[0].get("parsed_from_prose"):
        lines = place_levels(lines, closes, start)
    lines = [on_closes_basis(ln, closes(ln["ticker"]), start) for ln in lines]
    return min((r["first_date"] for ln in lines
                if (r := eval_price_line(ln, closes(ln["ticker"]), start, asof))["fired"]), default=None)


def _digest_base(e):
    return {"id": e["id"], "tickers": e.get("tickers"), **_stance_fields(e), "review_by": e.get("review_by")}


def digest(ddir, asof, log=None, closes_fn=_fetch_closes, events_fn=None, near_pct=NEAR_PCT, since=None,
           trades=None, min_repeats=3, book=None):
    """Watcher digest over open entries. Pure apart from the injected closes_fn / events_fn.

    Each ticker is fetched ONCE, from the earliest entry date of any open entry that watches it, so an
    older entry is never evaluated against a window that starts at a newer entry's date. `since`
    (YYYY-MM-DD) marks each item `new` (see the rules in the module docstring); without it all are new.
    Price lines that could not be evaluated are listed in `unchecked`, never silently dropped; a Trigger or
    Kill line that does not parse is read by unparsed_levels, and what it cannot read is listed there too.
    An entry with no price Trigger is watched on the levels in its Stance sentence, read as the sweep reads
    them (stance_levels, place_levels): any stance, each of its tickers. A level that cannot be tied to one
    ticker or currency is listed in `gaps`. Kill prose for current entries is evaluated as in the sweep;
    reached alternatives go to `kill_hit_unconfirmed` and unread levels go to `unchecked`.
    `trades` (broker fills, optional) switches on `repeated_unexecuted` (tools/escalation.py); None -> None.
    Each lapsed row's `proposed_outcome` and `reasons` come from the sweep's checks (evaluate_entry) with
    `book` as the fills (see load_book; None -> fills not checked, so `expired` is never proposed); the
    reasons name an order by date and side only, never its size or price."""
    asof_d = datetime.date.fromisoformat(asof)
    since_d = datetime.date.fromisoformat(str(since)) if since else None
    entries, texts, unread = _review_records(ddir)
    text_of = {id(e): texts.get(e["id"], "") for e in entries}
    if log and os.path.isfile(log):
        with open(log, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        legacy = _parse_lines(lines)
        text_of.update((id(e), t) for e, (_, t) in zip(legacy, _text_blocks(lines)))
        entries += legacy
    out = {k: [] for k in ("fired", "fired_prose", "stop_hit", "plan_cancel", "kill_hit_unconfirmed", "near",
                           "unchecked", "lapsed", "due_soon", "gate_checks_due", "gate_checks_upcoming",
                           "forecasts_due", "forecasts_upcoming", "earnings_7d", "gaps")}
    live = [e for e in entries if _is_open(e) and e.get("date")]
    lapsed_ids = {id(e) for e in live if review_date(e) and review_date(e) <= asof_d}

    def as_written(x, day):   # a fault in the record never changes, so it is `new` only from the day it was written
        return dict(x, new=since_d is None or day >= since_d.isoformat(), fetch_failure=False)

    for x in unread:
        out["unchecked"].append(dict(as_written(x, f"{x['id'][4:8]}-{x['id'][8:10]}-{x['id'][10:12]}"), tickers=""))
    machine, prose, kill_groups = {}, {}, {}
    earliest = {}   # Fix the shared history window before any fetch, even if a newer entry is processed first.
    for e in live:
        d0 = datetime.date.fromisoformat(e["date"])
        v2 = e.get("v2") or {}
        own = list(entry_leg_stances(e)) or _entry_tickers(e, book)
        machine[id(e)] = [(kind, ln) for kind, key in (("trigger", "triggers"), ("kill", "kills"))
                          for ln in v2.get(key, []) if ln["kind"] == "price"]
        prose[id(e)], odd_kills, missed = unparsed_levels(e, own)
        groups = entry_kill_levels(e, text_of[id(e)], own)
        if incomplete := unwatched_entry(e, text_of[id(e)], groups):
            missed.append(incomplete)
        out["unchecked"] += [{**_digest_base(e), **as_written(x, e["date"])} for x in missed]
        if not any(kind == "trigger" for kind, _ in machine[id(e)]):
            stance, unread = stance_levels(e, own)
            prose[id(e)] += stance
            out["gaps"] += [f"{e['id']}: Stance level {u}" for u in unread]
        kill_groups[id(e)] = odd_kills + groups
        tks = [ln["ticker"] for _, ln in machine[id(e)]] + [ln["ticker"] for ln in prose[id(e)]]
        tks += [ln["ticker"] for k in kill_groups[id(e)] for alt in k["levels"] for ln in alt if "gap" not in ln]
        if id(e) in lapsed_ids:
            tks += own
        for tk in tks:
            earliest[tk] = min(d0, earliest.get(tk, d0))
    cache, fetch_err, tickers_open = {}, {}, set()
    order = sorted(entries, key=_order_key)
    pos = {id(x): i for i, x in enumerate(order)}
    ticks = [list(entry_leg_stances(x)) or _entry_tickers(x) for x in order] if lapsed_ids else []

    def closes(tk, start=None):
        if tk not in cache:
            errs = []
            earliest.setdefault(tk, start)
            cache[tk] = safe(lambda: closes_fn(tk, earliest[tk]), f"{tk} price fetch", errs)
            if errs:
                fetch_err[tk] = errs[0]
                out["gaps"].append(errs[0])
        return cache[tk]

    for e in live:
        entry_d = datetime.date.fromisoformat(e["date"])
        checked = outcome_checked_date(e.get("outcome_raw"))
        base = _digest_base(e)
        v2 = e.get("v2") or {}
        rb = review_date(e)
        lapsed_row = None
        if rb and rb <= asof_d:
            lapsed_row = dict(base, overdue_days=(asof_d - rb).days, title=e.get("title"))
            out["lapsed"].append(lapsed_row)
        elif rb and (rb - asof_d).days <= DUE_DAYS:
            out["due_soon"].append(dict(base, days_left=(rb - asof_d).days))
        placed = place_levels(prose[id(e)], closes, entry_d)
        for kind, ln in [("trigger", ln) for ln in placed] + machine[id(e)]:
            s = closes(ln["ticker"])
            ln = on_closes_basis(ln, s, entry_d)
            r = eval_price_line(ln, s, entry_d, asof_d)
            item = dict(base, line=ln["raw"], kind=kind, new=True)
            if "leg_stances" in base:
                item["stance"] = base["leg_stances"].get(yahoo_symbol(ln["ticker"]))
            if ln.get("parsed_from_prose"):
                item["parsed_from_prose"] = True
            if ln.get("trigger_line"):
                item["trigger_line"] = ln["trigger_line"]
            if ln.get("token"):
                item["action"] = ln["token"]
            if ln.get("requires"):
                item["requires"], item["unconfirmed"] = ln["requires"], True
            if r.get("gap"):
                out["gaps"].append(f"{e['id']}: {r['gap']}")
                fetch = not r["gap"].startswith("currency mismatch")
                out["unchecked"].append(dict(item, fetch_failure=fetch,
                                             reason=r["gap"] if not fetch else fetch_err.get(ln["ticker"], r["gap"])))
                continue
            last, dist = _distance_pct(ln, s, asof_d)
            item["last_close"], item["distance_pct"] = rnd4(last), rnd4(dist)
            if r["fired"]:
                item.update(first_date=r["first_date"], close=r["close"])
                item["new"] = since_d is None or r["first_date"] >= since_d.isoformat()
                if kind == "kill":   # no position is held under a WAIT-FOR / WATCH entry: a plan-cancel level
                    key = "plan_cancel" if item["stance"] in WATCH_STANCES else "stop_hit"
                else:
                    key = "fired_prose" if ln.get("parsed_from_prose") else "fired"
                out[key].append(item)
            elif r.get("inactive_until"):
                continue   # `after:` date not reached: nothing to report yet
            elif dist is not None and abs(dist) <= near_pct:
                if since_d is not None:
                    _, d0 = _distance_pct(ln, s, since_d)
                    item["new"] = d0 is None or abs(d0) > near_pct
                out["near"].append(item)
        if lapsed_row is not None:   # the sweep's checks, for the weekly roll-up; nothing is closed here
            later = [(x["id"], text_of.get(id(x), ""), ticks[i]) for i, x in enumerate(order)
                     if i > pos[id(e)] and x.get("date") and x["date"] <= asof and not x.get("stop_only")]
            chk = evaluate_entry(e, asof, closes, text_of.get(id(e), ""), later, book, amounts=False,
                                 near=(near_pct, since_d))
            lapsed_row["proposed_outcome"], lapsed_row["reasons"] = chk["proposed_outcome"], chk["reasons"]
        rows = (chk["kill_levels"] if lapsed_row is not None else
                _evaluate_kill_levels(kill_groups[id(e)], v2.get("kills", []), closes, entry_d, asof_d,
                                      checked=checked, near=(near_pct, since_d)))
        for row in rows:
            source = {name: row[name] for name in ("kill_line", "stop_text") if name in row}
            if rb is not None and rb < asof_d and not source:
                continue   # explicit stops and Kill lines stay active; the Kill / invalidation field does not
            for level in row["levels"]:
                if (new := level.pop("near_new", None)) is not None:
                    out["near"].append(dict(base, line=level["line"], kind="kill", parsed_from_prose=True,
                                            unconfirmed=True, last_close=level["last_close"],
                                            distance_pct=level["distance_pct"], new=new, **source))
            if row["status"] == "reached":
                # A combined alternative is new when its last required level is first reached.
                first = max(x["first_date"] for x in row["levels"])
                out["kill_hit_unconfirmed"].append(dict(base, first_date=first, levels=row["levels"], **source,
                                                        new=since_d is None or first >= since_d.isoformat()))
            for level in row["levels"]:
                if gap := level.get("gap"):
                    out["gaps"].append(f"{e['id']}: kill level {level['line']}: {gap}")
                    fetch = gap.startswith(("no price data for ", "no close observations between ",
                                            "no weekly-close observations between "))
                    out["unchecked"].append(dict(base, line=level["line"], kind="kill" if row.get("kill_line") else "kill prose",
                                                 new=True, fetch_failure=fetch, reason=gap, **source))
        for x in v2.get("triggers", []) + v2.get("kills", []):
            if x["kind"] == "event" and x.get("date"):
                d = datetime.date.fromisoformat(x["date"])
                if d <= asof_d:
                    out["gate_checks_due"].append(dict(base, event=x["text"], date=x["date"],
                                                       days_since=(asof_d - d).days,
                                                       new=since_d is None or d > since_d))
                elif (d - asof_d).days <= DUE_DAYS:
                    out["gate_checks_upcoming"].append(dict(base, event=x["text"], date=x["date"],
                                                            days_left=(d - asof_d).days))
        if not e.get("stop_only"):
            tickers_open.update(tk for tk in (base.get("leg_stances") or entry_symbols(e)[0]) if tk != "BOOK")
    for e in entries:   # G-10: event forecasts awaiting a hand-written result (all entries, open or closed)
        v2 = e.get("v2") or {}
        for f in v2.get("forecasts", []):
            if f["kind"] != "event" or f["id"] in v2.get("forecast_results", {}):
                continue
            d = datetime.date.fromisoformat(f["by"])
            item = {"id": e["id"], "forecast": f["id"], "tickers": e.get("tickers"), "by": f["by"],
                    "p": f["p"], "observable": f["observable"]}
            if d <= asof_d:
                out["forecasts_due"].append(dict(item, days_since=(asof_d - d).days,
                                                 new=since_d is None or d > since_d))
            elif (d - asof_d).days <= DUE_DAYS:
                out["forecasts_upcoming"].append(dict(item, days_left=(d - asof_d).days))
    if events_fn is not None:
        for tk in sorted(tickers_open):
            errs = []
            ev = safe(lambda: events_fn(tk, asof_d), f"{tk} event calendar", errs)
            if ev and ev.get("days_to_earnings") is not None and 0 <= ev["days_to_earnings"] <= DUE_DAYS:
                out["earnings_7d"].append({"ticker": tk, "next_earnings": ev.get("next_earnings"),
                                           "days": ev["days_to_earnings"]})
    out["lapsed"].sort(key=lambda r: -r["overdue_days"])
    out["gaps"] = sorted(set(out["gaps"]))
    repeated = None
    if trades is not None:
        try:
            import escalation
            repeated = escalation.repeated_unexecuted(entries, trades, min_repeats=min_repeats)
        except Exception as ex:   # never let the escalation check break the digest
            repeated = None
            out["gaps"] = sorted(set(out["gaps"] + [f"repeated-unexecuted check failed: {type(ex).__name__}: {ex}"]))
    lesson_gc = None
    try:   # lesson merge / retire proposals (tools/lessons.py gc); never let it break the digest
        import lessons
        lesson_gc = lessons.gc(ddir, os.path.join(os.path.dirname(os.path.abspath(ddir)), "theses"), asof)
    except Exception as ex:
        out["gaps"] = sorted(set(out["gaps"] + [f"lesson gc skipped: {type(ex).__name__}: {ex}"]))
    counts = {k: len(v) for k, v in out.items()}
    act = ("fired", "stop_hit", "plan_cancel", "kill_hit_unconfirmed", "near", "gate_checks_due", "forecasts_due",
           "unchecked")
    actionable = sum(counts[k] for k in act)
    actionable_new = sum(1 for k in act for x in out[k] if x.get("new", True))
    return {"asof": asof, "since": since_d.isoformat() if since_d else None, "open_entries": len(live),
            "counts": counts, "actionable": actionable, "actionable_new": actionable_new, **out,
            "repeated_unexecuted": repeated, "lesson_gc": lesson_gc,
            "note": "read-only watcher: it notifies, the user acts. Close entries with decision_review.py close."}


def rnd4(x):
    return None if x is None else round(float(x), 4)


def _short(text, n):
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def render_digest_md(d, max_lapsed=200):
    c = d["counts"]
    new_n = d.get("actionable_new", d["actionable"])
    L = [f"# Watch digest, {d['asof']}", "",
         f"{d['open_entries']} open entries. Fired {c['fired']}, possible fills read from prose {c['fired_prose']}, "
         f"stop-hit {c['stop_hit']}, plan-cancel {c.get('plan_cancel', 0)}, "
         f"kill levels reached (unconfirmed) {c['kill_hit_unconfirmed']}, near {c['near']}, "
         f"unchecked {c.get('unchecked', 0)}, "
         f"lapsed {c['lapsed']}, due within {DUE_DAYS}d {c['due_soon']}, gate checks due {c['gate_checks_due']}, "
         f"forecasts due {c.get('forecasts_due', 0)}."]
    if d.get("since"):
        L.append(f"New since {d['since']}: {new_n} of {d['actionable']} actionable items (marked NEW, listed first).")
    L += ["", "Read-only: nothing here places or changes an order.", ""]

    def table(title, rows, cols):
        if not rows:
            return
        flagged = d.get("since") and any("new" in r for r in rows)
        rows = sorted(rows, key=lambda r: not r.get("new", True))   # new items first (stable)
        cols = [("", lambda r: "NEW" if r.get("new") else "")] + cols if flagged else cols
        L.extend([f"## {title} ({len(rows)})", "", "| " + " | ".join(h for h, _ in cols) + " |",
                  "|" + "---|" * len(cols)])
        for r in rows:
            L.append("| " + " | ".join(str(f(r) if callable(f) else r.get(f, "")).replace("|", "/") for _, f in cols) + " |")
        L.append("")

    prose = lambda r: ("Kill line that does not parse (unconfirmed)" if r.get("kill_line") else
                       "line that does not parse" if r.get("trigger_line") else
                       "prose" if r.get("parsed_from_prose") else "line")
    confirm = lambda r: ("price hit - confirm before acting: " + ", ".join(r["requires"])) if r.get("unconfirmed") else ""
    lvl = [("Entry", "id"), ("Ticker", "tickers"), ("Level", "line"), ("Last close", "last_close"),
           ("Distance %", lambda r: f"{r['distance_pct']:+.1f}" if r.get("distance_pct") is not None else ""),
           ("Source", prose)]
    hit = lvl + [("First hit", "first_date"), ("Note", confirm)]
    table("Fired triggers", d["fired"], hit)
    table("Stops hit", d["stop_hit"], hit)
    table("PLAN-CANCEL LEVEL HIT (no position under this entry)", d.get("plan_cancel", []), hit)
    if d["kill_hit_unconfirmed"]:
        table("Kill levels reached in prose (unconfirmed)", d["kill_hit_unconfirmed"],
              [("Entry", "id"), ("Ticker", "tickers"), ("Stance", _stance_label),
               ("Levels reached", lambda r: " and ".join(f"{x['line']} on {x['first_date']} at {x['close']:g}"
                                                        for x in r["levels"])
                + (f"; Kill line that does not parse: {r['kill_line']}" if r.get("kill_line") else
                   f"; Explicit stop: {r['stop_text']}" if r.get("stop_text") else ""))])
        L += ["Read the rest of the kill sentence before acting. These checks do not confirm a stop or cancel a plan.", ""]
    table("UNCHECKED (could not evaluate - treat as unmonitored)", d.get("unchecked", []),
          [("Entry", "id"), ("Ticker", "tickers"), ("Kind", "kind"), ("Line", "line"), ("Reason", "reason")])
    if d["fired_prose"]:
        L.extend(["Levels below were read from the Stance sentence or from a `Trigger:` line that does not parse. A level may",
                  "be for a buy, a trim or an exit, and only a date written as `after 2026-12-01` is applied: other",
                  "conditions in the sentence or line are not checked, so treat each as a prompt to look, not as a fill.",
                  ""])
    table("Possible fills (level read from prose)", d["fired_prose"], hit[:2] + [("Stance", "stance")] + hit[2:])
    table(f"Near a level (within {NEAR_PCT:g}%)", d["near"], lvl)
    table("Gate checks due", d["gate_checks_due"], [("Entry", "id"), ("Ticker", "tickers"), ("Event", "event"),
                                                    ("Date", "date"), ("Days since", "days_since")])
    table("Gate checks coming up", d["gate_checks_upcoming"], [("Entry", "id"), ("Ticker", "tickers"),
                                                               ("Event", "event"), ("Date", "date")])
    fc_cols = [("Entry", "id"), ("Forecast", "forecast"), ("Ticker", "tickers"), ("By", "by"), ("P", "p"),
               ("Observable", "observable")]
    table("Forecasts due (record with: decision_review.py resolve <id> <F> yes|no)", d.get("forecasts_due", []),
          fc_cols + [("Days since", "days_since")])
    table("Forecasts coming up", d.get("forecasts_upcoming", []), fc_cols)
    table("Earnings within 7 days", d["earnings_7d"], [("Ticker", "ticker"), ("Date", "next_earnings"), ("Days", "days")])
    table(f"Review-by within {DUE_DAYS} days", d["due_soon"], [("Entry", "id"), ("Ticker", "tickers"),
                                                              ("Stance", _stance_label), ("Review-by", "review_by")])
    why = lambda r: (_short(r["reasons"][0], 120) + (f" (+{len(r['reasons']) - 1} more)" if len(r["reasons"]) > 1
                                                       else "")) if r.get("reasons") else ""
    table("Lapsed (open past Review-by)", d["lapsed"][:max_lapsed],
          [("Entry", "id"), ("Ticker", "tickers"), ("Stance", _stance_label), ("Review-by", "review_by"),
           ("Days overdue", "overdue_days"), ("Proposed", "proposed_outcome"), ("What stands in the way of expired", why)])
    if d["lapsed"]:
        L += ["Proposed outcomes come from the review sweep's checks (`decision_review.py sweep` lists them in full): "
              "a fired kill -> killed; a fired trigger or a Stance level reached -> triggered or "
              "price-hit-unconfirmed; a level in the kill prose reached -> kill-hit-unconfirmed; a later entry that "
              "names it -> superseded; a dated event or kill still ahead -> open; any other finding (an order on its "
              "tickers, a level it could not read, a kill on a print, a filing or a corporate commitment, fills not "
              "read) -> review; expired only when none is left. "
              "Nothing is closed: accept one with `python tools/decision_review.py close <ID> --outcome <token> ...`.",
              ""]
    if "repeated_unexecuted" in d:
        L.extend(_repeated_md(d["repeated_unexecuted"]))
    g = d.get("lesson_gc") or {}
    if g.get("merge") or g.get("retire") or g.get("unknown_failure_modes"):
        L.extend([f"## Lesson proposals ({len(g.get('merge', [])) + len(g.get('retire', []))})", "",
                  "From `tools/lessons.py gc`; nothing is applied. Accept one by running its command.", ""])
        L += [f"- merge {m['merge']} into {m['into']} (similarity {m['similarity']}): `{m['command']}`"
              for m in g.get("merge", [])]
        L += [f"- retire {r['retire']} ({r['age_days']} days, never retrieved): `{r['command']}`"
              for r in g.get("retire", [])]
        if g.get("unknown_failure_modes"):
            L.append("- failure modes not in config/failure_modes.json: " + ", ".join(g["unknown_failure_modes"]))
        L.append("")
    if d["gaps"]:
        L.extend([f"## Data gaps ({len(d['gaps'])})", ""] + [f"- {g}" for g in d["gaps"][:40]] + [""])
    return "\n".join(L)


def _repeated_md(r):
    """REPEATED-UNEXECUTED section: book-level sell calls reissued with no matching fill. No amounts."""
    L = ["## REPEATED-UNEXECUTED", ""]
    if r is None:
        return L + ["Not checked (no fills supplied).", ""]
    if not r.get("legs") and not r.get("calls"):
        L.append(f"None: no sell leg has gone unexecuted across {r.get('min_repeats')} or more consecutive book calls.")
    for g in r.get("legs", []):
        L.append(f"- Leg {g['ticker']}: unexecuted in {g['unexecuted_streak']} consecutive calls "
                 f"({', '.join(g['decisions'])}); last sold {g.get('last_sell_date') or 'never in the fills'}.")
    for c in r.get("calls", []):
        L.append(f"- Call {c['id']} ({c['date']}, {c.get('stance') or 'n/a'}): "
                 f"{c['legs_executed']} of {c['legs_named']} sell legs executed, {c['status']}.")
    if r.get("call_streak", 0) >= r.get("min_repeats", 3):
        L.append(f"- {r['call_streak']} consecutive book calls with no sell leg executed.")
    for g in r.get("gaps", []):
        L.append(f"- Gap: {g}")
    return L + [""]


def render_lapsed_md(d, scorecard=None):
    """The lapsed-entry sweep as a worksheet: one row per open entry past its Review-by, with what
    the scorecard says happened since, and a PROPOSED next step. Nothing is closed by this."""
    key = lambda r: (r["id"], str(r["tickers"]) if r.get("tickers") else None)   # legacy ids repeat across tickers
    rows = {key(r): r for r in (scorecard or {}).get("entries", [])}   # (id, None) = id-only fallback
    prose = {}
    for r in d.get("fired_prose", []):
        prose.setdefault(key(r), []).append(f"{r['line']} (first {r['first_date']})")
    L = [f"# Lapsed-entry sweep, {d['asof']}", "",
         f"{len(d['lapsed'])} open entries are past their Review-by date ({d['open_entries']} open in total). "
         "This is a worksheet, not a set of changes: no decision record has been edited.", "",
         "Proposed step, by rule:", "",
         "- **check fill**: a level read from the Stance sentence or from a `Trigger:` line that does not parse (a "
         "buy, a trim or an exit) has traded. Confirm "
         "against your fills, then close as `triggered` or `expired`, or on the grade when the row shows one.",
         "- **close-right / close-wrong**: a directional call whose horizon has passed; the scorecard graded it "
         "on GBP return against VWRP.L.",
         "- **expire or extend**: a WAIT-FOR / WATCH entry with no level reached and nothing to grade.",
         "- **review**: no usable price data, a book-level entry, or a multi-leg call; needs a human read.", "",
         "Close with `python3 tools/decision_review.py close <DEC-ID> --outcome \"<token> ...\" --lesson \"...\"` "
         "(new ids) or by editing the Outcome line in `DECISION_LOG.md` (legacy ids).", "",
         "| Entry | Ticker(s) | Stance | Review-by | Days over | GBP return % | vs VWRP.L % | Proposed |",
         "|---|---|---|---|---|---|---|---|"]
    counts = {}
    for r in d["lapsed"]:
        sc = rows.get(key(r)) or rows.get((r["id"], None)) or {}
        ret, ex, right = sc.get("return_gbp_pct"), sc.get("excess_pct"), sc.get("right")
        grade = {True: "close-right", False: "close-wrong"}.get(right)
        if key(r) in prose:
            step = "check fill: " + "; ".join(prose[key(r)]) + (f"; graded {grade}" if grade else "")
        elif grade:
            step = grade
        elif all(token in WATCH_STANCES for token in ((r.get("leg_stances") or {}).values()
                                                      or (r.get("stance"),))) and sc.get("status") == "scored":
            step = "expire or extend"
        else:
            step = "review" + (f" ({sc['gap']})" if sc.get("gap") else "")
        sk = step.split(":")[0].split(" (")[0]
        counts[sk] = counts.get(sk, 0) + 1
        fmt = lambda x: "" if x is None else f"{x:+.1f}"
        L.append(f"| {r['id']} | {str(r.get('tickers') or '').replace('|', '/')[:40]} | {_stance_label(r)} | "
                 f"{str(r.get('review_by') or '')[:10]} | {r['overdue_days']} | {fmt(ret)} | {fmt(ex)} | {step.replace('|', '/')} |")
    L += ["", "Proposed steps: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])) + ".", ""]
    return "\n".join(L)


# ----------------------------------------------------------------------------- lessons
LESSONS_FILE = "LESSONS.md"
_LESSONS_HEAD = """# Lessons register (append-only)

One line per closed decision: what the outcome taught. Written by
`python3 tools/decision_review.py close <DEC-ID> --outcome "..." --lesson "..." [--theme T] [--failure-mode F]`.
`tools/prior_context.py` feeds the lessons on the same name (then the most recent others) into the
next run's `HOUSE_VIEW.md`. Never edit or delete a line; add a new one if a lesson is revised.

Format: `- <DEC id> | <closed date> | <tickers> | <theme> | <failure mode> | <lesson>`

"""


def append_lesson(ddir, dec_id, tickers, lesson, theme=None, failure_mode=None, date=None):
    clean = lambda x: " ".join(str(x or "-").replace("|", "/").split()) or "-"
    text = clean(lesson)
    if text == "-":
        raise ValueError("--lesson is empty")
    path = os.path.join(ddir, LESSONS_FILE)
    line = (f"- {dec_id} | {date or datetime.date.today().isoformat()} | {clean(tickers)} | {clean(theme)} | "
            f"{clean(failure_mode)} | {text}")
    new = not os.path.isfile(path)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        if new:
            fh.write(_LESSONS_HEAD)
        fh.write(line + "\n")
    return line


def load_lessons(ddir):
    """-> [{id, date, tickers, theme, failure_mode, lesson}] in file order (oldest first)."""
    path = os.path.join(ddir, LESSONS_FILE)
    rows = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                parts = [x.strip() for x in ln.rstrip("\n").split("|")]
                if ln.startswith("- DEC-") and len(parts) >= 6:
                    rows.append({"id": parts[0][2:].strip(), "date": parts[1], "tickers": parts[2],
                                 "theme": parts[3], "failure_mode": parts[4], "lesson": " | ".join(parts[5:])})
    return rows


_OUTCOME_LINE = re.compile(r"(?m)^(- Outcome:)[^\r\n]*")


def close_entry(ddir, dec_id, outcome, lesson=None, theme=None, failure_mode=None, checked=None):
    """Rewrite or append only the '- Outcome:' line. Returns {id, path, old, new}. Raises ValueError.
    With `lesson`, also appends one line to decisions/LESSONS.md; the lesson needs a failure mode
    from config/failure_modes.json, checked before anything is written, and the result carries its
    `route` (the kind of fix it calls for: tool fix, lesson, persona edit, policy rule, record only).
    An `open` outcome gains a trailing `[checked: YYYY-MM-DD]` marker (today, or `checked`), which the
    sweep and digest read to ignore kill-level crossings already reached at that check."""
    dec_id = dec_id.strip()
    route = None
    if lesson:
        import lessons
        if not str(lesson).strip():
            raise ValueError("--lesson is empty")
        if not failure_mode:
            raise ValueError("--lesson needs --failure-mode (see config/failure_modes.json or `tools/lessons.py route`)")
        route = lessons.route(failure_mode)
    if _LEGACY_ID.match(dec_id):
        raise ValueError(f"{dec_id} is a legacy entry in the frozen DECISION_LOG.md; edit its Outcome line there by hand")
    if not _NEW_ID.match(dec_id):
        raise ValueError(f"{dec_id!r} is not a DEC-YYYYMMDD-HHMMSS id")
    text = (outcome or "").strip()
    if "\n" in text or "\r" in text:
        raise ValueError("--outcome must be a single line")
    if not outcome_valid(text):
        raise ValueError(f"outcome must start with one of {' | '.join(OUTCOME_TOKENS)} | superseded:<DEC id>; got {text[:40]!r}")
    if text.lower().startswith("declined"):
        reason = text[len("declined"):].lstrip(" \t-\u2014\u2013:")
        if len(reason.replace(" ", "")) < 3:
            raise ValueError("declined needs a reason: --outcome \"declined - <why the call was not executed>\"")
    if _is_open({"outcome_raw": text}):
        text = _stamp_checked(text, checked)
    elif checked is not None:
        _parse_checked(checked)   # validate even though a closed outcome carries no check date
    path = os.path.join(ddir, dec_id + ".md")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no such entry: {path}")
    with open(path, encoding="utf-8", newline="") as f:  # newline="" keeps CRLF/LF byte-for-byte
        raw = f.read()
    matches = list(_OUTCOME_LINE.finditer(raw))
    if len(matches) > 1:
        raise ValueError(f"{dec_id}: more than one '- Outcome:' line")
    old = None
    new = f"- Outcome: {text}"
    if matches:
        m = matches[0]
        old = m.group(0)
        raw = raw[:m.start()] + new + raw[m.end():]
    else:
        end = re.search(r"(?:\r\n|\n|\r)\Z", raw)
        eol = re.search(r"\r\n|\n|\r", raw)
        sep = end.group() if end else eol.group() if eol else "\n"
        raw += (sep if raw and not end else "") + new + (sep if end else "")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(raw)
    res = {"id": dec_id, "path": path, "old": old, "new": new}
    if lesson:
        tm = re.search(r"(?m)^- Ticker\(s\):\s*(.*)$", raw)
        res["lesson"] = append_lesson(ddir, dec_id, tm.group(1).strip() if tm else "-", lesson, theme, failure_mode)
        res["route"] = route
    return res


_LEGACY_HEAD = re.compile(r"^### (DEC-\d+)(?![\d-])")
_TICKER_FIELD = re.compile(r"^- Ticker\(s\):[ \t]*(.*?)[ \t]*\r?\n?$")


def close_legacy(log_path, closes):
    """Close lapsed legacy entries in the frozen DECISION_LOG.md by rewriting each one's Outcome line.

    `closes` is a list of {"id", "tickers", "outcome"}; a row may add "checked" (YYYY-MM-DD, default
    today) for an open outcome, which gains the same `[checked: YYYY-MM-DD]` marker `close` writes. A
    row names its block by the id in the header
    and the exact Ticker(s) value, because legacy ids repeat across tickers (DEC-730 is XMPL and YMPL).
    Each row must match exactly one block, which must still be open, and that block must already carry
    an Outcome line. This command never adds one: an entry with none gains it by hand, which the contract
    check allows once per entry.
    Every row is checked before the file is written, and only the Outcome lines change (line endings
    preserved). Returns [{id, tickers, old, new}]."""
    with open(log_path, encoding="utf-8", newline="") as f:
        lines = f.read().splitlines(keepends=True)
    blocks = []
    for i, ln in enumerate(lines):
        m = _LEGACY_HEAD.match(ln)
        if m:
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith(("### ", "## "))), len(lines))
            blocks.append({"id": m.group(1), "start": i, "end": end})
    for b in blocks:
        b["tickers"], b["outcome_at"] = None, None
        for j in range(b["start"] + 1, b["end"]):
            t = _TICKER_FIELD.match(lines[j])
            if t and b["tickers"] is None:
                b["tickers"] = t.group(1)
            if lines[j].startswith("- Outcome:") and b["outcome_at"] is None:
                b["outcome_at"] = j
    plan, used = [], set()
    for row in closes:
        dec_id, tickers, outcome = row.get("id"), (row.get("tickers") or "").strip(), (row.get("outcome") or "").strip()
        if "\n" in outcome or "\r" in outcome or not outcome_valid(outcome):
            raise ValueError(f"{dec_id}: outcome must be one line starting with an allowed token, got {outcome[:40]!r}")
        if _is_open({"outcome_raw": outcome}):
            outcome = _stamp_checked(outcome, row.get("checked"))
        hits = [k for k, b in enumerate(blocks) if b["id"] == dec_id and b["tickers"] == tickers]
        if len(hits) != 1:
            raise ValueError(f"{dec_id} with Ticker(s) {tickers!r}: {len(hits)} blocks match, need exactly one")
        k = hits[0]
        if k in used:
            raise ValueError(f"{dec_id} with Ticker(s) {tickers!r} is named twice")
        used.add(k)
        b = blocks[k]
        if b["outcome_at"] is None:
            raise ValueError(f"{dec_id} with Ticker(s) {tickers!r} has no Outcome line to rewrite; add one by hand")
        old = lines[b["outcome_at"]].rstrip("\r\n")
        if not _is_open({"outcome_raw": old[len("- Outcome:"):]}):
            raise ValueError(f"{dec_id} with Ticker(s) {tickers!r} is already closed: {old[:60]!r}")
        eol = lines[b["outcome_at"]][len(old):] or "\n"
        plan.append((b["outcome_at"], f"- Outcome: {outcome}{eol}", old, dec_id, tickers))
    res = []
    for at, new, old, dec_id, tickers in sorted(plan, key=lambda p: -p[0]):
        lines[at] = new
        res.append({"id": dec_id, "tickers": tickers, "old": old, "new": new.rstrip("\r\n")})
    with open(log_path, "w", encoding="utf-8", newline="") as f:
        f.write("".join(lines))
    return sorted(res, key=lambda r: r["id"])


_FORECAST_RESULT_LINE = re.compile(r"(?m)^- Forecast-result:[ \t]*(F\d+)[ \t]*\|[^\r\n]*")


def resolve_forecast(ddir, dec_id, forecast_id, answer, date=None, note=None):
    """Write the '- Forecast-result: F1 | yes | YYYY-MM-DD | <note>' line of an EVENT forecast (G-10): inserted
    after the Outcome line (and any earlier result lines), or replacing this id's existing line. The rest of the
    file is untouched byte-for-byte (line endings preserved). Refuses legacy ids, unknown forecast ids, 'excess'
    forecasts (prices resolve those) and a date before the entry date. Returns {id, path, forecast, old, new}."""
    dec_id, forecast_id = dec_id.strip(), forecast_id.strip()
    if _LEGACY_ID.match(dec_id):
        raise ValueError(f"{dec_id} is a legacy entry in the frozen DECISION_LOG.md; it carries no Forecast lines")
    if not _NEW_ID.match(dec_id):
        raise ValueError(f"{dec_id!r} is not a DEC-YYYYMMDD-HHMMSS id")
    ans = (answer or "").strip().lower()
    if ans not in ("yes", "no"):
        raise ValueError(f"result must be yes or no; got {answer!r}")
    day = datetime.date.fromisoformat(date).isoformat() if date else datetime.date.today().isoformat()
    text = " ".join(str(note or "").replace("|", "/").split())
    path = os.path.join(ddir, dec_id + ".md")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no such entry: {path}")
    with open(path, encoding="utf-8", newline="") as f:  # newline="" keeps CRLF/LF byte-for-byte
        raw = f.read()
    ents = _parse_lines(raw.splitlines())
    v2 = (ents[0].get("v2") or {}) if ents else {}
    fc = next((x for x in v2.get("forecasts", []) if x["id"] == forecast_id), None)
    if fc is None:
        raise ValueError(f"{dec_id} has no Forecast {forecast_id}")
    if fc["kind"] == "excess":
        raise ValueError(f"{forecast_id} is an 'excess' forecast: the scorecard resolves it from prices, not by hand")
    if day < ents[0]["date"]:
        raise ValueError(f"--date {day} is before the entry date {ents[0]['date']}")
    eol = "\r\n" if "\r\n" in raw else "\n"
    new = f"- Forecast-result: {forecast_id} | {ans} | {day}" + (f" | {text}" if text else "")
    old, last = None, None
    for m in _FORECAST_RESULT_LINE.finditer(raw):
        last = m
        if m.group(1) == forecast_id:
            old = m
            break
    if old is not None:
        raw = raw[:old.start()] + new + raw[old.end():]
        res_old = old.group(0)
    else:
        if last is None:
            last = _OUTCOME_LINE.search(raw)
            if not last:
                raise ValueError(f"{dec_id}: no '- Outcome:' line to put the result after")
        raw = raw[:last.end()] + eol + new + raw[last.end():]
        res_old = None
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(raw)
    return {"id": dec_id, "path": path, "forecast": forecast_id, "old": res_old, "new": new}


def main():
    ap = argparse.ArgumentParser(description="Decision review: sweep open entries, close one by hand")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("sweep", help="read-only: evaluate triggers/kills, propose outcomes")
    p.add_argument("--asof", default=None, help="YYYY-MM-DD; default today")
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    p.add_argument("--all", action="store_true", help="include open entries that are neither overdue nor have price lines")
    p.add_argument("--data-dir", default=os.path.join(ROOT, "portfolio_data"),
                   help="folder holding trades.csv / positions.csv / sync_log.csv (read-only) for the fills check")
    p.add_argument("--no-fills", action="store_true", help="skip the fills check (then expired is never proposed)")
    p = sub.add_parser("close", help="add or rewrite only the Outcome line of decisions/<ID>.md")
    p.add_argument("dec_id")
    p.add_argument("--outcome", required=True)
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    p.add_argument("--lesson", help="one line: what this outcome taught (appended to decisions/LESSONS.md)")
    p.add_argument("--theme", help="theme tag for the lesson, e.g. ai-power, gold, uk-banks")
    p.add_argument("--failure-mode", help="required with --lesson; a mode from config/failure_modes.json, e.g. "
                                          "trigger-never-filled, data-error, thesis-wrong (`tools/lessons.py route <mode>`)")
    p.add_argument("--checked", help="YYYY-MM-DD the entry was checked; recorded on an open Outcome line (default today)")
    p = sub.add_parser("close-legacy", help="close lapsed legacy entries in DECISION_LOG.md from a JSON list")
    p.add_argument("rows_json", help="JSON file: [{\"id\", \"tickers\", \"outcome\"}, ...]")
    p.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"))
    p = sub.add_parser("resolve", help="record the result of an event Forecast (a Forecast-result line)")
    p.add_argument("dec_id")
    p.add_argument("forecast_id", help="e.g. F1")
    p.add_argument("result", choices=("yes", "no"))
    p.add_argument("--date", help="YYYY-MM-DD the forecast was resolved; default today")
    p.add_argument("--note", help="one line: what was observed")
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    p = sub.add_parser("digest", help="read-only watcher: fired / near / stop-hit / lapsed / due")
    p.add_argument("--asof", default=None)
    p.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    p.add_argument("--log", default=os.path.join(ROOT, "DECISION_LOG.md"), help="legacy log (also swept)")
    p.add_argument("--no-legacy", action="store_true")
    p.add_argument("--events", action="store_true", help="also list earnings within 7 days (one calendar call per ticker)")
    p.add_argument("--near-pct", type=float, default=NEAR_PCT)
    p.add_argument("--since", help="YYYY-MM-DD: mark new hits, gate checks and near-level items in the daily digest")
    p.add_argument("--fail-on-unchecked", action="store_true",
                   help="exit 2 (after writing the outputs) when a price or macro level lacks data")
    p.add_argument("--trades", action="append", default=[],
                   help="trade_history.json (repeatable): adds the REPEATED-UNEXECUTED check (local fills; omit in CI)")
    p.add_argument("--min-repeats", type=int, default=3, help="consecutive unexecuted calls before a leg is listed")
    p.add_argument("--data-dir", default=os.path.join(ROOT, "portfolio_data"),
                   help="folder holding trades.csv / positions.csv / sync_log.csv (read-only): the fills the lapsed "
                        "rows are checked against")
    p.add_argument("--no-fills", action="store_true", help="skip the fills check (then no lapsed row proposes expired)")
    p.add_argument("--out", help="write the JSON digest here")
    p.add_argument("--md", help="write the markdown digest here")
    p.add_argument("--max-lapsed", type=int, default=200, help="rows of the lapsed table in the markdown")
    p.add_argument("--lapsed-md", help="write the lapsed-entry worksheet here")
    p.add_argument("--scorecard", help="scorecard-<date>.json: adds returns and a proposed step to --lapsed-md")
    a = ap.parse_args()
    if a.cmd == "digest":
        asof = datetime.date.fromisoformat(a.asof).isoformat() if a.asof else datetime.date.today().isoformat()
        events_fn = None
        if a.events:
            import event_calendar

            def events_fn(tk, today):
                return event_calendar.ticker_events(tk, today, [], light=True)
        since = datetime.date.fromisoformat(a.since).isoformat() if a.since else None
        trades = None
        if a.trades:
            import fill_tags
            trades = fill_tags.load_trades(a.trades)
        d = digest(a.dir, asof, None if a.no_legacy else a.log, events_fn=events_fn, near_pct=a.near_pct, since=since,
                   trades=trades, min_repeats=a.min_repeats, book=None if a.no_fills else load_book(a.data_dir))
        if a.out:
            with open(a.out, "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=1, default=str)
                fh.write("\n")
        if a.md:
            with open(a.md, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(render_digest_md(d, a.max_lapsed))
        if a.lapsed_md:
            sc = json.load(open(a.scorecard, encoding="utf-8")) if a.scorecard else None
            with open(a.lapsed_md, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(render_lapsed_md(d, sc))
        jprint(d)
        if a.fail_on_unchecked and any(x["fetch_failure"] for x in d["unchecked"]):
            sys.exit(2)
        return
    if a.cmd == "sweep":
        asof = a.asof or datetime.date.today().isoformat()
        try:
            asof = datetime.date.fromisoformat(asof).isoformat()
        except ValueError:
            raise ValueError(f"--asof must be a valid YYYY-MM-DD date, got {asof!r}")
        jprint(sweep(a.dir, asof, a.all, book=None if a.no_fills else load_book(a.data_dir)))
    elif a.cmd == "close-legacy":
        with open(a.rows_json, encoding="utf-8") as fh:
            jprint(close_legacy(a.log, json.load(fh)))
    elif a.cmd == "resolve":
        jprint(resolve_forecast(a.dir, a.dec_id, a.forecast_id, a.result, a.date, a.note))
    else:
        jprint(close_entry(a.dir, a.dec_id, a.outcome, a.lesson, a.theme, a.failure_mode, a.checked))


if __name__ == "__main__":
    main_guard(main)
