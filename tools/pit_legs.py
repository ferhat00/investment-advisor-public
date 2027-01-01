"""Point-in-time fundamental legs from SEC XBRL companyfacts, for tools/screen_backtest.py.

The live screen scores each name on legs read from today's yfinance statements (universe_screen.py,
quant_factors.zscore_vs_peers, quality_tools.qmj_peers). This module rebuilds the same legs for a past
date t from filing_facts.extract_history rows, using only values FILED STRICTLY BEFORE t, so a
restatement made after t cannot leak in.

Legs (same definitions as the live screen unless noted):
  fcf_yield          (operating cash flow - capex) / market cap, in the price currency
  roe                net income / equity
  rev_growth         revenue growth on a like-for-like period (see below)
  gp_to_assets       gross profit / total assets
  cash_op_to_assets  (gross profit - SG&A - d receivables - d inventory + d payables) / total assets
  roce               EBIT / (total assets - current liabilities)
  neg_leverage       -(total debt / total assets)
  neg_net_issuance   -(shares now / shares a year earlier - 1)

Periods. A flow item (income, cash flow) is the latest annual figure; where later 10-Q filings exist it
is the last four quarters: annual + current year-to-date - same year-to-date a year earlier, all taken
from filings made before t. 20-F filers file annually only, so theirs is always the annual figure.
Revenue growth is the year-to-date figure against the same year-to-date a year earlier (a quarter-form
filing exists), else the latest annual against the one before.

Deliberate mirrors of the live screen, so the test is of the screen as it runs: a missing SG&A,
receivable, inventory or payable change counts as 0 in cash OP / assets, a filer with no debt tag at all has
0 leverage, a missing share count gives 0 net issuance, ROE is net income over equity whatever the sign of
equity, and (in screen_backtest.composites) a name with some fundamental leg but no ROE or no growth is scored
0% on it, as quant_factors.stock_factors does. A missing capex or operating cash flow gives no FCF yield (the
live leg is blank without a free cash flow). Where the live data is silent, a figure is dropped rather than
guessed: a share count far below the weighted average, a current portion of debt without the rest.
"""
import bisect
import datetime

import numpy as np

ANNUAL_FORMS = ("10-K", "10-K/A", "10-KT", "20-F", "20-F/A", "40-F", "40-F/A")
QUARTER_FORMS = ("10-Q", "10-Q/A")
STALE_DAYS = 500          # a figure this old is a dead tag or a lapsed filer, not "the latest" (a 20-F filed four months after year-end is at most about 485 days old)
YEAR = 365
MAX_COUNT = 5e11   # a count above it is in the wrong unit (BTI tags 2.5e15)
MIN_COUNT = 1e5   # no listed company in the universe has fewer shares; below it a count is in millions or a shell's
ONE_TAG = {"net_income", "revenue", "gross_profit"}   # metrics whose aliases are different measures


def _d(s):
    return datetime.date.fromisoformat(str(s)[:10]).toordinal()


