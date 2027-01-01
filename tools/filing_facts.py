"""filing_facts.json: reported figures with their source, for when the data vendor is behind.

yfinance can lag a results day by weeks, and for non-US issuers there is no machine feed at all,
so the figures a thesis rests on get typed in from a release. Typed-in numbers are where errors
hide, so each one carries where it came from. One fact:

  {"metric": "revenue", "value": 39100, "unit": "EURm", "period_end": "2026-09-30",
   "basis": "reported",                    # reported | guided | derived
   "source_url": "https://...", "doc_title": "FY2026 press release",
   "locator": "p.3 table 'Key figures'",   # page / slide / section, or 'XBRL us-gaap:Revenues'
   "quote": "Revenue rose 13% to EUR 39.1 billion",   # <= 300 chars, verbatim; required unless XBRL
   "extracted_utc": "2026-11-11T09:40:00Z",
   "derived_from": ["revenue", "ebit"]}    # required when basis == derived

The file lives in <run>/sources/filing_facts.json (tracked, unlike logs/). US filers do not need
hand entry: `python edgar_filings.py facts <TICKER>` builds the same shape from SEC XBRL
companyfacts, with the filing date of every value, so it is point-in-time.

CLI:
  python filing_facts.py check <filing_facts.json>     exit 1 on any invalid fact
  python filing_facts.py show  <filing_facts.json>     latest value per metric
"""
import datetime
import json
import sys

from common import jprint, main_guard

BASES = ("reported", "guided", "derived")
REQUIRED = ("metric", "value", "unit", "period_end", "basis", "source_url", "locator")
MAX_QUOTE = 300

# metric -> XBRL concepts tried in order (us-gaap first, then ifrs-full for 20-F / 40-F filers)
CONCEPTS = {
    "revenue": ["us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax", "us-gaap:Revenues",
                "us-gaap:SalesRevenueNet", "ifrs-full:Revenue"],
    "operating_income": ["us-gaap:OperatingIncomeLoss", "ifrs-full:ProfitLossFromOperatingActivities"],
    "net_income": ["us-gaap:NetIncomeLoss", "ifrs-full:ProfitLossAttributableToOwnersOfParent", "ifrs-full:ProfitLoss"],
    "eps_diluted": ["us-gaap:EarningsPerShareDiluted", "ifrs-full:DilutedEarningsLossPerShare"],
    "operating_cash_flow": ["us-gaap:NetCashProvidedByUsedInOperatingActivities",
                            "ifrs-full:CashFlowsFromUsedInOperatingActivities"],
    "capex": ["us-gaap:PaymentsToAcquirePropertyPlantAndEquipment", "us-gaap:PaymentsToAcquireProductiveAssets",
              "us-gaap:PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
              "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"],
    "total_assets": ["us-gaap:Assets", "ifrs-full:Assets"],
    "equity": ["us-gaap:StockholdersEquity", "ifrs-full:EquityAttributableToOwnersOfParent"],
    "cash": ["us-gaap:CashAndCashEquivalentsAtCarryingValue", "ifrs-full:CashAndCashEquivalents"],
    "long_term_debt": ["us-gaap:LongTermDebt", "us-gaap:LongTermDebtNoncurrent", "ifrs-full:NoncurrentPortionOfNoncurrentBorrowings"],
    "shares_outstanding": ["dei:EntityCommonStockSharesOutstanding"],
}
ANNUAL_FORMS = ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A")
QUARTER_FORMS = ("10-Q", "6-K")
DEAD_SERIES_DAYS = 500
_INSTANT = {"total_assets", "equity", "cash", "long_term_debt", "shares_outstanding"}


def _iso(x):
    try:
        return datetime.date.fromisoformat(str(x)[:10])
    except (TypeError, ValueError):
        return None


