"""Market data + shared data-pack builder.
CLI:
  python market_data.py quote NVDA
  python market_data.py trends NVDA
  python market_data.py margins NVDA           -> 4y margin trajectory + operating leverage
  python market_data.py pack NVDA [outdir]     -> writes prices.csv + data_pack.json
"""
import sys, os, json
import pandas as pd
import yfinance as yf
from common import SECTOR_ETF, jprint, rnd, yf_history, _ser, main_guard, pct100
from yahoo_urllib import revenue_note

# SPDR sector ETFs — the sector benchmark used to decontaminate a name's own move (residual
# reversal) and to read relative sentiment. The map lives in common.SECTOR_ETF.
_SECTOR_ETF = SECTOR_ETF

def _sector_etf(sector):
    return _SECTOR_ETF.get(sector)

def _analyst_distribution(t):
    """Buy/Hold/Sell COUNT distribution (not just the consensus key), plus the same distribution
    one and three months ago so a rec-CHANGE can be derived (Jegadeesh-Kim-Krische-Lee 2004:
    the revision predicts, the biased level does not). Newer yfinance exposes t.recommendations
    with relative-month periods (0m,-1m,-2m,-3m). Degrades to {} if unavailable."""
    keys = ["strongBuy", "buy", "hold", "sell", "strongSell"]
    try:
        r = t.recommendations
        if r is None or getattr(r, "empty", True):
            return {}
        r = r.reset_index()
        def row_for(period):
            if "period" in r.columns:
                sub = r[r["period"] == period]
                return sub.iloc[0] if not sub.empty else None
            return None
        def dist(row):
            if row is None:
                return None
            return {k: int(row.get(k, 0) or 0) for k in keys}
        cur = dist(row_for("0m")) or dist(r.iloc[0])
        out = {"current": cur, "prior_1m": dist(row_for("-1m")), "prior_3m": dist(row_for("-3m"))}
        return {k: v for k, v in out.items() if v}
    except Exception:
        return {}

def quote(ticker):
    t = yf.Ticker(ticker)
    i = t.info or {}
    qt = i.get("quoteType")
    try:
        import fund_tools as _FT
        itype = _FT._instrument_type(ticker, i)
    except Exception:
        itype = qt
    out = {
        "ticker": ticker,
        "name": i.get("longName") or i.get("shortName"),
        "price": i.get("currentPrice") or i.get("regularMarketPrice"),
        "currency": i.get("currency"),
        "market_cap": i.get("marketCap"),
        "quote_type": qt,
        "instrument_type": itype,
        "sector": i.get("sector"), "industry": i.get("industry"),
        "country": i.get("country"),
        "pe_ttm": rnd(i.get("trailingPE")), "pe_fwd": rnd(i.get("forwardPE")),
        "ps_ttm": rnd(i.get("priceToSalesTrailing12Months")),
        "pb": rnd(i.get("priceToBook")),
        "ev_ebitda": rnd(i.get("enterpriseToEbitda")),
        "dividend_yield_pct": rnd((i.get("dividendYield") or 0) * (100 if (i.get("dividendYield") or 0) < 1 else 1)),
        "beta": rnd(i.get("beta")),
        "52w_high": i.get("fiftyTwoWeekHigh"), "52w_low": i.get("fiftyTwoWeekLow"),
        "short_pct_float": pct100(i.get("shortPercentOfFloat")),
        "shares_short": i.get("sharesShort"),
        "shares_short_prior_month": i.get("sharesShortPriorMonth"),
        "short_ratio_dtc": rnd(i.get("shortRatio"), 2),   # Yahoo days-to-cover
        "analyst_target_mean": i.get("targetMeanPrice"),
        "analyst_target_median": i.get("targetMedianPrice"),
        "analyst_target_high": i.get("targetHighPrice"),
        "analyst_target_low": i.get("targetLowPrice"),
        "analyst_rec": i.get("recommendationKey"),
        "analyst_rec_mean": rnd(i.get("recommendationMean"), 2),  # 1=strongBuy .. 5=strongSell
        "analyst_distribution": _analyst_distribution(t),
        "n_analysts": i.get("numberOfAnalystOpinions"),
        "sector_etf": _sector_etf(i.get("sector")),
        "next_earnings": str(i.get("earningsTimestamp", "")),
        "shares_out": i.get("sharesOutstanding"),
        "total_cash": i.get("totalCash"), "total_debt": i.get("totalDebt"),
        "fcf_ttm": i.get("freeCashflow"), "ebitda_ttm": i.get("ebitda"),
        **({"ebitda_note": i["ebitdaNote"]} if i.get("ebitdaNote") else {}),
        "revenue_ttm": i.get("totalRevenue"),
        "gross_margin_pct": rnd((i.get("grossMargins") or 0) * 100),
        "op_margin_pct": rnd((i.get("operatingMargins") or 0) * 100),
        "roe_pct": rnd((i.get("returnOnEquity") or 0) * 100),
        "rev_growth_pct": rnd((i.get("revenueGrowth") or 0) * 100),
        "earnings_growth_pct": rnd((i.get("earningsGrowth") or 0) * 100),
    }
    vehicle = (str(qt or "").upper() in ("ETF", "MUTUALFUND")
               or itype in ("TRUST-heuristic", "ETC-heuristic"))
    if vehicle:
        try:
            import fund_tools as _FT
            out["fund_profile"] = _FT.profile(ticker)
        except Exception as e:
            out["fund_profile"] = {"error": str(e)}
        out["operating_metrics_disapplied"] = True
    return out