class Facts:
    """One filer's reported values as compact tuples (filed, end, start, value, unit, form, rank, concept,
    accession).
    Dates are date ordinals; start is -1 for balance-sheet instants. `rank` is the concept's position in
    HISTORY_CONCEPTS (lower = preferred when two tags report the same period in the same filing)."""

    def __init__(self, rows, share_basis=None):
        self.share_basis = share_basis   # "wavg": the cover count covers one listing of a dual-listed group
        self.by = {}
        for r in rows:
            start = _d(r["start"]) if r.get("start") else -1
            if start >= 0 and not 80 <= _d(r["end"]) - start <= 380:
                continue   # a single quarter or a stub: never the figure a leg reads
            self.by.setdefault(r["metric"], []).append((_d(r["filed"]), _d(r["end"]), start, r["value"], r["unit"],
                                                        r["form"], r.get("rank", 0), r.get("concept", ""), r.get("accession", "")))
        for m in self.by:
            self.by[m].sort()
        self._filed = {m: [x[0] for x in v] for m, v in self.by.items()}

    def __bool__(self):
        return bool(self.by)

    def _visible(self, metric, t):
        """Rows of `metric` filed strictly before ordinal t, restricted to the unit of the newest filing."""
        rows = self.by.get(metric) or []
        rows = rows[:bisect.bisect_left(self._filed.get(metric) or [], t)]
        if not rows:
            return []
        newest = max(rows, key=lambda r: (r[0], -r[6]))
        return [r for r in rows if r[4] == newest[4]]

    @staticmethod
    def _best(rows):
        """Per period (start, end) the row from the latest filing: a restatement supersedes."""
        out = {}
        for r in rows:
            k = (r[2], r[1])
            if k not in out or (r[0], -r[6]) > (out[k][0], -out[k][6]):
                out[k] = r
        return out

    def _flow(self, metric, t):
        """-> dict(a, a_prev, cur, prior, unit) of rows, or None. a: latest annual; cur/prior: year-to-date
        after it and the same year-to-date a year earlier (both only when a quarter-form filing exists)."""
        rows = self._visible(metric, t)
        ann = self._best([r for r in rows if r[5] in ANNUAL_FORMS and 340 <= r[1] - r[2] <= 380])
        if not ann:
            return None
        a = max(ann.values(), key=lambda r: r[1])
        if t - a[1] > STALE_DAYS:
            return None
        prev = [r for r in ann.values() if abs((a[1] - r[1]) - YEAR) <= 20]
        out = {"a": a, "a_prev": prev[0] if prev else None, "cur": None, "prior": None, "unit": a[4]}
        # Year-to-date legs must come from the tag the annual figure uses where tags measure different things
        # (NetIncomeLoss against ProfitLoss; Revenues against RevenueFromContract...): a sum of two measures is
        # wrong. For the other flows a filer's annual and quarterly tags are interchangeable (Apple tags capex
        # ProductiveAssets in the 10-K and PropertyPlantAndEquipment in the 10-Q), so any tag will do.
        allq = self._best([r for r in rows if r[5] in QUARTER_FORMS and r[1] - r[2] <= 290])
        same = {k: r for k, r in allq.items() if r[7] == a[7]}
        for q in (same,) if metric in ONE_TAG else (same, allq):
            ytd = [r for r in q.values() if abs(r[2] - (a[1] + 1)) <= 10 and r[1] > a[1] + 40]
            if not ytd:
                continue
            cur = max(ytd, key=lambda r: r[1])
            pri = [r for r in q.values() if abs((cur[1] - r[1]) - YEAR) <= 12
                   and abs((cur[1] - cur[2]) - (r[1] - r[2])) <= 12]
            if pri:
                out["cur"], out["prior"] = cur, pri[0]
                break
        return out

    def flow(self, metric, t, annual=False):
        """-> (value, unit, period_end_ordinal) of the annual or last-four-quarters figure, or None."""
        p = self._flow(metric, t)
        if not p:
            return None
        if p["cur"] and not annual:
            return (p["a"][3] + p["cur"][3] - p["prior"][3], p["unit"], p["cur"][1])
        return (p["a"][3], p["unit"], p["a"][1])

    def growth(self, metric, t):
        """Like-for-like growth: year-to-date over the year-to-date a year earlier, else annual over annual."""
        p = self._flow(metric, t)
        if not p:
            return None
        cur, prior = (p["cur"], p["prior"]) if p["cur"] else (p["a"], p["a_prev"])
        if not prior or prior[3] <= 0:
            return None
        return cur[3] / prior[3] - 1

    def stock(self, metric, t, year_ago=False):
        """-> (value, unit) of the newest balance-sheet instant filed before t, or the one a year before it."""
        best = self._best([r for r in self._visible(metric, t) if r[2] < 0])
        if not best:
            return None
        e0 = max(k[1] for k in best)
        if t - e0 > STALE_DAYS:
            return None
        if year_ago:
            cand = [r for k, r in best.items() if 335 <= e0 - k[1] <= 395]
            r = max(cand, key=lambda r: r[1]) if cand else None
        else:
            r = max((r for k, r in best.items() if k[1] == e0), key=lambda r: r[0])
        return (r[3], r[4]) if r else None

    def _wavg_ref(self, t):
        p = self._flow("shares_wavg", t)
        return p["a"][3] if p and MIN_COUNT <= p["a"][3] <= MAX_COUNT else None

    def _counts(self, t):
        """Cover and balance-sheet share counts filed before t, newest first, as (count, end, filed, rank).
        Counts of several share classes on one filing add up. A count under a quarter of the annual
        weighted-average count known when it was filed is dropped: filers sometimes tag a count in millions
        (RELX, Salesforce) or a single class or a shell (Linde's 25,000-share holding company). A count far
        above the average is kept: the average is then in thousands (ConocoPhillips) or the count is post-split. With no
        weighted average yet, a count under MIN_COUNT is dropped (RELX's first 20-F has no comparative)."""
        groups = {}
        for r in self._visible("shares_outstanding", t):
            g = groups.setdefault((r[6], r[1], r[0]), {})
            g[r[8]] = g.get(r[8], 0.0) + r[3]
        # Share classes of one filing add up; the same count filed again the same day (an amendment, or the
        # predecessor's own filing) is a second filing of it, so the largest filing stands, not the sum.
        groups = {k: max(g.values()) for k, g in groups.items()}
        out = []
        for k in sorted(groups, key=lambda k: (-k[1], k[0], -k[2]))[:12]:
            ref = self._wavg_ref(k[2] + 1)
            if ref and groups[k] / ref < 0.25:
                continue
            if not MIN_COUNT <= groups[k] <= MAX_COUNT:
                continue
            out.append((groups[k], k[1], k[2], k[0]))
        return out

    def shares(self, t, year_ago=False, source=None):
        """-> (count, end_ordinal, filed_ordinal, source) of the shares outstanding known before t, or a year
        earlier, with source "count" (cover or balance-sheet count) or "wavg" (latest annual weighted-average
        count, used when no usable recent count exists: none filed, scaled wrongly, or a class dropped from
        companyfacts). `source` pins the kind so a year-on-year ratio never compares a count with an average."""
        counts = [c for c in self._counts(t) if t - c[1] <= STALE_DAYS] \
            if source != "wavg" and self.share_basis != "wavg" else []
        if counts:
            c0 = counts[0]
            if not year_ago:
                return (c0[0], c0[1], c0[2], "count")
            ago = [c for c in counts if 335 <= c0[1] - c[1] <= 395 and c[3] == c0[3]]
            return (ago[0][0], ago[0][1], ago[0][2], "count") if ago else None
        if source == "count" and self.share_basis != "wavg":
            return None
        p = self._flow("shares_wavg", t)
        r = p and (p["a_prev"] if year_ago else p["a"])
        return (r[3], r[1], r[0], "wavg") if r and MIN_COUNT <= r[3] <= MAX_COUNT else None


