"""Insider transactions, ownership structure, and SEC-filing red flags.

Insider read follows Lakonishok-Lee (2001): open-market purchases are the informative
signal, and clusters of >=3 distinct insiders buying within 30 days carry the most weight;
officer trades are more informative than director trades. Only an officer's or director's
open-market purchase (Form 4 code P, read from the Form 4 XML) is insider buying; grants (A),
plan / DRIP / 10b5-1 purchases, exercises (M), 10% holders and 13D/13G filings are counted
apart. An issuer that files no Form 4 (a non-US listing, or a foreign private issuer on 20-F /
40-F) gets `insider_buying: "not available"`: its vendor rows are uncoded RNS / ASX notices. Filing flags follow the forensic
literature: 8-K items 4.01/4.02 (auditor change / non-reliance on prior financials),
NT 10-K / NT 10-Q late filings, and S-1/424B dilution events.

CLI:
  python edgar_filings.py insiders <TICKER>   # Form 4 coded 6m/12m insider buy/sell + clusters
  python edgar_filings.py holders <TICKER>    # institutional top holders, concentration, insider %
  python edgar_filings.py flags <TICKER>      # keyless SEC EDGAR filing red flags (US/ADR only)
  python edgar_filings.py all <TICKER>
"""
import json
import os
import re
import sys
import time
import urllib.request
import pandas as pd
from common import jprint, rnd, safe, main_guard, _cached

COVERAGE = "US + ADR EDGAR filers only — LSE/EU local filers not covered"
_EDGAR_UA = "Investment-Advisor research " + os.environ.get("EDGAR_CONTACT_EMAIL", "research@example.com")
_last_edgar_call = [0.0]