def financial_trends(ticker, years=4):
    """Annual statement trends (most recent first)."""
    t = yf.Ticker(ticker)
    out = {}
    try:
        inc, bal, cf = t.income_stmt, t.balance_sheet, t.cashflow
        def row(df, names):
            for n in names:
                if n in df.index:
                    return [rnd(v, 0) for v in df.loc[n].head(years).tolist()]
            return None
        out["fiscal_years"] = [str(c.date()) for c in inc.columns[:years]]
        out["revenue"] = row(inc, ["Total Revenue"])
        if revenue_note(inc):
            out["revenue_note"] = revenue_note(inc)
        out["gross_profit"] = row(inc, ["Gross Profit"])
        out["operating_income"] = row(inc, ["Operating Income", "EBIT"])
        out["net_income"] = row(inc, ["Net Income"])
        out["interest_expense"] = row(inc, ["Interest Expense"])
        out["total_assets"] = row(bal, ["Total Assets"])
        out["total_debt"] = row(bal, ["Total Debt"])
        out["cash"] = row(bal, ["Cash And Cash Equivalents", "Cash Cash Equivalents And Short Term Investments"])
        out["equity"] = row(bal, ["Stockholders Equity", "Common Stock Equity"])
        out["retained_earnings"] = row(bal, ["Retained Earnings"])
        out["working_capital"] = row(bal, ["Working Capital"])
        out["ocf"] = row(cf, ["Operating Cash Flow"])
        out["capex"] = row(cf, ["Capital Expenditure"])
        out["fcf"] = row(cf, ["Free Cash Flow"])
        out["buybacks"] = row(cf, ["Repurchase Of Capital Stock"])
        out["dividends_paid"] = row(cf, ["Cash Dividends Paid", "Common Stock Dividend Paid"])
    except Exception as e:
        out["error"] = str(e)
    return out