def _ratio(num, den):
    """num, den: (value, unit, ...) or None. A ratio needs one currency and a non-zero denominator."""
    if not num or not den or num[1] != den[1] or not den[0]:
        return None
    return num[0] / den[0]


def _gross_profit(f, t):
    gp = f.flow("gross_profit", t)
    if gp:
        return gp
    rev, cost = f.flow("revenue", t), f.flow("cost_of_revenue", t)
    if rev and cost and rev[1] == cost[1] and rev[2] == cost[2]:
        return (rev[0] - cost[0], rev[1], rev[2])
    return None


def _ebit(f, t):
    e = f.flow("operating_income", t)
    if e:
        return e
    pre, intr = f.flow("pretax_income", t), f.flow("interest_expense", t)
    if pre and intr and pre[1] == intr[1] and pre[2] == intr[2]:
        return (pre[0] + abs(intr[0]), pre[1], pre[2])
    return None


def _delta(f, metric, t):
    now, ago = f.stock(metric, t), f.stock(metric, t, year_ago=True)
    return now[0] - ago[0] if now and ago and now[1] == ago[1] else 0.0


def _debt(f, t):
    """Total debt: noncurrent + current portions, else the filer's total. A current portion alone is not debt
    (Shell's would read 2% of assets against 20%), so it gives None; no debt tag at all is left to the caller."""
    nc, cur = f.stock("debt_noncurrent", t), f.stock("debt_current", t)
    if nc:
        return (nc[0] + (cur[0] if cur and cur[1] == nc[1] else 0.0), nc[1])
    return f.stock("debt_total", t)


