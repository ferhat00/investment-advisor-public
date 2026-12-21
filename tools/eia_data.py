"""US Energy Information Administration weekly inventories: keyless, with an optional free key.

Keyless route: the EIA "dnav" history pages (one HTML table per series, back to 1982 for crude).
With EIA_API_KEY set (free registration at eia.gov/opendata), the v2 API is tried first and the
history pages are the fallback.

The inventory read is seasonal: the latest week against the same calendar weeks of the prior five
years. Low inventory vs that window is the classic backwardation precondition (Brennan 1958;
Working 1949); high inventory the contango one.

CLI:
  python eia_data.py inventory wti|crude|gasoline|distillate|natgas
  python eia_data.py pack
"""
import io
import os
import sys
import urllib.parse

import numpy as np
import pandas as pd

from common import http_get, http_json, jprint, main_guard, rnd

SOURCE = "EIA"
DNAV = {
    "crude": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=WCESTUS1&f=W",
    "gasoline": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=WGTSTUS1&f=W",
    "distillate": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=WDISTUS1&f=W",
    "natgas": "https://www.eia.gov/dnav/ng/hist/nw2_epg0_swo_r48_bcfw.htm",
}
API_SERIES = {"crude": "PET.WCESTUS1.W", "gasoline": "PET.WGTSTUS1.W",
              "distillate": "PET.WDISTUS1.W", "natgas": "NG.NW2_EPG0_SWO_R48_BCF.W"}
LABEL = {"crude": "US commercial crude stocks ex-SPR", "gasoline": "US total gasoline stocks",
         "distillate": "US distillate fuel oil stocks", "natgas": "Lower-48 working gas in storage"}
UNITS = {"crude": "thousand barrels", "gasoline": "thousand barrels",
         "distillate": "thousand barrels", "natgas": "Bcf"}
ALIASES = {"wti": "crude", "brent": "crude", "oil": "crude", "gas": "natgas"}
_TTL = 12 * 3600
_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def parse_dnav(html):
    """dnav history page -> weekly Series (week-ending date -> value).

    The table has one row per month, 'Year-Month' then up to five (End Date 'mm/dd', Value) pairs.
    A December row can carry a week ending in January, and a January row one ending in December."""
    text = html.decode("utf-8", "replace") if isinstance(html, bytes) else str(html)
    tables = pd.read_html(io.StringIO(text))
    if not tables:
        raise ValueError("EIA page has no tables")
    t = max(tables, key=lambda d: d.shape[0])
    rows = {}
    for vals in t.itertuples(index=False):
        ym = str(vals[0]).strip()
        if "-" not in ym:
            continue
        y_s, m_s = ym.split("-", 1)
        if not y_s.isdigit() or m_s[:3] not in _MONTHS:
            continue
        year, month = int(y_s), _MONTHS[m_s[:3]]
        for j in range(1, len(vals) - 1, 2):
            d, v = vals[j], vals[j + 1]
            if not isinstance(d, str) or "/" not in d:
                continue
            try:
                mm, dd = (int(x) for x in d.strip().split("/")[:2])
                val = float(str(v).replace(",", ""))
            except ValueError:
                continue
            yy = year + 1 if (month == 12 and mm == 1) else year - 1 if (month == 1 and mm == 12) else year
            try:
                rows[pd.Timestamp(yy, mm, dd)] = val
            except ValueError:
                continue
    if not rows:
        raise ValueError("EIA table had no weekly observations")
    return pd.Series(rows).sort_index()


def _api_weekly(key, api_key, fetch=None):
    fetch = fetch or (lambda url: http_json(url, "eia-api", ttl=_TTL))
    url = (f"https://api.eia.gov/v2/seriesid/{API_SERIES[key]}?"
           + urllib.parse.urlencode({"api_key": api_key}))
    data = ((fetch(url) or {}).get("response") or {}).get("data") or []
    s = pd.Series({pd.Timestamp(r["period"]): float(r["value"]) for r in data
                   if r.get("period") and r.get("value") is not None})
    if s.empty:
        raise ValueError("EIA API returned no data")
    return s.sort_index()