def _margins_from_trends(ft):
    """Margin trajectory + operating leverage from an already-built financial_trends dict (no
    extra fetch). Growth durability lives in the TREND — gross-margin expansion as revenue scales,
    and operating leverage (Δoperating-income% ÷ Δrevenue% > 1) — which a single snapshot hides.
    Series are most-recent-first, matching financial_trends."""
    rev, gp = ft.get("revenue"), ft.get("gross_profit")
    op, fcf = ft.get("operating_income"), ft.get("fcf")

    def pct(nu, de):
        nu, de = nu or [], de or []
        return [rnd(100 * n / d, 1) if (n is not None and d) else None for n, d in zip(nu, de)]

    out = {"fiscal_years": ft.get("fiscal_years"), "gross_margin_pct": pct(gp, rev),
           "operating_margin_pct": pct(op, rev), "fcf_margin_pct": pct(fcf, rev)}
    if rev and len(rev) >= 2 and rev[0] and rev[1]:
        d_rev = rev[0] / rev[1] - 1
        out["revenue_growth_pct"] = rnd(100 * d_rev, 1)
        if op and op[0] is not None and op[1]:
            out["operating_leverage"] = rnd((op[0] / op[1] - 1) / d_rev, 2) if d_rev else None
        if gp and gp[0] is not None and gp[1] is not None and (rev[0] - rev[1]):
            out["incremental_gross_margin_pct"] = rnd(100 * (gp[0] - gp[1]) / (rev[0] - rev[1]), 1)
    gm = out["gross_margin_pct"] or []
    if len([x for x in gm if x is not None]) >= 2 and gm[0] is not None and gm[-1] is not None:
        dg = gm[0] - gm[-1]
        out["gross_margin_trend"] = ("expanding with scale" if dg > 1 else "compressing" if dg < -1 else "stable")
    ol = out.get("operating_leverage")
    out["read"] = ("operating leverage positive (op income growing faster than revenue)" if (ol and ol > 1)
                   else "de-leveraging (op income lagging revenue)" if (ol is not None and ol < 1) else "n/a")
    return out


def margins_trend(ticker, years=4):
    """CLI wrapper: 4y gross/operating/FCF-margin progression + operating leverage."""
    return {"ticker": ticker, **_margins_from_trends(financial_trends(ticker, years))}


_SUBSCRIPTION_KWS = ("software", "internet", "saas", "application", "cloud",
                     "information technology services", "interactive media", "streaming")


def _is_software_like(q):
    """Auto-detect software/subscription names to surface SaaS unit-economics in the pack. Industry
    keyword match, or a high-gross-margin tech/communication name (the scalable-software signature)."""
    industry = (q.get("industry") or "").lower()
    sector = q.get("sector") or ""
    gm = q.get("gross_margin_pct") or 0
    if any(k in industry for k in _SUBSCRIPTION_KWS):
        return True
    return sector in ("Technology", "Communication Services") and gm >= 60


def _growth_quality_block(ticker, q):
    """Auto-surfaced SaaS/subscription durability metrics: Rule of 40 + S&M magic number
    (unit_economics.py), so the growth agent sees them in the pack without a separate call."""
    from unit_economics import rule40, magic_number
    block = {"detected_as": "software/subscription-like",
             "basis": "auto-surfaced Rule of 40 + S&M magic number (unit_economics.py)"}
    for key, fn in (("rule40", rule40), ("magic_number", magic_number)):
        try:
            block[key] = fn(ticker)
        except Exception as e:
            block[key] = {"error": str(e)}
    return block


def _market_context():
    """Market-wide fear/vol level (VIX) — the sentiment-regime backdrop against which a single
    name's extreme is judged. Fear is high => contrarian longs into panic are better odds."""
    ctx = {}
    try:
        v = yf_history("^VIX", period="6mo")["Close"]
        vix = float(v.iloc[-1]); med = float(v.median())
        ctx["vix"] = rnd(vix, 2)
        ctx["vix_6m_median"] = rnd(med, 2)
        ctx["vix_state"] = ("elevated/fear" if vix > 1.25 * med else "complacent" if vix < 0.8 * med else "normal")
    except Exception as e:
        ctx["vix"] = None; ctx["error"] = str(e)
    return ctx

STALE_ANNUAL_DAYS = 330    # a print this long after the latest fiscal year-end covers the NEXT year
OVERDUE_ANNUAL_DAYS = 440  # 12 months + ~75 days of reporting lag: a later year must have been reported


STALE_QUARTER_DAYS = 140   # one quarter + a 45-50 day reporting lag
QUARTER_PRINT_LAG_DAYS = 100  # a print later than this after the latest quarter-end covers a newer quarter


