"""FCA aggregated net short positions (ANSP) for UK shares: keyless CSV.

Since 13 July 2026 the FCA no longer names individual short sellers. Each working day from 12:00
it publishes, per issuer, the AGGREGATE of reported net short positions at or above 0.2% of issued
share capital (positions two working days old), plus a historic file of superseded values.

An issuer that is absent from both files is NOT short-free: its aggregate is below the 0.2%
disclosure threshold, or it is not a reportable share. This module never turns absence into 0.

Ticker -> ISIN: explicit --isin, else config/uk_identifiers.json, else the Yahoo company name
matched against the FCA issuer names (method and matched name are always reported).

CLI:
  python fca_shorts.py lookup GSK.L [--name "GSK plc"] [--isin GB00BN7SWP63]
  python fca_shorts.py top [n]
"""
import io
import re
import sys

import pandas as pd

from common import http_get, jprint, load_config_json, main_guard, norm_company, rnd, yahoo_name

CURRENT = "https://www.fca.org.uk/publication/documents/aggregated-current-net-short-positions.csv"
HISTORIC = "https://www.fca.org.uk/publication/documents/aggregated-historic-net-short-positions.csv"
SOURCE = "FCA aggregated net short positions"
THRESHOLD_PCT = 0.2
_TTL = 6 * 3600
_ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
NOT_LISTED = ("not listed: aggregate net short below the 0.2% disclosure threshold, "
              "or not a reportable share (absence is not zero)")


def parse_csv(raw):
    """ANSP CSV bytes -> DataFrame [company, isin, pct, date, until]. `until` is NaT on the current file."""
    text = raw.decode("utf-8-sig", "replace") if isinstance(raw, bytes) else str(raw)
    df = pd.read_csv(io.StringIO(text), dtype=str)
    if df.shape[1] < 4 or "ISIN" not in " ".join(df.columns).upper():
        raise ValueError(f"unexpected FCA ANSP header: {list(df.columns)[:5]}")
    cols = list(df.columns)
    out = pd.DataFrame({
        "company": df[cols[0]].str.strip(),
        "isin": df[cols[1]].str.strip().str.upper(),
        "pct": pd.to_numeric(df[cols[2]], errors="coerce"),
        "date": pd.to_datetime(df[cols[3]], format="%d/%m/%Y", errors="coerce"),
        "until": (pd.to_datetime(df[cols[4]], format="%d/%m/%Y", errors="coerce")
                  if len(cols) > 4 else pd.NaT),
    })
    return out.dropna(subset=["isin", "pct", "date"])


def _get(url, fetch):
    fetch = fetch or (lambda u: http_get(u, "fca", ttl=_TTL))
    return parse_csv(fetch(url))


def current(fetch=None):
    return _get(CURRENT, fetch)


def historic(fetch=None):
    return _get(HISTORIC, fetch)


def resolve(ticker, name=None, isin=None, frames=()):
    """-> dict(isin, matched_name, match_method) or dict(isin=None, candidates=[...])."""
    if isin:
        return {"isin": isin.upper(), "match_method": "explicit_isin", "matched_name": None}
    if _ISIN.match(str(ticker).upper()):
        return {"isin": str(ticker).upper(), "match_method": "ticker_is_isin", "matched_name": None}
    pinned = (load_config_json("uk_identifiers.json").get(str(ticker).upper()) or {}).get("isin")
    if pinned:
        return {"isin": pinned.upper(), "match_method": "config/uk_identifiers.json", "matched_name": None}
    if not name:
        return {"isin": None, "match_method": None, "candidates": [],
                "note": "no company name to match (pass --name or pin the ISIN in config/uk_identifiers.json)"}
    issuers = (pd.concat([f[["company", "isin"]] for f in frames if f is not None and len(f)])
               .drop_duplicates("isin") if frames else pd.DataFrame(columns=["company", "isin"]))
    target = norm_company(name)
    norm = issuers.assign(n=issuers["company"].map(norm_company))
    exact = norm[norm["n"] == target]
    if exact["isin"].nunique() == 1:
        r = exact.iloc[0]
        return {"isin": r["isin"], "match_method": "name_exact", "matched_name": r["company"]}
    if exact["isin"].nunique() > 1:
        return {"isin": None, "match_method": "ambiguous",
                "candidates": exact[["company", "isin"]].to_dict("records")}
    tset = set(target)
    cont = norm[norm["n"].map(lambda n: bool(tset) and (tset <= set(n) or set(n) <= tset) and len(n) > 0)]
    if cont["isin"].nunique() == 1:
        r = cont.iloc[0]
        return {"isin": r["isin"], "match_method": "name_contains", "matched_name": r["company"]}
    return {"isin": None, "match_method": "ambiguous" if len(cont) else "no_match",
            "candidates": cont[["company", "isin"]].head(8).to_dict("records")}