def _edgar_get(url, ttl=None):
    """Fetch EDGAR JSON keyless with the declared UA, paced <=10 req/s, TTL-cached."""
    def _fetch():
        wait = 0.12 - (time.time() - _last_edgar_call[0])
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={"User-Agent": _EDGAR_UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
        _last_edgar_call[0] = time.time()
        return json.loads(raw)
    return _cached("edgar", url, _fetch, ttl=ttl)


# --- insiders ---------------------------------------------------------------
# Insider buying is an open-market purchase of shares (Form 4 transaction code P) by an officer or a
# director: the Lakonishok-Lee signal. The code comes from the Form 4 itself (General Instruction 8) and the
# relationship from its reportingOwnerRelationship block. Everything else in a vendor "insider" feed is
# counted apart and never read as buying: grants and awards (A), plan, DRIP and 10b5-1 purchases, option
# exercises (M/X/C/O), trades by 10% owners and other non-insider filers, 13D/13G holder filings, and the
# uncoded dealing and substantial-holding notices (UK RNS, ASX) of issuers that file no Form 4 at all.

METHOD = "form4_codes"
CLASSES = ("open_market_buy", "open_market_sell", "grant_award", "plan_purchase", "option_exercise",
           "holder_transaction", "other")
_FORM4_CLASS = {"P": "open_market_buy", "S": "open_market_sell", "A": "grant_award", "I": "plan_purchase",
                "M": "option_exercise", "X": "option_exercise", "C": "option_exercise", "O": "option_exercise"}
_EXERCISE = ("M", "X", "C", "O")
# A footnote on a P row that makes it a plan purchase (aff10b5One on the filing does the same).
_PLAN_RE = re.compile(r"dividend reinvest|\bdrip\b|stock purchase plan|share purchase plan|\bespp\b|401\(k\)|"
                      r"savings plan|share incentive plan|partnership shares|matching shares|10b5-1", re.I)
_ENTITY_RE = re.compile(r"\b(plc|ltd|limited|inc|llc|llp|lp|corp|corporation|company|companies|s\.a|sa|ag|nv|se|"
                        r"gmbh|pty|bank|group|holdings?|holdco|trust|fund|management|capital|asset|investments?|"
                        r"securities|partners|advisors|advisers|superannuation|pension)\b", re.I)
_HOLDER_FORMS = ("SC 13D", "SC 13G", "SCHEDULE 13D", "SCHEDULE 13G")
MAX_FORM4 = 150         # most recent Form 4s read per run: one EDGAR request each, cached 30 days
CLUSTER_READ = ("clustered insider buying: >=3 officers/directors bought in the open market (Form 4 code P) "
                "within 30 days (strong bullish per Lakonishok-Lee)")


def _x(node, path):
    el = node.find(path) if node is not None else None
    return (el.text or "").strip() if el is not None else ""


def _yes(node, path):
    return _x(node, path).lower() in ("1", "true")


def _fnum(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def parse_form4(doc, issuer_cik=None):
    """One Form 4 / 4/A ownershipDocument -> its transactions, each with the Form 4 code and the filer's
    relationship to the issuer. [] when the filing is about another issuer: an issuer's EDGAR feed also
    carries the Form 4s it files as a holder of someone else. The derivative-table mirror of an option
    exercise is dropped (the stock-side row carries it)."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(doc.encode("utf-8") if isinstance(doc, str) else doc)
    icik = _x(root, "issuer/issuerCik")
    if issuer_cik is not None and icik.isdigit() and int(icik) != int(issuer_cik):
        return []
    owners = root.findall("reportingOwner")
    rel = {k: any(_yes(o, "reportingOwnerRelationship/" + k) for o in owners)
           for k in ("isDirector", "isOfficer", "isTenPercentOwner", "isOther")}
    names = " / ".join(n for n in (_x(o, "reportingOwnerId/rptOwnerName") for o in owners) if n)
    title = next((t for t in (_x(o, "reportingOwnerRelationship/officerTitle") for o in owners) if t), "")
    notes = {f.get("id"): " ".join(f.itertext()) for f in root.findall("footnotes/footnote")}
    plan_doc = _yes(root, "aff10b5One")
    rows = []
    for path, deriv in (("nonDerivativeTable/nonDerivativeTransaction", False),
                        ("derivativeTable/derivativeTransaction", True)):
        for t in root.findall(path):
            code = _x(t, "transactionCoding/transactionCode").upper()
            if deriv and code in _EXERCISE:
                continue
            shares = _fnum(_x(t, "transactionAmounts/transactionShares/value"))
            price = _fnum(_x(t, "transactionAmounts/transactionPricePerShare/value"))
            text = " ".join(notes.get(f.get("id"), "") for f in t.iter("footnoteId"))
            rows.append({"date": _x(t, "transactionDate/value")[:10], "insider": names, "title": title,
                         "director": rel["isDirector"], "officer": rel["isOfficer"],
                         "ten_pct_owner": rel["isTenPercentOwner"], "other_relation": rel["isOther"],
                         "code": code, "derivative": deriv, "plan": plan_doc or bool(_PLAN_RE.search(text)),
                         "shares": shares, "price": price,
                         "value": round(shares * price, 2) if shares and price else 0.0})
    return rows


def classify(row):
    """One transaction (Form 4 code + filer relationship) -> one of CLASSES. Only an officer's or director's
    open-market purchase of shares that is not a plan purchase is `open_market_buy`."""
    if not (row.get("officer") or row.get("director")):
        return "holder_transaction" if row.get("ten_pct_owner") or row.get("other_relation") else "other"
    cls = _FORM4_CLASS.get(str(row.get("code") or "").upper(), "other")
    if row.get("derivative") and cls in ("open_market_buy", "open_market_sell"):
        return "other"                  # options or warrants traded, not shares
    if cls == "open_market_buy" and row.get("plan"):
        return "plan_purchase"
    return cls


def _is_officer(position):
    p = str(position or "").lower()
    if "director" in p and "officer" not in p:
        return False
    return any(k in p for k in ["officer", "chief", "ceo", "cfo", "coo", "president",
                                "counsel", "vp", "vice pres", "treasurer", "secretary"])


# Yahoo's wording of a Form 4 row. Notice wording ("Bought" / "Sold" / "Increase" / "Decrease at price") is not
# a Form 4 and maps to no code.
_YF_FORM4 = (("purchase at price", "P"), ("sale at price", "S"), ("award", "A"), ("grant", "A"),
             ("exercise", "M"), ("conversion", "M"), ("gift", "G"))


def yahoo_form4_rows(df):
    """Fallback when the Form 4s themselves cannot be read: Yahoo's insider rows, coded from Yahoo's wording
    of the Form 4 (_YF_FORM4) and its Position field. Yahoo carries no plan or 10b5-1 marker, so plan purchases
    cannot be told apart on this path; rows in notice wording get no code and are never counted."""
    rows = []
    for r in df.to_dict("records"):
        text = str(r.get("Text") or "").lower()
        pos = str(r.get("Position") or "")
        pos = "" if pos.lower() == "nan" else pos
        rows.append({"date": str(r.get("Start Date") or "")[:10], "insider": str(r.get("Insider") or ""),
                     "title": pos, "director": "director" in pos.lower(), "officer": _is_officer(pos),
                     "ten_pct_owner": "beneficial owner" in pos.lower() or "10%" in pos,
                     "other_relation": False, "code": next((c for k, c in _YF_FORM4 if k in text), ""),
                     "derivative": False, "plan": False, "shares": _fnum(r.get("Shares")), "price": None,
                     "value": _fnum(r.get("Value")) or 0.0})
    return rows


def _window_stats(df, months, today):
    w = df[df["date"] >= today - pd.DateOffset(months=months)]
    buys, sells = w[w["side"] == "buy"], w[w["side"] == "sell"]
    return {
        "buy_count": int(len(buys)),
        "sell_count": int(len(sells)),
        "buy_value": rnd(buys["value"].sum(), 0),
        "sell_value": rnd(sells["value"].sum(), 0),
        "net_value": rnd(buys["value"].sum() - sells["value"].sum(), 0),
        "distinct_buyers": int(buys["insider"].nunique()),
        "distinct_sellers": int(sells["insider"].nunique()),
        "officer_buys": int(buys["officer"].sum()),
        "director_buys": int((buys["director"] & ~buys["officer"]).sum()),
        "officer_sells": int(sells["officer"].sum()),
        "director_sells": int((sells["director"] & ~sells["officer"]).sum()),
    }


def _buy_clusters(df):
    """>=3 distinct insiders buying within any 30-day window (Lakonishok-Lee cluster)."""
    buys = df[df["side"] == "buy"].sort_values("date")
    clusters = []
    for d in buys["date"].unique():
        d = pd.Timestamp(d)
        w = buys[(buys["date"] >= d) & (buys["date"] <= d + pd.Timedelta(days=30))]
        names = sorted(w["insider"].unique())
        if len(names) >= 3:
            clusters.append({"window_start": d.strftime("%Y-%m-%d"),
                             "distinct_buyers": len(names), "insiders": names,
                             "total_value": rnd(w["value"].sum(), 0)})
    # keep non-overlapping maximal windows only
    dedup, last_end = [], None
    for c in clusters:
        start = pd.Timestamp(c["window_start"])
        if last_end is None or start > last_end:
            dedup.append(c)
            last_end = start + pd.Timedelta(days=30)
    return dedup


def summarize(rows, today=None):
    """Coded transactions -> the insider read over the 12 months to `today`. Only officers' and directors'
    open-market trades (open_market_buy / open_market_sell) enter the windows, the clusters and the read;
    every class is counted in by_class_12m."""
    today = pd.Timestamp(today or pd.Timestamp.today()).normalize()
    cols = ["date", "insider", "officer", "director", "value", "cls"]
    df = pd.DataFrame([dict(r, cls=classify(r)) for r in rows], columns=cols)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    df = df[(df["date"] >= today - pd.DateOffset(months=12)) & (df["date"] <= today)].copy()
    df["value"] = pd.to_numeric(df["value"], errors="coerce").fillna(0.0)
    df["officer"], df["director"] = df["officer"].astype(bool), df["director"].astype(bool)
    df["side"] = df["cls"].map({"open_market_buy": "buy", "open_market_sell": "sell"}).fillna("other")
    clusters = _buy_clusters(df)
    n6 = _window_stats(df, 6, today)
    if clusters:
        label, read = "clustered insider buying", CLUSTER_READ
    elif n6["buy_count"] and (n6["net_value"] or 0) > 0:
        label = "net insider buying"
        read = "net insider buying (open-market purchases by officers/directors, 6m)"
    elif n6["sell_count"]:
        label = "net insider selling"
        read = "net insider selling (weakly informative — routine diversification dominates)"
    else:
        label = read = "no open-market insider purchases or sales in 6m"
    return {
        "window_6m": n6,
        "window_12m": _window_stats(df, 12, today),
        "by_class_12m": {c: {"count": int((df["cls"] == c).sum()),
                             "value": rnd(df.loc[df["cls"] == c, "value"].sum(), 0),
                             "filers": int(df.loc[df["cls"] == c, "insider"].nunique())} for c in CLASSES},
        "buy_clusters_12m": clusters,
        "cluster_flag": bool(clusters),
        "excluded_rows_12m": int((df["side"] == "other").sum()),
        "label": label,
        "read": read,
    }


def _is_person(name):
    """Yahoo names a person in a UK / ASX notice 'Surname (Given)'; anything else is an institution,
    a fund, a trust or the issuer itself."""
    n = str(name or "").strip()
    return bool(re.fullmatch(r"[^()]+\([^()]+\)", n)) and not _ENTITY_RE.search(n)


def uncoded_summary(df, today=None):
    """Yahoo rows for an issuer that files no Form 4 (UK RNS PDMR dealings, ASX substantial-holding
    notices), counted by who filed them. Never read as buying or selling: they carry no transaction code, so a
    share-plan or DRIP purchase cannot be told from an open-market one, nor an institution's trade from a
    director's."""
    today = pd.Timestamp(today or pd.Timestamp.today()).normalize()
    d = pd.DataFrame({"date": pd.to_datetime(df["Start Date"], errors="coerce"),
                      "name": df["Insider"].astype(str),
                      "text": df["Text"].fillna("").astype(str).str.lower() if "Text" in df else ""})
    d = d[(d["date"] >= today - pd.DateOffset(months=12)) & (d["date"] <= today)]
    person = d["name"].map(_is_person).astype(bool)
    bought = d["text"].str.contains("bought|purchase|increase", regex=True)
    return {
        "rows_12m": int(len(d)),
        "entity_rows": int((~person).sum()),
        "entity_names": int(d.loc[~person, "name"].nunique()),
        "entity_names_sample": sorted(d.loc[~person, "name"].unique())[:10],
        "person_rows": int(person.sum()),
        "person_names": int(d.loc[person, "name"].nunique()),
        "person_purchase_rows": int((person & bought).sum()),
        "note": "uncoded dealing / holding notices: no transaction code, so plan or DRIP purchases cannot be "
                "told from open-market ones; not read as insider buying or selling",
    }


def filer_status(sub):
    """EDGAR submissions -> 'form4_filer' (a domestic filer: 10-K / 10-Q, Section 16 applies),
    'foreign_private_issuer' (20-F / 40-F / 6-K and no 10-K: exempt from Section 16, files no Form 4),
    or 'unknown'."""
    forms = {str(f).upper().split("/")[0] for f in (sub.get("filings", {}).get("recent", {}).get("form") or [])}
    if forms & {"10-K", "10-Q", "10-KT", "10-QT"}:
        return "form4_filer"
    if forms & {"20-F", "40-F", "6-K"}:
        return "foreign_private_issuer"
    return "form4_filer" if forms & {"3", "4"} else "unknown"


def holder_filings(sub, today=None):
    """Schedule 13D / 13G filings in the issuer's EDGAR feed over 12 months: holder filings, not insider
    trades. The feed also holds 13D/13Gs the issuer files on other companies."""
    today = pd.Timestamp(today or pd.Timestamp.today()).normalize()
    cutoff = (today - pd.DateOffset(months=12)).strftime("%Y-%m-%d")
    rec = sub.get("filings", {}).get("recent", {})
    rows = [{"form": f, "date": d, "accession": a}
            for f, d, a in zip(rec.get("form") or [], rec.get("filingDate") or [], rec.get("accessionNumber") or [])
            if str(f).upper().startswith(_HOLDER_FORMS) and cutoff <= str(d) <= today.strftime("%Y-%m-%d")]
    return {"count_12m": len(rows), "latest": rows[:10],
            "note": "Schedule 13D/13G in the issuer's EDGAR feed: holder filings, never counted as insider buying"}


def _edgar_get_text(url, ttl=None):
    """Fetch an EDGAR document as text, paced and cached like _edgar_get."""
    def _fetch():
        wait = 0.12 - (time.time() - _last_edgar_call[0])
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={"User-Agent": _EDGAR_UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
        _last_edgar_call[0] = time.time()
        return raw.decode("utf-8", "replace")
    return _cached("edgar", url, _fetch, ttl=ttl)


def form4_rows(cik, sub, today=None):
    """Read the issuer's Form 4s filed in the last 12 months (newest MAX_FORM4) -> (rows, filings, failed)."""
    today = pd.Timestamp(today or pd.Timestamp.today()).normalize()
    cutoff = (today - pd.DateOffset(months=12)).strftime("%Y-%m-%d")
    rec = sub.get("filings", {}).get("recent", {})
    idx = [(a, doc) for f, d, a, doc in zip(rec.get("form") or [], rec.get("filingDate") or [],
                                             rec.get("accessionNumber") or [], rec.get("primaryDocument") or [])
           if f in ("4", "4/A") and str(d) >= cutoff and str(doc).lower().endswith(".xml")][:MAX_FORM4]
    rows, failed = [], 0
    for acc, doc in idx:
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{doc.rsplit('/', 1)[-1]}"
        try:
            rows += parse_form4(_edgar_get_text(url, ttl=30 * 86400), cik)
        except Exception:
            failed += 1
    if idx and failed == len(idx):
        raise RuntimeError(f"none of {len(idx)} Form 4 documents could be read")
    return rows, len(idx), failed


def _yahoo_insiders(ticker):
    import yfinance as yf
    return yf.Ticker(ticker).insider_transactions


def _not_available(out, reason, yf_df, today):
    out.update({"insider_buying": "not available", "reason": reason, "cluster_flag": None,
                "buy_clusters_12m": [], "label": "insider buying not available",
                "read": f"insider buying not available: {reason}. Vendor rows are uncoded dealing / holding "
                        "notices, counted apart and not read as buying or selling",
                "uncoded_notices_12m": (uncoded_summary(yf_df, today)
                                        if yf_df is not None and not getattr(yf_df, "empty", True) else None)})
    return out


def insiders(ticker, today=None):
    """Insider read from Form 4 transaction codes. An issuer that files no Form 4 (a non-US listing, or a
    foreign private issuer on 20-F / 40-F) gets `insider_buying: "not available"`, never an inferred read."""
    today = pd.Timestamp(today or pd.Timestamp.today()).normalize()
    errs = []
    out = {"ticker": ticker, "coverage": COVERAGE, "method": METHOD}
    cik = safe(lambda: _cik_for(ticker), "edgar_cik", errs)
    sub = (safe(lambda: _edgar_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json"), "edgar_submissions",
                errs) if cik else None)
    status = filer_status(sub) if sub else ("not_us_filer" if cik is None and not errs else "unknown")
    out["form4_status"] = status
    if sub:
        out["holder_filings_12m"] = holder_filings(sub, today)
    if status in ("not_us_filer", "foreign_private_issuer"):
        yf_df = safe(lambda: _yahoo_insiders(ticker), "yahoo_insider_transactions", errs)
        reason = (f"{ticker} is not an SEC-registered ticker (a non-US listing), so it has no Form 4 transaction codes"
                  if status == "not_us_filer" else
                  f"{ticker} is a foreign private issuer (20-F / 40-F / 6-K), exempt from Section 16: it files no Form 4")
        _not_available(out, reason, yf_df, today)
    else:
        rows, source = None, None
        if status == "form4_filer":
            got = safe(lambda: form4_rows(cik, sub, today), "sec_form4", errs)
            if got is not None:
                rows, source = got[0], "sec_form4"
                out["form4_filings_read"] = got[1] - got[2]
                if got[2]:
                    errs.append(f"sec_form4: {got[2]} of {got[1]} Form 4 documents unreadable")
        if rows is None:
            yf_df = safe(lambda: _yahoo_insiders(ticker), "yahoo_insider_transactions", errs)
            rows = yahoo_form4_rows(yf_df) if yf_df is not None and not getattr(yf_df, "empty", True) else []
            source = "yahoo_form4_text"
            if not any(r["code"] for r in rows):
                _not_available(out, "no Form 4-coded rows (EDGAR unreadable and the vendor rows carry no Form 4 "
                                    "wording)", yf_df, today)
                rows = None
        if rows is not None:
            out.update({"insider_buying": "available", "source": source, **summarize(rows, today),
                        "note": "insider buying = open-market purchases (Form 4 code P) by officers/directors; "
                                "grants, plan / DRIP / 10b5-1 purchases, exercises, 10% holders and 13D/13G "
                                "filings are counted apart in by_class_12m / holder_filings_12m"
                                + ("; Yahoo fallback: plan purchases cannot be separated"
                                   if source == "yahoo_form4_text" else "")})
    if errs:
        out["gaps"] = errs
    return out


# --- holders ----------------------------------------------------------------

def holders(ticker):
    import yfinance as yf
    errs = []
    t = yf.Ticker(ticker)
    ih = safe(lambda: t.institutional_holders, "institutional_holders", errs)
    mh = safe(lambda: t.major_holders, "major_holders", errs)
    out = {"ticker": ticker, "coverage": COVERAGE}
    if ih is not None and not getattr(ih, "empty", True):
        top = [{"holder": r["Holder"], "pct_held": rnd(100 * r.get("pctHeld"), 2),
                "value": rnd(r.get("Value"), 0),
                "pct_change": rnd(100 * r.get("pctChange"), 1) if r.get("pctChange") is not None else None,
                "date_reported": str(pd.Timestamp(r["Date Reported"]).date()) if r.get("Date Reported") is not None else None}
               for _, r in ih.iterrows()]
        pct = pd.to_numeric(ih["pctHeld"], errors="coerce").dropna()
        out["top_institutional_holders"] = top
        out["top5_concentration_pct"] = rnd(100 * pct.head(5).sum(), 1)
        out["top10_concentration_pct"] = rnd(100 * pct.head(10).sum(), 1)
    else:
        out["top_institutional_holders"] = None
    if mh is not None and not getattr(mh, "empty", True):
        mv = mh["Value"] if "Value" in mh.columns else mh.iloc[:, 0]
        g = lambda k: rnd(100 * float(mv[k]), 2) if k in mv.index else None
        out["insider_pct_held"] = g("insidersPercentHeld")
        out["institutions_pct_held"] = g("institutionsPercentHeld")
        out["institutions_pct_float"] = g("institutionsFloatPercentHeld")
        out["institutions_count"] = int(mv["institutionsCount"]) if "institutionsCount" in mv.index else None
    if errs:
        out["gaps"] = errs
    return out


# --- EDGAR flags ------------------------------------------------------------

def _cik_for(ticker):
    m = _edgar_get("https://www.sec.gov/files/company_tickers.json", ttl=7 * 86400)
    tk = ticker.upper().replace(".", "-")  # EDGAR uses BRK-B style
    for v in m.values():
        if v.get("ticker", "").upper() == tk:
            return int(v["cik_str"])
    return None


def flags(ticker):
    out = {"ticker": ticker, "coverage": COVERAGE}
    cik = _cik_for(ticker)
    if cik is None:
        out.update({"edgar": None, "note": "not a US/ADR EDGAR filer"})
        return out
    sub = _edgar_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    rec = sub.get("filings", {}).get("recent", {})
    f = pd.DataFrame({"form": rec.get("form", []),
                      "date": pd.to_datetime(rec.get("filingDate", []), errors="coerce"),
                      "items": rec.get("items", [""] * len(rec.get("form", []))),
                      "accession": rec.get("accessionNumber", [])})
    today = pd.Timestamp.today()
    m24, m12 = today - pd.DateOffset(months=24), today - pd.DateOffset(months=12)

    def _rows(mask):
        return [{"form": r["form"], "date": str(r["date"].date()), "items": r["items"] or None,
                 "accession": r["accession"]} for _, r in f[mask].iterrows()]

    k8 = f["form"].str.startswith("8-K") & (f["date"] >= m24)
    auditor_change = _rows(k8 & f["items"].astype(str).str.contains("4.01", regex=False))
    non_reliance = _rows(k8 & f["items"].astype(str).str.contains("4.02", regex=False))
    late = _rows(f["form"].isin(["NT 10-K", "NT 10-Q", "NT 10-K/A", "NT 10-Q/A"]) & (f["date"] >= m24))
    dilution = _rows((f["form"].str.startswith("S-1") | f["form"].str.startswith("424B")) & (f["date"] >= m12))
    out.update({
        "edgar": {
            "cik": cik,
            "entity": sub.get("name"),
            "auditor_change_8k_401_24m": auditor_change,
            "non_reliance_8k_402_24m": non_reliance,
            "late_filings_nt_24m": late,
            "dilution_filings_12m": dilution,
            "recent_filings_scanned": int(len(f)),
        },
        "flag_count": len(auditor_change) + len(non_reliance) + len(late) + len(dilution),
        "read": ("CLEAN — no auditor-change/non-reliance/late-filing/dilution flags"
                 if not (auditor_change or non_reliance or late or dilution)
                 else "flags present — auditor change and non-reliance are the highest-severity forensic signals"),
    })
    return out


def facts(ticker, asof=None):
    """Reported fundamentals from SEC XBRL companyfacts, each with its filing date (point-in-time
    when `asof` is given). Output `facts` is in the filing_facts.json shape: save it to
    <run>/sources/filing_facts.json when the pack's fundamentals are stale."""
    import filing_facts
    filing_facts.parse_asof(asof)       # a malformed --asof must fail loudly, not disable the filter
    out = {"ticker": ticker, "coverage": COVERAGE, "asof": asof}
    cik = _cik_for(ticker)
    if cik is None:
        out.update({"status": "degraded", "facts": [],
                    "gaps": ["not a US/ADR EDGAR filer: enter figures by hand in sources/filing_facts.json "
                             "(see tools/filing_facts.py for the shape)"]})
        return out
    cf = _edgar_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json", ttl=6 * 3600)
    rows = filing_facts.extract_companyfacts(cf, cik, asof)
    annual = [r["period_end"] for r in rows if r["period"] == "annual" and r["metric"] == "revenue"]
    out.update({"cik": cik, "entity": cf.get("entityName"), "status": "ok" if rows else "degraded",
                "latest_annual_period_end": annual[0] if annual else None,
                "latest_filed": max((r["filed"] for r in rows), default=None),
                "facts": rows, "source": "sec_xbrl_companyfacts"})
    if not rows:
        out["gaps"] = ["companyfacts returned no usable us-gaap / ifrs-full values"]
    else:
        qg = filing_facts.quarter_gaps(rows)
        if qg:
            out["gaps"] = qg
            out["status"] = "degraded"
    return out


def main():
    cmd, ticker = sys.argv[1], sys.argv[2]
    fns = {"insiders": insiders, "holders": holders, "flags": flags}
    if cmd == "facts":
        asof = sys.argv[sys.argv.index("--asof") + 1] if "--asof" in sys.argv else None
        res = facts(ticker, asof)
        if "--out" in sys.argv:
            path = sys.argv[sys.argv.index("--out") + 1]
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(res["facts"], fh, indent=1)
                fh.write("\n")
            res["written"] = path
        jprint(res)
        return
    if cmd == "all":
        errs = []
        jprint({"ticker": ticker, "coverage": COVERAGE,
                **{k: safe(lambda fn=fn: fn(ticker), k, errs) for k, fn in fns.items()},
                **({"gaps": errs} if errs else {})})
    elif cmd in fns:
        jprint(fns[cmd](ticker))
    else:
        raise ValueError(f"unknown subcommand '{cmd}' (use insiders|holders|flags|facts|all)")


if __name__ == "__main__":
    main_guard(main)