def fundamentals_staleness(fiscal_years, last_earnings, as_of, quarter_ends=None):
    """Is the newest statement older than what the company has already reported?

    yfinance can lag a results day by weeks: on ENR's FY26 print the pack still carried
    FY2025-09-30 as its latest year and nothing said so. Pure function of dates.
    Annual: stale when (a) the last earnings date is >= 330 days after the latest fiscal year-end, i.e.
    that print was the NEXT full year's results, or (b) the latest year-end is > 440 days old.
    Quarterly (when `quarter_ends`, the quarterly statement period ends, is given): `stale_quarter`
    when the newest quarter-end is > 140 days before `as_of`, or the last earnings date is > 100 days
    after it (a newer quarter has printed that the statements do not hold). Either makes `stale` true.
    Three states: stale True / False / None (unknown: no dates to judge from).
    -> {latest_fiscal_period_end, latest_quarter_end, last_earnings, age_days, quarter_age_days, stale,
        stale_annual, stale_quarter, reason, quarter_reason, banner}."""
    import datetime as _dt

    def d(x):
        try:
            return _dt.date.fromisoformat(str(x)[:10])
        except (TypeError, ValueError):
            return None
    ends = sorted(x for x in (d(y) for y in fiscal_years or []) if x)
    qends = sorted(x for x in (d(y) for y in quarter_ends or []) if x)
    today, le = d(as_of), d(last_earnings)
    out = {"latest_fiscal_period_end": ends[-1].isoformat() if ends else None,
           "latest_quarter_end": qends[-1].isoformat() if qends else None,
           "last_earnings": le.isoformat() if le else None, "age_days": None, "quarter_age_days": None,
           "stale": None, "stale_annual": None, "stale_quarter": None,
           "reason": None, "quarter_reason": None, "banner": None}
    annual_reason = None
    if ends and today is not None:
        age = (today - ends[-1]).days
        out["age_days"] = age
        if le and (le - ends[-1]).days >= STALE_ANNUAL_DAYS:
            out["stale_annual"] = True
            annual_reason = (f"results were published on {le} but the latest annual statement is still "
                             f"FY ending {ends[-1]}: the data source has not ingested the new year")
        elif age > OVERDUE_ANNUAL_DAYS:
            out["stale_annual"] = True
            annual_reason = f"latest annual statement (FY ending {ends[-1]}) is {age} days old"
        else:
            out["stale_annual"] = False
    if qends and today is not None:
        qage = (today - qends[-1]).days
        out["quarter_age_days"] = qage
        if qage > STALE_QUARTER_DAYS:
            out["stale_quarter"] = True
            out["quarter_reason"] = (f"latest quarterly statement (period ending {qends[-1]}) is {qage} days old "
                                     f"(> {STALE_QUARTER_DAYS}): at least one newer quarter should have been reported")
        elif le and (le - qends[-1]).days > QUARTER_PRINT_LAG_DAYS:
            out["stale_quarter"] = True
            out["quarter_reason"] = (f"results were published on {le} but the latest quarterly statement is still "
                                     f"the quarter ending {qends[-1]}: the data source has not ingested the new quarter")
        else:
            out["stale_quarter"] = False
    known = [x for x in (out["stale_annual"], out["stale_quarter"]) if x is not None]
    if not known:
        out["reason"] = "no fiscal year-end dates in the statements; staleness unknown"
        if not ends and not qends:
            return out
        out["reason"] = "statement dates unusable (no as-of date); staleness unknown"
        return out
    out["stale"] = any(known)
    if out["stale"]:
        out["reason"] = "; ".join(r for r in (annual_reason, out["quarter_reason"]) if r)
        out["banner"] = ("STALE FUNDAMENTALS: " + out["reason"] + ". Valuation outputs built on these statements "
                         "are out of date; take the reported figures from the issuer's release into "
                         "sources/filing_facts.json (or `edgar_filings.py facts` for US filers)")
    return out