def weekly(key, fetch=None, api_fetch=None):
    """(Series, source_url, route) for one inventory key."""
    key = ALIASES.get(key, key)
    if key not in DNAV:
        raise ValueError(f"unknown EIA key {key!r}; known: {', '.join(DNAV)}")
    api_key = os.environ.get("EIA_API_KEY")
    if api_key:
        try:
            return _api_weekly(key, api_key, fetch=api_fetch), f"api.eia.gov/v2/seriesid/{API_SERIES[key]}", "api_v2"
        except Exception:
            pass  # fall through to the keyless history page
    fetch = fetch or (lambda url: http_get(url, "eia", ttl=_TTL))
    return parse_dnav(fetch(DNAV[key])), DNAV[key], "dnav_keyless"


def seasonal_stats(s, years=5, half_window_days=10):
    """Latest value vs the same calendar weeks of the prior `years` years."""
    s = s.dropna().sort_index()
    if len(s) < 60:
        raise ValueError("not enough weekly history for a seasonal comparison")
    last_d, last = s.index[-1], float(s.iloc[-1])
    peers = []
    for y in range(1, years + 1):
        anchor = last_d - pd.DateOffset(years=y)
        win = s[(s.index >= anchor - pd.Timedelta(days=half_window_days))
                & (s.index <= anchor + pd.Timedelta(days=half_window_days))]
        peers.extend(win.tolist())
    peers = np.array(peers, dtype=float)
    if peers.size < 3:
        raise ValueError("no same-week history in the prior years")
    avg, sd = float(peers.mean()), float(peers.std(ddof=1)) if peers.size > 1 else 0.0
    wk = s[s.index <= last_d - pd.Timedelta(days=6)]
    return {
        "level": rnd(last, 1), "week_ending": str(last_d.date()),
        "chg_1w": rnd(last - float(wk.iloc[-1]), 1) if len(wk) else None,
        "same_week_5y_avg": rnd(avg, 1),
        "vs_5y_avg_pct": rnd(100 * (last / avg - 1), 2) if avg else None,
        "same_week_pctile": rnd(float((peers < last).mean()), 2),
        "same_week_z": rnd((last - avg) / sd, 2) if sd > 0 else None,
        "window": f"±{half_window_days}d around the same date, prior {years} years ({peers.size} obs)",
    }


def inventory(key, fetch=None, api_fetch=None):
    key = ALIASES.get(key, key)
    s, url, route = weekly(key, fetch=fetch, api_fetch=api_fetch)
    st = seasonal_stats(s)
    pct = st["same_week_pctile"]
    read = ("LOW vs the 5y same-week range (tight market: backwardation-consistent)" if pct is not None and pct <= 0.2
            else "HIGH vs the 5y same-week range (loose market: contango-consistent)" if pct is not None and pct >= 0.8
            else "within the 5y same-week range")
    return {"key": key, "label": LABEL[key], "units": UNITS[key], **st, "read": read,
            "route": route, "source": SOURCE, "source_url": url,
            "refs": "Working 1949; Brennan 1958 (theory of storage); Gorton-Hayashi-Rouwenhorst 2013."}


def pack(fetch=None, api_fetch=None):
    out, errors = {}, []
    for key in DNAV:
        try:
            out[key] = inventory(key, fetch=fetch, api_fetch=api_fetch)
        except Exception as e:
            errors.append(f"{key}: {e}")
            out[key] = {"key": key, "label": LABEL[key], "status": "n/a (fetch failed — see errors)"}
    out["errors"] = errors
    return out


def main():
    cmd = sys.argv[1]
    if cmd == "inventory":
        jprint(inventory(sys.argv[2]))
    elif cmd == "pack":
        jprint(pack())
    else:
        raise ValueError(f"unknown command {cmd!r}; use inventory | pack")


if __name__ == "__main__":
    main_guard(main)
