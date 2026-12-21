"""Optional bridge to the OpenBB Platform (ODP v5), keyless providers only.

Install with `pip install -r requirements-openbb.txt`. Without it every function degrades to None
or an "n/a (manual — ...)" status, and nothing else in the tool library changes.

What the library uses it for:
  - price_history: the last leg of common.yf_history. nasdaq first, then cboe, for US listings
    (split-adjusted, NOT dividend-adjusted: checked against Yahoo across NVDA's 10:1 split of
    2024-06-10, ratio 1.0025 on both sides); tmx for .TO/.V only (tmx's "NVDA" is the Canadian
    CDR). Disable the leg with IC_OPENBB_PRICE_LEG=0.
  - short_interest: FINRA bi-monthly equity short interest for US names (crowding_metrics uses it
    when Yahoo's short interest is missing).
  - call: any other read-only OpenBB data command on a keyless provider.

OpenBB prints its extension build log on first import; it is redirected to stderr so tool JSON on
stdout stays clean. First import takes ~15s while it builds.

CLI:
  python openbb_bridge.py status
  python openbb_bridge.py history NVDA [period]
  python openbb_bridge.py short-interest NVDA
  python openbb_bridge.py options NVDA
  python openbb_bridge.py call economy.fred_series --provider federal_reserve [key=value ...]
"""
import contextlib
import importlib.util
import os
import sys

import pandas as pd

from common import jprint, main_guard, period_start, rnd, venue_suffix

INSTALL_HINT = "n/a (manual — pip install -r requirements-openbb.txt)"
# Providers whose only declared credential is optional (the data is public without it).
OPTIONAL_CREDENTIALS = {"cftc": "cftc_app_token (Socrata app token; raises the rate limit only)"}
_OBB = None


def available():
    return importlib.util.find_spec("openbb") is not None and importlib.util.find_spec("openbb_core") is not None


def obb():
    """The OpenBB app object, imported once with its build output sent to stderr."""
    global _OBB
    if _OBB is None:
        import warnings
        with contextlib.redirect_stdout(sys.stderr), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            from openbb import obb as _o
        _OBB = _o
    return _OBB


def keyless_providers():
    """{provider: note} for installed providers usable without an API key."""
    from openbb_core.provider.registry import RegistryLoader
    with contextlib.redirect_stdout(sys.stderr):
        reg = RegistryLoader.from_extensions()
    out = {}
    for name, p in sorted(reg.providers.items()):
        creds = list(getattr(p, "credentials", None) or [])
        if not creds:
            out[name] = "keyless"
        elif name in OPTIONAL_CREDENTIALS:
            out[name] = f"keyless (optional {OPTIONAL_CREDENTIALS[name]})"
    return out


def _yahoo_frame(df, source, adjusted):
    d = df.copy()
    d.index = pd.to_datetime(d.index).tz_localize(None) if getattr(pd.to_datetime(d.index), "tz", None) else pd.to_datetime(d.index)
    d.index = d.index.normalize()
    cols = {c: c.capitalize() for c in d.columns if c.lower() in ("open", "high", "low", "close", "volume")}
    d = d.rename(columns=cols)[[c for c in ("Open", "High", "Low", "Close", "Volume") if c in cols.values()]]
    d = d[~d.index.duplicated(keep="last")].sort_index().dropna(subset=["Close"])
    d.attrs.update({"price_source": f"openbb:{source}", "adjusted": adjusted})
    return d


def _price_routes(sym):
    s = str(sym)
    if s.startswith("^") or "=" in s:
        return []
    suf = venue_suffix(s)
    if suf == "":
        return [("nasdaq", s.replace("-", ".")), ("cboe", s)]
    if suf in ("TO", "V"):
        return [("tmx", s.rsplit(".", 1)[0])]
    return []


def price_history(sym, period="2y", today=None):
    """Yahoo-shaped OHLCV frame from a keyless OpenBB provider, or None."""
    if os.environ.get("IC_OPENBB_PRICE_LEG", "1") == "0" or not available():
        return None
    routes = _price_routes(sym)
    if not routes:
        return None
    end = pd.Timestamp(today) if today else pd.Timestamp.today().normalize()
    first = period_start(period, end)
    start = (first if first is not None else pd.Timestamp("1990-01-01")).strftime("%Y-%m-%d")
    errs = []
    for prov, psym in routes:
        try:
            df = obb().equity.price.historical(psym, provider=prov, start_date=start).to_df()
            if df is not None and len(df):
                return _yahoo_frame(df, prov, "splits only (no dividend adjustment)")
        except Exception as e:
            errs.append(f"{prov}: {type(e).__name__}")
    if errs:
        print(f"[openbb] no price history for {sym}: {'; '.join(errs)}", file=sys.stderr)
    return None