def fundamentals_at(f, t, splits=None):
    """Every leg that needs no price, from values filed before ordinal t.
    -> {leg: float|None, "fcf": (value, unit)|None, "shares": Facts.shares() tuple|None}.
    splits(start_ordinal, end_ordinal) -> the product of share splits dated in (start, end], for net issuance
    across a split (default: no splits)."""
    assets = f.stock("total_assets", t)
    gp = _gross_profit(f, t)
    ocf, capex = f.flow("operating_cash_flow", t), f.flow("capex", t)
    intang = f.flow("capex_intangibles", t)
    if capex and intang and intang[1] == capex[1] and intang[2] == capex[2]:
        capex = (abs(capex[0]) + abs(intang[0]), capex[1], capex[2])
    fcf = (ocf[0] - abs(capex[0]), ocf[1]) if ocf and capex and ocf[1] == capex[1] and ocf[2] == capex[2] else None
    if fcf is None and ocf and capex:
        # one of the two has no usable quarterly legs: take both over the same fiscal year
        ocf, capex = f.flow("operating_cash_flow", t, annual=True), f.flow("capex", t, annual=True)
        if ocf and capex and ocf[1] == capex[1] and ocf[2] == capex[2]:
            fcf = (ocf[0] - abs(capex[0] + (intang[0] if intang and intang[2] == capex[2] else 0.0)), ocf[1])
    out = {"fcf": fcf, "shares": f.shares(t),
           "roe": _ratio(f.flow("net_income", t), f.stock("equity", t)),
           "rev_growth": f.growth("revenue", t),
           "gp_to_assets": _ratio(gp, assets)}
    if gp and assets and gp[1] == assets[1] and assets[0]:
        sga = f.flow("sga", t)
        sga = sga[0] if sga and sga[1] == gp[1] and sga[2] == gp[2] else 0.0
        cash_op = gp[0] - sga - _delta(f, "receivables", t) - _delta(f, "inventory", t) + _delta(f, "payables", t)
        out["cash_op_to_assets"] = cash_op / assets[0]
    else:
        out["cash_op_to_assets"] = None
    cl, ebit = f.stock("current_liabilities", t), _ebit(f, t)
    if ebit and assets:
        ce = (assets[0] - cl[0]) if cl and cl[1] == assets[1] else assets[0]
        out["roce"] = ebit[0] / ce if ebit[1] == assets[1] and ce else None
    else:
        out["roce"] = None
    debt = _debt(f, t)
    if debt:
        out["neg_leverage"] = -(_ratio(debt, assets) or 0.0) if assets else None
    elif f.stock("debt_current", t):
        out["neg_leverage"] = None        # only a current portion was found: the debt is unknown, not nil
    else:
        out["neg_leverage"] = 0.0 if assets else None
    s0 = f.shares(t)
    s1 = f.shares(t, year_ago=True, source=s0[3]) if s0 else None
    out["neg_net_issuance"] = 0.0
    if s0 and s1 and s1[0]:
        ratio = s0[0] / s1[0]
        fac = splits(s1[2], s0[2]) if splits else 1.0
        # A split is applied only when the two counts show it: some filers have already restated the older
        # count for it, and a spin-off that Yahoo lists as a split changes the price, not the count.
        if fac != 1.0 and abs(np.log(ratio / fac)) < abs(np.log(ratio)):
            ratio /= fac
        # No company in the universe changes its share count 4-fold up, or by more than 40% down, in a year
        # without a split the table lacks (Honeywell's 1-for-2 consolidation of 2026 is in Yahoo's table only
        # folded into a spin-off factor): a ratio that far out is a scale or a consolidation, so the leg is unknown.
        out["neg_net_issuance"] = -(ratio - 1) if 0.6 <= ratio <= 4 else None
    return out
