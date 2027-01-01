"""Sector-relative context + peer selection.

Peers resolve in this order, and the output always says which one answered (`source`):
  1. config/peers.json      the curated registry: what a specialist would actually compare the
                            name with, and the only source that works for non-US lines;
  2. yfinance industry      Industry(industryKey).top_companies, when Yahoo's profile endpoint
                            answers (it needs a crumb handshake, which often fails);
  3. US sector fallback     ten US large caps per sector, for US-listed names ONLY: handing
                            MSFT/AAPL to a German power-equipment name is worse than no peers.
Nothing found -> `status: "degraded"` with a gap, never an empty success: 91 of 94 committed
peers.json files were `peers: []` with exit 0 and the pack manifest recorded them as fine.

Relative strength is the classic RS-line read (Levy 1967; O'Neil) against the name's own
sector benchmark: the US SPDR sector ETF for US lines, the regional sector ETF from the registry
for European lines, and the home-market index where no sector ETF is mapped (the output says
which). When name and benchmark quote in different currencies both are converted to GBP first.

CLI:
  python sector_screen.py peers <TICKER> [--n 5]
  python sector_screen.py rs <TICKER>
"""
import json
import os
import sys

import numpy as np
import pandas as pd

from common import (SECTOR_ETF, jprint, main_guard, quote_currency, rnd, safe, to_base_prices,
                    venue_suffix, yf_history)

REGISTRY_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "config", "peers.json")
MIN_PEERS = 3
TWELVE_MONTH_SESSIONS = 245   # a period="1y" download holds ~250 sessions; less is not 12 months

# Fallback when the Industry screen API fails: sector -> US large-cap representatives.
# US-listed names only (see resolve_peers).
FALLBACK_PEERS = {
    "Technology": ["MSFT", "AAPL", "NVDA", "AVGO", "ORCL", "CRM", "AMD", "ADBE", "CSCO", "TXN"],
    "Financial Services": ["JPM", "BAC", "WFC", "GS", "MS", "BLK", "SCHW", "AXP", "C", "SPGI"],
    "Healthcare": ["LLY", "UNH", "JNJ", "ABBV", "MRK", "TMO", "ABT", "AMGN", "PFE", "ISRG"],
    "Energy": ["XOM", "CVX", "COP", "EOG", "SLB", "MPC", "PSX", "VLO", "OXY", "WMB"],
    "Industrials": ["GE", "CAT", "RTX", "HON", "UNP", "BA", "DE", "LMT", "UPS", "ETN"],
    "Consumer Cyclical": ["AMZN", "TSLA", "HD", "MCD", "NKE", "LOW", "SBUX", "BKNG", "TJX", "GM"],
    "Consumer Defensive": ["WMT", "PG", "COST", "KO", "PEP", "PM", "MDLZ", "CL", "TGT", "KMB"],
    "Basic Materials": ["LIN", "SHW", "FCX", "APD", "ECL", "NEM", "NUE", "DOW", "PPG", "ALB"],
    "Real Estate": ["PLD", "AMT", "EQIX", "WELL", "SPG", "PSA", "O", "CCI", "DLR", "VICI"],
    "Utilities": ["NEE", "SO", "DUK", "CEG", "SRE", "AEP", "D", "PCG", "EXC", "XEL"],
    "Communication Services": ["GOOGL", "META", "NFLX", "DIS", "TMUS", "VZ", "CMCSA", "T", "CHTR", "EA"],
}