def short_interest(sym):
    """Latest FINRA short interest for a US listing, with the last six settlements."""
    if not available():
        return {"status": INSTALL_HINT}
    if venue_suffix(sym) != "" or str(sym).startswith("^"):
        return {"status": "n/a — FINRA short interest covers US listings only"}
    df = obb().equity.shorts.short_interest(str(sym), provider="finra").to_df()
    if df is None or not len(df):
        return {"status": "n/a (FINRA returned no rows)", "source": "FINRA via OpenBB"}
    df = df.sort_values("settlement_date")
    r = df.iloc[-1]
    return {
        "settlement_date": str(r.get("settlement_date")), "current_short_position": r.get("current_short_position"),
        "previous_short_position": r.get("previous_short_position"), "change_pct": rnd(r.get("change_pct")),
        "avg_daily_volume": r.get("avg_daily_volume"), "days_to_cover": rnd(r.get("days_to_cover"), 2),
        "recent": [[str(d), p] for d, p in zip(df["settlement_date"].tail(6), df["current_short_position"].tail(6))],
        "source": "FINRA via OpenBB (provider=finra)",
        "note": "shares sold short at settlement; FINRA does not publish float, so no % of float",
    }


def options_chain(sym):
    """Summary of the delayed options chain from a keyless provider (cboe, then nasdaq)."""
    if not available():
        return {"status": INSTALL_HINT}
    errs = []
    for prov in ("cboe", "nasdaq"):
        try:
            df = obb().derivatives.options.chains(str(sym), provider=prov).to_df()
            if df is not None and len(df):
                exp = sorted({str(x)[:10] for x in df.get("expiration", [])})
                return {"symbol": sym, "provider": prov, "contracts": int(len(df)), "expirations": exp[:8],
                        "n_expirations": len(exp), "columns": list(df.columns)[:20],
                        "source": f"{prov} via OpenBB (delayed)"}
        except Exception as e:
            errs.append(f"{prov}: {type(e).__name__}: {str(e)[:80]}")
    return {"symbol": sym, "status": "degraded", "errors": errs}


def call(path, provider, **kw):
    """Run a read-only OpenBB data command, e.g. call('fixedincome.government.treasury_rates',
    'federal_reserve'). Keyless providers only. Returns up to 50 rows as records."""
    if not available():
        return {"status": INSTALL_HINT}
    keyless = keyless_providers()
    if provider not in keyless:
        raise ValueError(f"provider {provider!r} is not an installed keyless provider; keyless: {', '.join(keyless)}")
    fn = obb()
    for part in str(path).strip(".").split("."):
        fn = getattr(fn, part)
    res = fn(provider=provider, **kw)
    df = res.to_df() if hasattr(res, "to_df") else pd.DataFrame(res)
    recs = df.reset_index().head(50)
    return {"command": path, "provider": provider, "rows": int(len(df)), "columns": list(recs.columns),
            "records": recs.astype(object).where(recs.notna(), None).to_dict("records")}


def status():
    if not available():
        return {"installed": False, "status": INSTALL_HINT}
    import importlib.metadata as md
    o = obb()
    return {"installed": True, "openbb_core": md.version("openbb-core"),
            "keyless_providers": keyless_providers(),
            "routers": sorted(r for r in dir(o) if not r.startswith("_")),
            "price_leg_enabled": os.environ.get("IC_OPENBB_PRICE_LEG", "1") != "0",
            "license": "OpenBB software AGPL-3.0; the data stays under each provider's own terms"}


def _kv(args):
    out = {}
    for a in args:
        if "=" in a:
            k, v = a.split("=", 1)
            out[k] = v
    return out


def main():
    cmd = sys.argv[1]
    args = sys.argv[2:]
    if cmd == "status":
        jprint(status())
    elif cmd == "history":
        df = price_history(args[0], args[1] if len(args) > 1 else "1y")
        if df is None:
            jprint({"symbol": args[0], "status": INSTALL_HINT if not available() else "n/a (no keyless provider returned data)"})
        else:
            jprint({"symbol": args[0], "source": df.attrs.get("price_source"), "adjusted": df.attrs.get("adjusted"),
                    "rows": len(df), "first": str(df.index[0].date()), "last": str(df.index[-1].date()),
                    "last_close": rnd(df["Close"].iloc[-1], 4)})
    elif cmd == "short-interest":
        jprint({"symbol": args[0], **short_interest(args[0])})
    elif cmd == "options":
        jprint(options_chain(args[0]))
    elif cmd == "call":
        path = args[0]
        prov = args[args.index("--provider") + 1]
        rest = [a for i, a in enumerate(args[1:], 1) if a != "--provider" and args[i - 1] != "--provider"]
        jprint(call(path, prov, **_kv(rest)))
    else:
        raise ValueError(f"unknown command {cmd!r}; use status | history | short-interest | options | call")


if __name__ == "__main__":
    main_guard(main)