def validate(facts):
    """-> list of error strings (empty = valid). `facts` is the parsed JSON (a list)."""
    if not isinstance(facts, list):
        return ["filing_facts must be a JSON list of fact objects"]
    errs, metrics = [], set()
    for i, f in enumerate(facts):
        tag = f"fact {i}" + (f" ({f.get('metric')})" if isinstance(f, dict) and f.get("metric") else "")
        if not isinstance(f, dict):
            errs.append(f"{tag}: not an object")
            continue
        for k in REQUIRED:
            if f.get(k) in (None, ""):
                errs.append(f"{tag}: missing {k}")
        v = f.get("value")
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))):
            errs.append(f"{tag}: value must be a number")
        if f.get("period_end") and _iso(f["period_end"]) is None:
            errs.append(f"{tag}: period_end must be YYYY-MM-DD")
        if f.get("basis") and f["basis"] not in BASES:
            errs.append(f"{tag}: basis must be one of {'/'.join(BASES)}")
        url = str(f.get("source_url") or "")
        if url and not url.startswith(("https://", "http://")):
            errs.append(f"{tag}: source_url must be an http(s) URL")
        q = f.get("quote")
        xbrl = str(f.get("locator") or "").startswith("XBRL")
        if q is not None and not isinstance(q, str):
            errs.append(f"{tag}: quote must be a string")
        elif isinstance(q, str) and len(q) > MAX_QUOTE:
            errs.append(f"{tag}: quote is {len(q)} chars (max {MAX_QUOTE})")
        if not xbrl and f.get("basis") in ("reported", "guided") and not (isinstance(q, str) and q.strip()):
            errs.append(f"{tag}: a {f['basis']} figure needs the verbatim quote it was read from")
        if f.get("basis") == "derived":
            d = f.get("derived_from")
            if not (isinstance(d, list) and d and all(isinstance(x, str) for x in d)):
                errs.append(f"{tag}: derived figure needs derived_from: [metric, ...]")
        if isinstance(f.get("metric"), str):
            metrics.add(f["metric"])
    for i, f in enumerate(facts):
        if isinstance(f, dict) and f.get("basis") == "derived":
            for src in f.get("derived_from") or []:
                if isinstance(src, str) and src not in metrics:
                    errs.append(f"fact {i} ({f.get('metric')}): derived_from {src!r} is not a metric in this file")
    return errs


_RANK = {"reported": 2, "guided": 1, "derived": 0}


def _latest_by(facts, keep, key):
    out = {}
    for f in facts:
        if not isinstance(f, dict) or "metric" not in f or not keep(f):
            continue
        k = key(f)
        if f["metric"] not in out or k > out[f["metric"]][0]:
            out[f["metric"]] = (k, f)
    return {m: f for m, (_, f) in out.items()}


def latest(facts):
    """{metric: fact}: per metric the latest REPORTED fact; only when a metric has no reported fact
    does the latest of any other basis stand in. A guided figure with a later date never displaces
    an actual (see latest_guided for guidance). Ties on period_end: the later source wins."""
    reported = _latest_by(facts, lambda f: f.get("basis") == "reported",
                          lambda f: (str(f.get("period_end")), str(f.get("filed") or "")))
    anyb = _latest_by(facts, lambda f: True,
                      lambda f: (str(f.get("period_end")), _RANK.get(f.get("basis"), -1)))
    return {m: reported.get(m, anyb[m]) for m in anyb}


def latest_guided(facts):
    """{metric: fact}: the latest GUIDED fact per metric (metrics without guidance are absent)."""
    return _latest_by(facts, lambda f: f.get("basis") == "guided",
                      lambda f: (str(f.get("period_end")), str(f.get("filed") or "")))


def numbers(facts):
    """Every numeric value in the file, for the THESIS provenance check."""
    return [f["value"] for f in facts if isinstance(f, dict) and isinstance(f.get("value"), (int, float))
            and not isinstance(f.get("value"), bool)]


# ------------------------------------------------------------------ SEC XBRL companyfacts
def _days(row):
    a, b = _iso(row.get("start")), _iso(row.get("end"))
    return (b - a).days if a and b else None


def parse_asof(asof):
    """None / '' -> None (no point-in-time filter). A non-empty value must parse as YYYY-MM-DD:
    a typo silently disabling the filter would leak later restatements into an earlier run."""
    if asof is None or str(asof).strip() == "":
        return None
    d = _iso(asof)
    if d is None:
        raise ValueError(f"--asof {asof!r} is not a valid date (use YYYY-MM-DD)")
    return d


_Q_MIN, _Q_MAX = 80, 100          # a single fiscal quarter, in days
_YTD_MIN, _YTD_MAX = 150, 290     # 6- and 9-month year-to-date flows in a 10-Q