def value_at(rows, when):
    """Aggregate disclosed on date `when` from an issuer's step series, or None when it was
    below the threshold (no row in force)."""
    live = rows[rows["date"] <= when]
    if live.empty:
        return None
    r = live.sort_values("date").iloc[-1]
    if pd.notna(r["until"]) and r["until"] <= when:
        return None
    return float(r["pct"])


def lookup(ticker, name=None, isin=None, fetch=None, name_fn=yahoo_name, asof=None):
    cur, hist = current(fetch), historic(fetch)
    if name is None and not isin and name_fn is not None and not _ISIN.match(str(ticker).upper()):
        name = name_fn(ticker)
    m = resolve(ticker, name=name, isin=isin, frames=(cur, hist))
    out = {"ticker": ticker, "query_name": name, **m, "source": SOURCE,
           "source_url": CURRENT, "threshold_pct": THRESHOLD_PCT}
    if not m.get("isin"):
        out["status"] = ("n/a (manual: company name did not resolve to one FCA issuer; "
                         "pin the ISIN in config/uk_identifiers.json)")
        return out
    rows = pd.concat([hist[hist["isin"] == m["isin"]], cur[cur["isin"] == m["isin"]]]).sort_values("date")
    now = pd.Timestamp(asof) if asof else pd.Timestamp.today().normalize()
    crow = cur[cur["isin"] == m["isin"]]
    if rows.empty:
        out.update({"ansp_pct": None, "status": NOT_LISTED})
        return out
    out["company"] = rows["company"].iloc[-1]
    if len(crow):
        r = crow.sort_values("date").iloc[-1]
        out.update({"ansp_pct": rnd(r["pct"], 2), "position_date": str(r["date"].date()),
                    "status": "listed (aggregate at or above 0.2%)"})
    else:
        last = rows.iloc[-1]
        out.update({"ansp_pct": None, "last_disclosed_pct": rnd(last["pct"], 2),
                    "last_position_date": str(last["date"].date()),
                    "fell_below_threshold_on": str(last["until"].date()) if pd.notna(last["until"]) else None,
                    "status": "not currently listed: aggregate fell below the 0.2% threshold"})
    hist_vals = rows["pct"].astype(float)
    cur_v = out.get("ansp_pct")
    for days in (30, 90):
        v = value_at(rows, now - pd.Timedelta(days=days))
        out[f"pct_{days}d_ago"] = rnd(v, 2) if v is not None else None
        out[f"chg_{days}d_pp"] = (rnd(cur_v - v, 2) if cur_v is not None and v is not None else None)
    out["history"] = {
        "n_disclosures": int(len(rows)), "first_date": str(rows["date"].iloc[0].date()),
        "max_pct": rnd(hist_vals.max(), 2),
        "pctile_in_own_history": (rnd(float((hist_vals < cur_v).mean()), 2) if cur_v is not None else None),
        "recent": [[str(d.date()), rnd(p, 2)] for d, p in zip(rows["date"].tail(6), rows["pct"].tail(6))],
    }
    out["source_url_historic"] = HISTORIC
    return out


def top(n=15, fetch=None):
    cur = current(fetch).sort_values("pct", ascending=False).head(int(n))
    return {"source": SOURCE, "source_url": CURRENT,
            "as_of_max_position_date": str(cur["date"].max().date()) if len(cur) else None,
            "top": [{"company": r.company, "isin": r.isin, "ansp_pct": rnd(r.pct, 2),
                     "position_date": str(r.date.date())} for r in cur.itertuples()]}


def _opt(args, flag):
    if flag in args:
        i = args.index(flag)
        return args[i + 1]
    return None


def main():
    cmd = sys.argv[1]
    args = sys.argv[2:]
    if cmd == "lookup":
        jprint(lookup(args[0], name=_opt(args, "--name"), isin=_opt(args, "--isin")))
    elif cmd == "top":
        jprint(top(int(args[0]) if args else 15))
    else:
        raise ValueError(f"unknown command {cmd!r}; use lookup | top")


if __name__ == "__main__":
    main_guard(main)