def _last_earnings_checked(ticker):
    """-> (last_earnings | None, error string | None). A failure is reported, not swallowed."""
    try:
        import datetime as _dt
        import event_calendar
        return event_calendar.ticker_events(ticker, _dt.date.today(), []).get("last_earnings"), None
    except Exception as e:
        return None, f"last-earnings lookup failed ({type(e).__name__}: {e})"


def _last_earnings(ticker):
    return _last_earnings_checked(ticker)[0]


def _quarter_ends(ticker):
    """-> (list of quarterly statement period-end dates, error | None)."""
    try:
        q = yf.Ticker(ticker).quarterly_income_stmt
        cols = [str(c.date()) for c in q.columns] if q is not None and not q.empty else []
        return cols, (None if cols else "quarterly income statement is empty")
    except Exception as e:
        return [], f"quarterly statement lookup failed ({type(e).__name__}: {e})"


def price_stats(px):
    close = px["Close"]
    n = len(close)
    returns = close.pct_change().dropna()

    def ret(days):
        return rnd(100 * (close.iloc[-1] / close.iloc[-1 - days] - 1)) if n > days else None

    available_dd = 100 * ((close / close.cummax()) - 1).min()
    available_high = 100 * (close.iloc[-1] / close.max() - 1)
    return {
        "price_source": px.attrs.get("price_source"),
        "price_adjusted": px.attrs.get("adjusted"),
        "price_coverage_start": px.attrs.get("coverage_start") or str(px.index[0].date()),
        "history_rows": n,
        "last": rnd(close.iloc[-1]),
        "ret_1m_pct": ret(21),
        "ret_3m_pct": ret(63),
        "ret_1y_pct": ret(252),
        "vol_1y_ann_pct": rnd(100 * returns.tail(252).std() * (252 ** 0.5)) if len(returns) >= 252 else None,
        "vol_available_ann_pct": rnd(100 * returns.std() * (252 ** 0.5)),
        "max_dd_5y_pct": rnd(available_dd) if n > 1260 else None,
        "max_dd_available_pct": rnd(available_dd),
        "off_52w_high_pct": rnd(100 * (close.iloc[-1] / close.tail(252).max() - 1)) if n >= 252 else None,
        "off_available_high_pct": rnd(available_high),
    }


def build_pack(ticker, outdir):
    os.makedirs(outdir, exist_ok=True)
    px = yf_history(ticker, period="5y")
    px_path = os.path.join(outdir, "prices.csv")
    px.to_csv(px_path)
    q = quote(ticker)
    ft = financial_trends(ticker)
    as_of = str(pd.Timestamp.now().date())
    last_e, e_err = _last_earnings_checked(ticker)
    qends, q_err = _quarter_ends(ticker)
    fundamentals = fundamentals_staleness(ft.get("fiscal_years"), last_e, as_of, quarter_ends=qends)
    fgaps = [g for g in (e_err, q_err) if g]
    if fgaps:
        fundamentals["gaps"] = fgaps
    pack = {
        "as_of": as_of,
        "quote": q,
        "market_context": _market_context(),
        "financial_trends": ft,
        "fundamentals": fundamentals,
        "margins": _margins_from_trends(ft),
        "price_stats": price_stats(px),
    }
    if _is_software_like(q):
        pack["growth_quality"] = _growth_quality_block(ticker, q)
    path = os.path.join(outdir, "data_pack.json")
    with open(path, "w") as f:
        json.dump(pack, f, indent=2, default=_ser)
    jprint({"wrote": [px_path, path]})
    return pack

def main():
    cmd, ticker = sys.argv[1], sys.argv[2]
    if cmd == "quote":
        jprint(quote(ticker))
    elif cmd == "trends":
        jprint(financial_trends(ticker))
    elif cmd == "margins":
        jprint(margins_trend(ticker))
    elif cmd == "pack":
        outdir = sys.argv[3] if len(sys.argv) > 3 else f"theses/{ticker}"
        build_pack(ticker, outdir)

if __name__ == "__main__":
    main_guard(main)