def _pick_quarter_flow(rows):
    """Latest quarter value for a duration metric from quarter-form rows. 10-Q cash-flow lines are
    reported year-to-date, so for the latest period end with no ~90-day fact the quarter is
    YTD(end) minus the same-start YTD ending one quarter earlier. -> (row, extra) | None.
    extra is {} for a plain quarter, a dict of derivation fields, or {"_ytd": True}."""
    qrows = [r for r in rows if (_days(r) is not None and (_Q_MIN <= _days(r) <= _Q_MAX
                                                           or _YTD_MIN <= _days(r) <= _YTD_MAX))]
    if not qrows:
        return None
    end = max(r["end"] for r in qrows)
    plain = [r for r in qrows if r["end"] == end and _Q_MIN <= _days(r) <= _Q_MAX]
    if plain:
        return max(plain, key=lambda r: r["filed"]), {}
    ytd = max((r for r in qrows if r["end"] == end), key=lambda r: r["filed"])
    ytd_days = _days(ytd)
    prior = [r for r in rows if r.get("start") == ytd.get("start") and r["end"] < end
             and _days(r) is not None and 60 <= ytd_days - _days(r) <= 110
             and str(r.get("form") or "").startswith(QUARTER_FORMS)]
    if not prior:
        return ytd, {"_ytd": True}
    p = max(prior, key=lambda r: (r["end"], r["filed"]))
    return ytd, {"derivation": "ytd_difference", "ytd_value": ytd["val"], "prior_ytd_value": p["val"],
                 "prior_ytd_end": p["end"], "_prior": p}


def quarter_gaps(facts):
    """Per-metric warnings when the quarter value returned is older than the latest quarter-form
    period end seen for any metric (the stale-Q1-under-a-Q2-10-Q bug). -> list of strings."""
    ends = [str(f.get("period_end")) for f in facts if f.get("period") in ("quarter", "ytd")
            and f.get("metric") != "shares_outstanding" and _iso(f.get("period_end"))]
    if not ends:
        return []
    newest = max(ends)
    out = []
    for f in facts:
        if f.get("period") == "quarter" and f.get("metric") != "shares_outstanding" and _iso(f.get("period_end")):
            lag = (_iso(newest) - _iso(f["period_end"])).days
            if lag > 7:
                out.append(f"{f['metric']}: latest quarter value is for {f['period_end']} but another metric "
                           f"has a quarter-form period ending {newest}: the newer quarter is missing or "
                           f"unextractable for this metric (do not read it as current)")
    return out