def load_registry(path=None):
    with open(path or REGISTRY_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def registry_entry(ticker, reg):
    """Registry row for a ticker, matching the exact symbol first and then the bare root
    ('ENR' finds 'ENR.DE') when exactly one listing of that root is registered."""
    names = reg.get("names", {})
    t = ticker.upper()
    if t in names:
        return t, names[t]
    hits = [k for k in names if k.split(".")[0] == t.split(".")[0]]
    return (hits[0], names[hits[0]]) if len(hits) == 1 else (None, None)


def region_of(ticker, reg):
    return reg.get("region_by_suffix", {}).get(venue_suffix(ticker), None)


def benchmark_for(ticker, sector, reg):
    """-> (symbol, kind) with kind in sector_etf | region_index | None."""
    region = region_of(ticker, reg)
    etf = (reg.get("sector_etf", {}).get(region) or {}).get(sector)
    if etf:
        return etf, "sector_etf"
    if region == "US" or (region is None and not venue_suffix(ticker)):
        if SECTOR_ETF.get(sector):
            return SECTOR_ETF[sector], "sector_etf"
    elif region is None and SECTOR_ETF.get(sector):
        # unmapped exchange suffix: the US SPDR is a labelled stand-in, not a like-for-like benchmark
        return SECTOR_ETF[sector], "us_sector_etf_fallback"
    idx = reg.get("region_index", {}).get(region)
    return (idx, "region_index") if idx and region != "US" else (None, None)


def unmapped_suffix_gap(ticker, reg):
    """A gap string when the ticker carries an exchange suffix with no regional mapping, else None."""
    suf = venue_suffix(ticker)
    if suf and region_of(ticker, reg) is None:
        return (f"exchange suffix .{suf} has no regional mapping in config/peers.json (region_by_suffix): "
                f"the US sector ETF is used only as a labelled fallback, not a like-for-like benchmark; "
                f"add the suffix and its regional sector ETFs/index to config/peers.json")
    return None


def _info(ticker, errs):
    """Ticker .info is a flaky scrape endpoint — wrap in safe, return {} on failure."""
    import yfinance as yf
    return safe(lambda: yf.Ticker(ticker).info or {}, "yf-info", errs) or {}


def _industry_screen(ind_key, ticker):
    import yfinance as yf
    tc = yf.Industry(ind_key).top_companies  # ranked by market weight (~cap)
    if tc is None or tc.empty:
        raise ValueError("empty top_companies")
    return [s for s in tc.index.tolist() if s.upper() != ticker]


def resolve_peers(ticker, n=5, reg=None, info_fn=_info, screen_fn=_industry_screen):
    """Pure apart from the injected info_fn / screen_fn. Returns the peers payload dict."""
    ticker = ticker.upper()
    reg = load_registry() if reg is None else reg
    errs = []
    key, row = registry_entry(ticker, reg)
    sector = (row or {}).get("sector")
    industry = (row or {}).get("industry")
    peer_list, source = None, None
    if row and row.get("peers"):
        peer_list = [p for p in row["peers"] if p.upper() != ticker][:n]
        source = "registry"
    else:
        info = info_fn(ticker, errs)
        sector, industry = sector or info.get("sector"), industry or info.get("industry")
        if info.get("industryKey"):
            got = safe(lambda: screen_fn(info["industryKey"], ticker), "industry-screen", errs)
            if got:
                peer_list, source = got[:n], "yfinance-industry"
        if peer_list is None and venue_suffix(ticker) == "" and FALLBACK_PEERS.get(sector):
            peer_list = [p for p in FALLBACK_PEERS[sector] if p != ticker][:n]
            source = "fallback-map"
        if peer_list is None:
            peer_list = []
            why = (f"non-US line ({venue_suffix(ticker)}); the US sector fallback is not used for it"
                   if venue_suffix(ticker) else f"no sector resolved (got {sector!r})")
            errs.append(f"no peers for {ticker}: not in config/peers.json, Yahoo industry screen "
                        f"unavailable, {why}. Add it to config/peers.json or pass --peers by hand")
    if source != "registry":
        errs = [e for e in errs if not str(e).startswith("yf-info")] or errs
    if 0 < len(peer_list) < MIN_PEERS:
        errs.append(f"only {len(peer_list)} peer(s); comps on fewer than {MIN_PEERS} are fragile")
    suggested = {"Real Estate": "real-assets", "Basic Materials": "resources-analyst"}.get(sector)
    status = "ok" if len(peer_list) >= MIN_PEERS else "degraded"
    bench, kind = benchmark_for(ticker, sector, reg)
    ugap = unmapped_suffix_gap(ticker, reg)
    if ugap:
        status = "degraded"
        errs.append(ugap)
    return {
        "ticker": ticker, "status": status, "sector": sector, "industry": industry,
        "peers": peer_list,
        "peers_csv": ",".join(peer_list),  # paste-ready for quant_factors.py PEERS arg
        "source": source, "registry_key": key,
        "registry_reviewed": reg.get("reviewed") if source == "registry" else None,
        "benchmark": bench, "benchmark_kind": kind,
        "suggested_seat": suggested,
        "gaps": (errs or None) if status != "ok" or source != "registry" else None,
    }


def peers(ticker, n=5):
    jprint(resolve_peers(ticker, n))


def _rel_ret(rs, days):
    if len(rs) <= days:
        return None
    return rnd(100 * (rs.iloc[-1] / rs.iloc[-1 - days] - 1), 2)


def rs_frame(ticker, bench):
    """Aligned (name, benchmark) closes; both converted to GBP when their currencies differ."""
    px = yf_history(ticker, period="1y")["Close"]
    bx = yf_history(bench, period="1y")["Close"]
    left, right = quote_currency(ticker, px), quote_currency(bench, bx)
    if left is None or right is None:
        raise ValueError(f"quote currency missing from price source for {ticker if left is None else bench}")
    converted = left != right
    if converted:
        px, bx = to_base_prices(px, ticker, "GBP", period="1y"), to_base_prices(bx, bench, "GBP", period="1y")
    return pd.concat([px, bx], axis=1, keys=["t", "b"]).dropna(), converted


def rs_payload(ticker, reg=None, info_fn=_info, frame_fn=rs_frame):
    ticker = ticker.upper()
    reg = load_registry() if reg is None else reg
    errs = []
    _key, row = registry_entry(ticker, reg)
    sector = (row or {}).get("sector")
    if sector is None:
        sector = info_fn(ticker, errs).get("sector")
    bench, kind = benchmark_for(ticker, sector, reg)
    base = {"ticker": ticker, "sector": sector, "region": region_of(ticker, reg)}
    if bench is None:
        return dict(base, status="degraded", sector_etf=None,
                    gaps=errs + [f"no sector benchmark for {ticker} (sector {sector!r}); add it to config/peers.json"])
    df, converted = frame_fn(ticker, bench)
    if len(df) < 60:
        return dict(base, status="degraded", sector_etf=bench, benchmark_kind=kind,
                    gaps=errs + [f"only {len(df)} overlapping sessions with {bench}"])
    rs_line = df["t"] / df["b"]
    dma50 = rs_line.rolling(50).mean()
    last = float(rs_line.iloc[-1])
    pctile = rnd(100 * float((rs_line <= last).mean()), 1)  # percentile vs own 1y history
    suggested = {"Real Estate": "real-assets", "Basic Materials": "resources-analyst"}.get(sector)
    gaps = []
    ugap = unmapped_suffix_gap(ticker, reg)
    if ugap:
        gaps.append(ugap)
    window = int(len(rs_line)) - 1
    rel = {"3m": _rel_ret(rs_line, 63), "6m": _rel_ret(rs_line, 126)}
    if window >= TWELVE_MONTH_SESSIONS:       # a 1y download is ~250 sessions: that is 12 months
        rel["12m"] = _rel_ret(rs_line, min(252, window))
    else:
        rel[f"{window}d"] = _rel_ret(rs_line, window)
        gaps.append(f"only {window} sessions of overlapping history: the long window is {window}d, not 12m")
    if kind == "sector_etf":
        note = None
    elif kind == "us_sector_etf_fallback":
        note = "exchange suffix not mapped to a region: relative strength is vs the US sector ETF (fallback)"
    else:
        note = "no sector ETF mapped for this region: relative strength is vs the home-market index"
    return dict(
        base, status="degraded" if gaps else "ok", suggested_seat=suggested, sector_etf=bench, benchmark_kind=kind,
        benchmark_note=note,
        converted_to_gbp=converted, obs_days=int(len(rs_line)),
        relative_return_pct=rel, relative_return_window_sessions=window,
        rs_line_percentile_1y=pctile,
        rs_above_50dma=bool(last > float(dma50.iloc[-1])) if not np.isnan(dma50.iloc[-1]) else None,
        read=("leadership" if pctile is not None and pctile >= 80
              else "improving/neutral" if pctile is not None and pctile >= 40 else "laggard"),
        gaps=gaps or None)


def rs(ticker):
    jprint(rs_payload(ticker))


def main():
    args = sys.argv[1:]
    if len(args) < 2 or args[0] not in ("peers", "rs"):
        raise ValueError("usage: python sector_screen.py peers <TICKER> [--n 5] | rs <TICKER>")
    cmd, ticker = args[0], args[1]
    if cmd == "peers":
        n = int(args[args.index("--n") + 1]) if "--n" in args else 5
        peers(ticker, n)
    else:
        rs(ticker)


if __name__ == "__main__":
    main_guard(main)
