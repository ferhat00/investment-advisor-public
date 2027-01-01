#!/usr/bin/env python3
"""Pack validator: deterministic checks on a run's data pack, written to <run>/quarantine.json.

  python tools/pack_validate.py <run> [--ticker T] [--no-write]

Checks, each a pure function over the pack files at the run root:
  - ads_share_count   an ADS of more than one share: confirm the share basis (ratio from config/entities.json)
  - mcap_consistency  price x shares_out vs market_cap (a 100x gap is a GBp / GBP unit mix)
  - ttm_vs_annual     TTM revenue / EBITDA against the latest fiscal year (0.5x..2x)
  - decimal_shift     a scale series (revenue, gross profit, assets, equity) that jumps >= 80x in a year
  - sign_flip_scale   revenue that is negative, or EBITDA above revenue
  - dividend_zero     a vendor dividend yield of 0 while the statements show dividends paid
  - staleness         the pack's own fundamentals.stale banner, carried through
  - 52w_print         a quoted 52-week high/low more than 8% beyond every close of the year in prices.csv
  - insider_label     edgar.json from the classifier before Form 4 codes, which read substantial-holder /
                      institutional notices and share-plan or DRIP purchases as insider buying
  - known_defect      every config/data_defects.json entry for the same issuer (or the same listing, with
                      `listing_only`), and `peers` entries for matching rows of valuation_comps.json;
                      `unless_labelled` entries are dropped when the file states its currency basis
Each item: {field, value, check, severity (error | warn | info), suggested_fix, source}. The validator
never changes a pack file and never raises on a malformed one: an unreadable file is an `info` item.
tools/run_pack.py runs it after every pack; seats read quarantine.json in round 1.
"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = "quarantine.json"
RANK = {"info": 0, "warn": 1, "error": 2}
# Scale series only: profits, cash and debt can move 10-300x for real (a swing to profit, a raise).
SERIES = ("revenue", "gross_profit", "total_assets", "equity")
SHIFT_X = 80      # a unit error is ~100x (pence/pounds) or 1000x (thousands/millions)


def _item(field, value, check, severity, fix, source="pack_validate"):
    return {"field": field, "value": value, "check": check, "severity": severity, "suggested_fix": fix,
            "source": source}


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def check_ads(ticker, quote):
    """An ADS of more than one share: the quote alone cannot show whether shares_out is ordinary shares or
    ADS-equivalents (price x shares = market_cap either way), and Yahoo has used ordinary shares for
    BIDU and BABA. Warn with both candidate counts; config/data_defects.json carries the confirmed cases."""
    import entities
    ratio = entities.ads_ratio(ticker)
    px, sh = _num(quote.get("price")), _num(quote.get("shares_out"))
    if not ratio or ratio <= 1 or not (px and sh):
        return []
    return [_item("data_pack.json:quote.shares_out", sh,
                  f"ads_share_count: {ticker} is an ADS of {ratio:g} shares; confirm shares_out is ADS-equivalent. "
                  f"If it counts ordinary shares, market_cap and every per-share value are {ratio:g}x too high",
                  "warn", f"ADS-equivalent count would be {sh / ratio:,.0f} (market cap {px * sh / ratio:,.0f}); "
                          f"check the latest 20-F / annual report share count before per-share work")]


def check_mcap(quote):
    px, sh, mc = _num(quote.get("price")), _num(quote.get("shares_out")), _num(quote.get("market_cap"))
    if not (px and sh and mc):
        return []
    r = px * sh / mc
    if 80 <= r <= 120:
        return [_item("data_pack.json:quote.market_cap", mc,
                      f"mcap_consistency: price x shares is {r:.0f}x market_cap (price in pence, market cap in pounds)",
                      "warn", "divide the price by 100 before comparing it with per-share values from statements")]
    if abs(r - 1) > 0.15:
        return [_item("data_pack.json:quote.market_cap", mc,
                      f"mcap_consistency: price x shares_out / market_cap = {r:.2f} (expected about 1)",
                      "warn", "check the share count (dual class, ADS, buyback) before using per-share values")]
    return []


def check_ttm(quote, trends):
    out = []
    for qk, tk in (("revenue_ttm", "revenue"), ("ebitda_ttm", None)):
        ttm = _num(quote.get(qk))
        series = (trends or {}).get(tk) if tk else None
        fy = _num(series[0]) if isinstance(series, list) and series else None
        if ttm and fy and fy > 0:
            r = ttm / fy
            if not 0.5 <= r <= 2:
                out.append(_item(f"data_pack.json:quote.{qk}", ttm,
                                 f"ttm_vs_annual: TTM is {r:.2f}x the latest fiscal year ({fy:,.0f})", "warn",
                                 "check the TTM sum of the last four quarters against the filing; an acquisition, "
                                 "a currency or a unit change can each explain it"))
    return out


def check_series(trends):
    out = []
    years = (trends or {}).get("fiscal_years") or []
    for k in SERIES:
        s = (trends or {}).get(k)
        if not isinstance(s, list):
            continue
        vals = [_num(x) for x in s]
        for i in range(len(vals) - 1):
            a, b = vals[i], vals[i + 1]
            if a and b and a * b > 0 and max(abs(a), abs(b)) / min(abs(a), abs(b)) >= SHIFT_X:
                yr = years[i] if i < len(years) else f"index {i}"
                out.append(_item(f"data_pack.json:financial_trends.{k}", a,
                                 f"decimal_shift: {k} moves {abs(a) / abs(b):.1f}x between adjacent fiscal years "
                                 f"(at {yr})", "warn",
                                 "check the filing for a unit change (thousands vs millions), a restatement or a "
                                 "transformational deal before using the series"))
                break
    rev = [_num(x) for x in (trends or {}).get("revenue") or []]
    if rev and rev[0] is not None and rev[0] < 0:
        out.append(_item("data_pack.json:financial_trends.revenue", rev[0], "sign_flip_scale: negative revenue",
                         "error", "the series is corrupt; source revenue from the filing"))
    return out


def check_ebitda_vs_revenue(quote):
    e, r = _num(quote.get("ebitda_ttm")), _num(quote.get("revenue_ttm"))
    if e and r and r > 0 and e > r * 1.05:
        return [_item("data_pack.json:quote.ebitda_ttm", e, f"sign_flip_scale: EBITDA {e:,.0f} above revenue {r:,.0f}",
                      "error", "one of the two fields is in another unit or currency; source both from the filing")]
    return []


def check_dividend(quote, trends):
    y = quote.get("dividend_yield_pct")
    paid = [_num(x) for x in (trends or {}).get("dividends_paid") or []]
    if _num(y) == 0 and paid and paid[0] and paid[0] < 0:
        return [_item("data_pack.json:quote.dividend_yield_pct", y,
                      f"dividend_zero: vendor dividend yield is 0 but the latest statements show {abs(paid[0]):,.0f} "
                      "of dividends paid", "warn",
                      "take the yield from the declared dividend (dividend.json or the issuer's release)")]
    return []


def check_staleness(fund):
    if isinstance(fund, dict) and fund.get("stale"):
        return [_item("data_pack.json:fundamentals", fund.get("latest_fiscal_period_end"),
                      "staleness: " + str(fund.get("banner") or fund.get("reason") or "fundamentals are stale"),
                      "warn", "source the reported figures (edgar_filings.py facts, or sources/filing_facts.json)")]
    return []


HILO_X = 1.08     # a quoted 52-week extreme this far beyond every close in prices.csv is a bad print


def check_52w_print(quote, run_dir):
    """The quoted 52-week high/low against the closes of the last year in prices.csv."""
    import csv
    try:
        with open(os.path.join(run_dir, "prices.csv"), encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return []
    closes = [c for c in (_num(r.get("Close") or r.get("close")) for r in rows[-252:]) if c and c > 0]
    if len(closes) < 120:
        return []
    out = []
    hi, lo = _num(quote.get("52w_high")), _num(quote.get("52w_low"))
    if hi and hi > max(closes) * HILO_X:
        out.append(_item("data_pack.json:quote.52w_high", hi,
                         f"52w_print: the quoted 52-week high is {100 * (hi / max(closes) - 1):.1f}% above the highest "
                         f"close in prices.csv ({max(closes):.6g}); a bad intraday print is likely", "warn",
                         "use the highest close in prices.csv as the 52-week high"))
    if lo and lo * HILO_X < min(closes):
        out.append(_item("data_pack.json:quote.52w_low", lo,
                         f"52w_print: the quoted 52-week low is {100 * (1 - lo / min(closes)):.1f}% below the lowest "
                         f"close in prices.csv ({min(closes):.6g}); a bad intraday print is likely", "warn",
                         "use the lowest close in prices.csv as the 52-week low"))
    return out


def check_insiders(run_dir):
    """edgar.json built before insider rows were classified by Form 4 code (no `form4_status`): that
    classifier read every vendor "bought" row as insider buying, so UK / ASX substantial-holder and
    institutional notices and share-plan or DRIP purchases made "clustered insider buying" (RIO.L, Feb 2026)."""
    try:
        with open(os.path.join(run_dir, "edgar.json"), encoding="utf-8-sig") as fh:
            ins = (json.load(fh) or {}).get("insiders")
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(ins, dict) or "form4_status" in ins or not ins.get("read"):
        return []
    read = str(ins["read"])
    if "buying" not in read and "selling" not in read:
        return []
    return [_item("edgar.json:insiders", read,
                  "insider_label: built by the pre-Form-4 classifier, which counted holder / institutional notices "
                  "and plan or DRIP purchases as insider trades; this label is unverified",
                  "error" if "buying" in read else "warn",
                  "re-run `tools/py tools/edgar_filings.py all <TICKER>`: only open-market purchases (Form 4 code P) "
                  "by officers and directors are insider buying, and an issuer that files no Form 4 reads "
                  "'insider buying not available'")]


def states_basis(run_dir, field):
    """True when the pack file (or the comps row) `field` points at says which currency and share basis it was
    converted to, as valuation.py does by default. Correcting such a value again would convert it twice."""
    name, _, path = field.partition(":")
    try:
        with open(os.path.join(run_dir, name), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return False
    row = d.get(path) if isinstance(d, dict) else None
    return isinstance(d, dict) and bool(d.get("_basis") or (isinstance(row, dict) and row.get("basis")))


def known_defects(ticker, path=None, peers=(), run_dir=None):
    """Registry entries for the subject; and for each peer, the entries marked `"peers": true` (their
    `{ticker}` field placeholder takes the peer's ticker, e.g. its row in valuation_comps.json). An entry marked
    `"unless_labelled": true` is dropped when the run's own file states its basis."""
    import entities
    try:
        with open(path or os.path.join(ROOT, "config", "data_defects.json"), encoding="utf-8") as fh:
            reg = json.load(fh)
    except (OSError, ValueError) as e:
        return [_item("config/data_defects.json", None, f"registry unreadable: {e}", "info", "fix the registry file")]
    out = []
    for d in reg.get("defects", []):
        # `listing_only`: the defect belongs to one listing (a London quote of a USD reporter), not to the
        # issuer's other listings, so match the ticker itself rather than the entity.
        same = (lambda a, b: a.upper() == b.upper()) if d.get("listing_only") else entities.same_entity
        names = [ticker] + ([p for p in peers if not entities.same_entity(p, ticker)] if d.get("peers") else [])
        for name in names:
            if any(same(name, t) for t in d.get("tickers", [])):
                field = str(d.get("field")).replace("{ticker}", name)
                if d.get("unless_labelled") and run_dir and states_basis(run_dir, field):
                    continue
                who = "" if name == ticker else f" (peer {name})"
                out.append(dict(_item(field, None,
                                      f"known_defect {d.get('id')}{who}: {d.get('check')}", d.get("severity", "warn"),
                                      d.get("fix"), d.get("source") or "config/data_defects.json"),
                                known_defect=d.get("id")))
    return out


def comps_peers(run_dir):
    try:
        with open(os.path.join(run_dir, "valuation_comps.json"), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return []
    return [k for k in d if isinstance(d, dict) and not k.startswith("_")] if isinstance(d, dict) else []


def validate(run_dir, ticker=None, defects_path=None):
    """-> {ticker, checked_utc, counts, items}. Never raises on pack content."""
    items = []
    try:
        with open(os.path.join(run_dir, "data_pack.json"), encoding="utf-8") as fh:
            pack = json.load(fh)
    except (OSError, ValueError) as e:
        pack = {}
        items.append(_item("data_pack.json", None, f"unreadable: {type(e).__name__}", "info",
                           "re-run the market_data_pack job"))
    quote = pack.get("quote") or {}
    ticker = ticker or quote.get("ticker") or os.path.basename(os.path.normpath(run_dir)).split("-", 3)[-1]
    trends = pack.get("financial_trends") or {}
    for fn in (lambda: check_ads(ticker, quote), lambda: check_mcap(quote), lambda: check_ttm(quote, trends),
               lambda: check_series(trends), lambda: check_ebitda_vs_revenue(quote),
               lambda: check_dividend(quote, trends),
               lambda: check_staleness(pack.get("fundamentals")), lambda: check_52w_print(quote, run_dir),
               lambda: check_insiders(run_dir),
               lambda: known_defects(ticker, defects_path, comps_peers(run_dir), run_dir)):
        try:
            for it in fn():
                same = [x for x in items if x["field"] == it["field"]]
                if it.get("known_defect") and same and RANK[same[0]["severity"]] >= RANK[it["severity"]]:
                    it.update(severity="info", check="also flagged by a live check above; " + it["check"])
                items.append(it)
        except Exception as e:      # a check bug must not break the pack
            items.append(_item("pack_validate", None, f"check failed: {type(e).__name__}: {e}", "info",
                               "report the failing check"))
    counts = {s: sum(1 for i in items if i["severity"] == s) for s in ("error", "warn", "info")}
    return {"ticker": ticker, "checked_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "counts": counts, "items": items}


def write(run_dir, res):
    path = os.path.join(run_dir, OUT)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(res, fh, indent=2, default=str)
        fh.write("\n")
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    ap.add_argument("--ticker")
    ap.add_argument("--no-write", action="store_true")
    a = ap.parse_args()
    res = validate(a.run, a.ticker)
    if not a.no_write:
        res["written"] = write(a.run, res)
    jprint(res)


if __name__ == "__main__":
    main_guard(main)