def extract_companyfacts(cf, cik, asof=None, concepts=None):
    """SEC companyfacts JSON -> filing_facts list: per metric the latest ANNUAL value and the
    latest QUARTER value, each with its form, filing date and accession. Pure.

    `asof` (YYYY-MM-DD) keeps only values FILED on or before that date, which is what makes this
    point-in-time: a later restatement cannot leak into an earlier run. A malformed `asof` raises.

    Flow metrics in a Q2/Q3 10-Q arrive year-to-date: the quarter is derived as YTD minus the prior
    YTD (fact carries derivation: ytd_difference); with the prior leg missing the YTD value is emitted
    as period "ytd" instead of a wrong quarter."""
    cut = parse_asof(asof)
    out = []
    facts = (cf or {}).get("facts") or {}
    for metric, names in (concepts or CONCEPTS).items():
        # Pool every alias: issuers change tags over time (NVDA moved revenue from `Revenues` to
        # `RevenueFromContract...` in 2022), so "first concept with data" returns a dead series.
        rows = []
        for name in names:
            tax, tag = name.split(":")
            units = ((facts.get(tax) or {}).get(tag) or {}).get("units") or {}
            for unit, vals in units.items():
                for r in vals:
                    if r.get("val") is None or _iso(r.get("end")) is None or _iso(r.get("filed")) is None:
                        continue
                    if cut and _iso(r["filed"]) > cut:
                        continue
                    rows.append(dict(r, unit=unit, concept=name))
        if not rows:
            continue
        instant = metric in _INSTANT

        def pick(kind):
            sel = []
            for r in rows:
                d = _days(r)
                form = str(r.get("form") or "")
                if kind == "annual" and form not in ANNUAL_FORMS:
                    continue
                if kind == "quarter" and not form.startswith(QUARTER_FORMS):
                    continue
                if kind == "quarter" and not instant:
                    sel.append(r)       # duration filtering (quarter vs YTD) is _pick_quarter_flow's job
                    continue
                ok = True if instant else (d is not None and 340 <= d <= 380)
                if ok:
                    sel.append(r)
            if not sel:
                return None, {}
            if kind == "quarter" and not instant:
                got = _pick_quarter_flow(sel)
                return got if got else (None, {})
            # latest period; for one period the LATEST filing wins (a restatement supersedes)
            return max(sel, key=lambda r: (r["end"], r["filed"])), {}

        for kind in ("annual", "quarter"):
            r, extra = pick(kind)
            if r is None:
                continue
            acc = str(r.get("accn") or "")
            fact = {
                "metric": metric, "value": r["val"], "unit": r["unit"], "period_end": r["end"],
                "period": kind, "period_start": r.get("start"), "basis": "reported",
                "source_url": (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
                               if acc else f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={int(cik)}"),
                "doc_title": f"{r.get('form')} filed {r.get('filed')}", "locator": f"XBRL {r['concept']}",
                "quote": "", "form": r.get("form"), "filed": r.get("filed"), "accession": acc or None,
                "fiscal_year": r.get("fy"), "fiscal_period": r.get("fp"),
            }
            if extra.get("_ytd"):
                fact["period"] = "ytd"
                fact["locator"] += " (year-to-date only; prior YTD leg missing, no quarter derivable)"
            elif extra.get("derivation"):
                p = extra["_prior"]
                fact["value"] = round(r["val"] - p["val"], 10)
                fact["derivation"] = "ytd_difference"
                fact["ytd_value"], fact["prior_ytd_value"] = extra["ytd_value"], extra["prior_ytd_value"]
                fact["prior_ytd_end"] = extra["prior_ytd_end"]
                fact["period_start"] = (_iso(p["end"]) + datetime.timedelta(days=1)).isoformat()
                fact["filed"] = max(r["filed"], p["filed"])
                fact["locator"] += f" (derived: YTD to {r['end']} minus YTD to {p['end']}, ytd_difference)"
            out.append(fact)
    # drop dead series: a tag the issuer stopped using years ago is not "the latest" anything
    newest = max((_iso(r["period_end"]) for r in out), default=None)
    if newest:
        out = [r for r in out if (newest - _iso(r["period_end"])).days <= DEAD_SERIES_DAYS]
    return out


# metric -> XBRL concepts for the point-in-time screen legs (tools/screen_backtest.py). Kept apart from
# CONCEPTS, which feeds the live fact packs. Aliases are pooled: for one fiscal period the latest filing
# wins whatever tag it used (issuers switch tags, NVDA's revenue moved in 2022).
HISTORY_CONCEPTS = {
    "revenue": CONCEPTS["revenue"],
    "gross_profit": ["us-gaap:GrossProfit", "ifrs-full:GrossProfit"],
    "cost_of_revenue": ["us-gaap:CostOfRevenue", "us-gaap:CostOfGoodsAndServicesSold", "us-gaap:CostOfGoodsSold",
                        "ifrs-full:CostOfSales"],
    "sga": ["us-gaap:SellingGeneralAndAdministrativeExpense", "ifrs-full:SellingGeneralAndAdministrativeExpense",
            "ifrs-full:AdministrativeExpense"],
    "operating_income": CONCEPTS["operating_income"],
    "net_income": ["us-gaap:NetIncomeLoss", "ifrs-full:ProfitLossAttributableToOwnersOfParent",
                   "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic", "us-gaap:ProfitLoss", "ifrs-full:ProfitLoss"],
    "operating_cash_flow": CONCEPTS["operating_cash_flow"] + [
        "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        "ifrs-full:CashFlowsFromUsedInOperatingActivitiesContinuingOperations"],
    # Lower-ranked tags for filers that never use the common ones: Lilly's other PP&E, Verizon's other productive
    # assets since 2020, and the combined IFRS line for property, plant and intangibles (SAP, Rio Tinto).
    "capex": CONCEPTS["capex"] + [
        "us-gaap:PaymentsToAcquireOtherPropertyPlantAndEquipment", "us-gaap:PaymentsToAcquireOtherProductiveAssets",
        "ifrs-full:PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwillInvestmentPropertyAndOtherNoncurrentAssets"],
    # IFRS telecoms and pharma spend mostly on intangibles (spectrum, software, licences); the PP&E line alone
    # understates their capex several-fold. US-GAAP intangibles are left out, as yfinance's capex line is PP&E.
    "capex_intangibles": ["ifrs-full:PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities"],
    "total_assets": CONCEPTS["total_assets"],
    "current_liabilities": ["us-gaap:LiabilitiesCurrent", "ifrs-full:CurrentLiabilities"],
    "pretax_income": ["us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                      "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
                      "ifrs-full:ProfitLossBeforeTax"],
    "interest_expense": ["us-gaap:InterestExpense", "us-gaap:InterestExpenseDebt", "ifrs-full:InterestExpense",
                         "ifrs-full:FinanceCosts"],
    "equity": ["us-gaap:StockholdersEquity", "ifrs-full:EquityAttributableToOwnersOfParent",
               "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", "ifrs-full:Equity"],
    "receivables": ["us-gaap:AccountsReceivableNetCurrent", "us-gaap:ReceivablesNetCurrent",
                    "ifrs-full:TradeAndOtherCurrentReceivables", "ifrs-full:CurrentTradeReceivables"],
    "inventory": ["us-gaap:InventoryNet", "ifrs-full:Inventories"],
    "payables": ["us-gaap:AccountsPayableCurrent", "us-gaap:AccountsPayableAndAccruedLiabilitiesCurrent",
                 "ifrs-full:TradeAndOtherCurrentPayables", "ifrs-full:CurrentTradePayables"],
    "debt_noncurrent": ["us-gaap:LongTermDebtNoncurrent", "us-gaap:LongTermDebtAndCapitalLeaseObligations",
                        "ifrs-full:NoncurrentPortionOfNoncurrentBorrowings", "ifrs-full:NoncurrentBorrowings",
                        "ifrs-full:LongtermBorrowings"],
    "debt_total": ["us-gaap:LongTermDebt", "us-gaap:DebtAndCapitalLeaseObligations",
                   "us-gaap:DebtLongtermAndShorttermCombinedAmount", "ifrs-full:Borrowings"],
    "debt_current": ["us-gaap:LongTermDebtCurrent", "us-gaap:DebtCurrent", "ifrs-full:CurrentBorrowings",
                     "ifrs-full:CurrentPortionOfLongtermBorrowings",
                     "ifrs-full:CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings"],
    "shares_outstanding": ["dei:EntityCommonStockSharesOutstanding", "ifrs-full:NumberOfSharesOutstanding",
                           "us-gaap:CommonStockSharesOutstanding"],
    "shares_wavg": ["us-gaap:WeightedAverageNumberOfSharesOutstandingBasic", "ifrs-full:WeightedAverageShares"],
}


def extract_history(cf, concepts=None):
    """SEC companyfacts JSON -> every reported value of each metric, one row per (concept, unit, period,
    filing): {metric, value, unit, start, end, filed, form, accession, concept}. Pure. Nothing is picked
    or filtered by date: restatements stay as separate rows carrying their own filing date, so a caller
    that keeps rows filed before a date sees what was known then. Rows with no value or an
    unparseable end or filing date are dropped; `start` is None for balance-sheet instants."""
    out = []
    facts = (cf or {}).get("facts") or {}
    for metric, names in (concepts or HISTORY_CONCEPTS).items():
        for rank, name in enumerate(names):
            tax, tag = name.split(":")
            for unit, vals in (((facts.get(tax) or {}).get(tag) or {}).get("units") or {}).items():
                for r in vals:
                    if r.get("val") is None or _iso(r.get("end")) is None or _iso(r.get("filed")) is None:
                        continue
                    out.append({"metric": metric, "value": r["val"], "unit": unit, "start": r.get("start"),
                                "end": r["end"], "filed": r["filed"], "form": str(r.get("form") or ""),
                                "accession": str(r.get("accn") or ""), "concept": name, "rank": rank})
    return out


def main():
    if len(sys.argv) < 3 or sys.argv[1] not in ("check", "show"):
        raise ValueError("usage: python filing_facts.py check|show <filing_facts.json>")
    with open(sys.argv[2], encoding="utf-8") as fh:
        facts = json.load(fh)
    errs = validate(facts)
    if sys.argv[1] == "check":
        jprint({"ok": not errs, "facts": len(facts) if isinstance(facts, list) else 0, "errors": errs})
        if errs:
            sys.exit(1)
    else:
        jprint({"latest": latest(facts) if not errs else None,
                "latest_guided": latest_guided(facts) if not errs else None, "errors": errs or None})


if __name__ == "__main__":
    main_guard(main)
