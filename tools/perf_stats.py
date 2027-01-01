"""Portfolio performance statistics: pure functions over the portfolio_data/ frames (tools/perf_store.py).

`core()` is the part that the dashboard also computes, in tools/perf_engine.js, so dropped CSVs work
without Python. The two must stay in step: tests/test_portfolio_perf.py and tests/perf_parity.js compare
them on one synthetic fixture. Change a definition here and there together, and bump CALC_VERSION.

Conventions
  window      [start, end]; the base is the last close BEFORE start, IBKR's own convention, so YTD is
              measured from the 31 December close.
  returns     time-weighted daily returns on a Monday-Friday calendar (IBKR values the account on local
              holidays too), annualised with 260 days. A trailing weekend mark counts towards the period
              return and drawdown, never towards volatility.
  risk-free   SONIA, accrued by calendar days.
  annualised  return, Calmar and money-weighted return per year are given only from 365 days up.
  drawdown    on the time-weighted index, so deposits cannot hide a loss.
  closes      a sell order with IBKR realised P&L (net of commission), in GBP at the trade-date rate. A sell IBKR
              priced at the average cost of the shares held counts at the result on its oldest shares instead
              (on_oldest_lots). Currency gain or loss on the original cost is not in it: the NAV return is the
              true total.
  holding     first-in-first-out match against stored buys; unknown when a position was opened before the
              stored history starts.

Library module; the command line is tools/portfolio_perf.py.
"""
import datetime as dt
import math

import numpy as np
import pandas as pd

import lot_pricing

CALC_VERSION = "2"
ANN = 260
BENCHES = {"spy_gbp": "SPY (GBP)", "vwrp": "VWRP.L", "qqq_gbp": "QQQ (GBP)", "mix_60_40": "60/40"}
HEADLINE = "spy_gbp"        # config/policy.json rules.benchmark
BUCKETS = [("same day", 0.999), ("1-7 days", 7), ("8-30 days", 30), ("31-90 days", 90), ("over 90 days", math.inf)]


def _d(s):
    return dt.date.fromisoformat(str(s)[:10])


def _ok(x):
    return x is not None and isinstance(x, (int, float, np.floating, np.integer)) and math.isfinite(x)


def _div(a, b):
    return float(a / b) if _ok(a) and _ok(b) and b != 0 else None


# ---------------------------------------------------------------- orders and closes
def on_oldest_lots(trades, positions=None):
    """The trades with realised P&L restated on the oldest shares on the fills IBKR priced at the average cost of the
    shares held (tools/lot_pricing.py). Give it the whole history: a part of it lacks the lots a sell closed.
    trades.csv keeps IBKR's own figure."""
    pnl = lot_pricing.oldest_lot_pnl(lot_pricing.records(trades), lot_pricing.latest(positions))
    out, hit = trades.copy(), trades["trade_id"].isin(pnl)
    if hit.any():
        out.loc[hit, "realized_pnl"] = out.loc[hit, "trade_id"].map(pnl)
        out.loc[hit, "realized_pnl_gbp"] = out.loc[hit, "realized_pnl"] * out.loc[hit, "fx_to_gbp"]
    return out


def orders(trades):
    """Stock and bond fills grouped into orders, oldest first, with FIFO holding days on sells."""
    t = trades[trades["sec_type"] != "CASH"]
    by = {}
    for r in t.to_dict("records"):
        o = by.setdefault((r["order_id"], r["symbol"], r["side"]), {
            "time": r["trade_time"], "symbol": r["symbol"], "name": r["company_name"], "theme": r["theme"],
            "side": r["side"], "size": 0.0, "net_gbp": 0.0, "commission_gbp": 0.0, "pnl_gbp": 0.0,
            "currency": r["currency"], "converted": True})
        o["time"] = min(o["time"], r["trade_time"])
        o["size"] += r["size"]
        if not _ok(r["net_gbp"]):
            o["converted"] = False
            continue
        o["net_gbp"] += r["net_gbp"]
        o["commission_gbp"] += r["commission_gbp"]
        o["pnl_gbp"] += r["realized_pnl_gbp"]
    out = sorted(by.values(), key=lambda o: (o["time"], o["symbol"], o["side"]))
    lots = {}
    for o in out:
        q = lots.setdefault(o["symbol"], [])
        o["hold_days"], o["is_close"], o["ret"] = None, False, None
        if o["side"] == "BUY":
            q.append([o["size"], o["time"]])
            continue
        left, acc = o["size"], 0.0
        while left > 1e-9 and q:
            take = min(left, q[0][0])
            acc += take * _days(q[0][1], o["time"])
            left -= take
            q[0][0] -= take
            if q[0][0] <= 1e-9:
                q.pop(0)
        if left <= 1e-9 and o["size"] > 0:
            o["hold_days"] = acc / o["size"]
        o["is_close"] = o["pnl_gbp"] != 0
        o["ret"] = _div(o["pnl_gbp"], o["net_gbp"] - o["pnl_gbp"])
    return out


def _ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _days(a, b):
    return (_ts(b) - _ts(a)) / 86400.0


def _median(v):
    v = sorted(v)
    n = len(v)
    return None if not n else (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2)


def wilson(k, n, z=1.959963984540054):
    if not n:
        return None, None
    p, d = k / n, 1 + z * z / n
    mid, half = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return mid - half, mid + half


def _group(closes, key):
    g = {}
    for o in closes:
        r = g.setdefault(key(o), {"n": 0, "wins": 0, "pnl_gbp": 0.0})
        r["n"] += 1
        r["wins"] += o["pnl_gbp"] > 0
        r["pnl_gbp"] += o["pnl_gbp"]
    return g


def bucket(h):
    if h is None:
        return "unknown"
    return next(n for n, top in BUCKETS if h <= top)


def trading(ords, start, end, avg_nav=None, rebuy_days=7):
    """Trade statistics for orders dated start..end (inclusive ISO dates)."""
    w = [o for o in ords if start <= o["time"][:10] <= end]
    closes = [o for o in w if o["is_close"]]
    wins = [o["pnl_gbp"] for o in closes if o["pnl_gbp"] > 0]
    losses = [-o["pnl_gbp"] for o in closes if o["pnl_gbp"] < 0]
    gw, gl, n = sum(wins), sum(losses), len(closes)
    run, best, worst = 0, 0, 0
    for o in closes:
        up = o["pnl_gbp"] > 0
        run = run + 1 if up and run >= 0 else (1 if up else (run - 1 if run <= 0 else -1))
        best, worst = max(best, run), min(worst, run)
    buys = sum(o["net_gbp"] for o in w if o["side"] == "BUY")
    sells = sum(o["net_gbp"] for o in w if o["side"] == "SELL")
    last_loss, rebuys = {}, 0
    for o in ords:
        if o["is_close"] and o["pnl_gbp"] < 0:
            last_loss[o["symbol"]] = o["time"]
        elif o["side"] == "BUY" and o["symbol"] in last_loss:
            if _days(last_loss.pop(o["symbol"]), o["time"]) <= rebuy_days and start <= o["time"][:10] <= end:
                rebuys += 1
    lo, hi = wilson(len(wins), n)
    return {
        "orders": len(w), "buys": sum(o["side"] == "BUY" for o in w), "sells": sum(o["side"] == "SELL" for o in w),
        "closes": n, "unconverted_orders": sum(not o["converted"] for o in w),
        "realized_gbp": gw - gl, "win_rate": _div(len(wins), n), "win_rate_lo": lo, "win_rate_hi": hi,
        "gross_win_gbp": gw, "gross_loss_gbp": gl, "profit_factor": _div(gw, gl),
        "avg_win_gbp": _div(gw, len(wins)), "avg_loss_gbp": _div(gl, len(losses)),
        "payoff": _div(_div(gw, len(wins)), _div(gl, len(losses))), "expectancy_gbp": _div(gw - gl, n),
        "largest_win_gbp": max(wins, default=None), "largest_loss_gbp": max(losses, default=None),
        "win_streak": best, "loss_streak": -worst,
        "top5_win_share": _div(sum(sorted(wins, reverse=True)[:5]), gw),
        "median_hold_win": _median([o["hold_days"] for o in closes if o["pnl_gbp"] > 0 and o["hold_days"] is not None]),
        "median_hold_loss": _median([o["hold_days"] for o in closes if o["pnl_gbp"] < 0 and o["hold_days"] is not None]),
        "hold_unknown": sum(o["hold_days"] is None for o in closes),
        "rebuys_after_loss": rebuys, "commission_gbp": sum(o["commission_gbp"] for o in w),
        "bought_gbp": buys, "sold_gbp": sells, "turnover": _div(min(buys, sells), avg_nav),
        "by_symbol": _group(closes, lambda o: o["symbol"]), "by_theme": _group(closes, lambda o: o["theme"]),
        "by_month": _group(closes, lambda o: o["time"][:7]),
        "by_hold": _group(closes, lambda o: bucket(o["hold_days"])),
    }


# ---------------------------------------------------------------- returns and risk
def window_start(end, name, first):
    """First calendar day of a named window ending on `end` (ISO strings)."""
    e = _d(end)
    if name == "ALL":
        return first
    if name == "YTD":
        return f"{e.year}-01-01"
    months = {"1M": 1, "3M": 3, "6M": 6, "1Y": 12}[name]
    y, m = divmod(e.year * 12 + e.month - 1 - months, 12)
    last = (dt.date(y + (m == 11), (m + 1) % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(y, m + 1, min(e.day, last)).isoformat()


def _quantile(v, q):
    v = sorted(v)
    h = (len(v) - 1) * q
    i = math.floor(h)
    return float(v[i] + (h - i) * (v[min(i + 1, len(v) - 1)] - v[i]))


def drawdown_path(levels):
    peak, out = -math.inf, []
    for x in levels:
        peak = max(peak, x)
        out.append(x / peak - 1)
    return out


def drawdown_table(dates, levels, top=5):
    """Deepest drawdown episodes: peak date, trough date, recovery date (None = still open), depth."""
    out, pi, cur = [], 0, None
    for i, x in enumerate(levels):
        if x >= levels[pi]:
            if cur:
                cur["recovered"] = dates[i]
                cur["days"] = (_d(dates[i]) - _d(cur["peak"])).days
                out.append(cur)
                cur = None
            pi = i
            continue
        dd = x / levels[pi] - 1
        if cur is None:
            cur = {"peak": dates[pi], "trough": dates[i], "recovered": None, "depth": dd, "days": None}
        elif dd < cur["depth"]:
            cur["depth"], cur["trough"] = dd, dates[i]
    if cur:
        cur["days"] = (_d(dates[-1]) - _d(cur["peak"])).days
        out.append(cur)
    return sorted(out, key=lambda e: e["depth"])[:top]


def xirr(flows):
    """Annual money-weighted rate for [(ISO date, amount)], investor's view (paid in negative)."""
    t0 = _d(flows[0][0])
    pts = [((_d(d) - t0).days / 365.0, a) for d, a in flows]

    def f(r):
        return sum(a / (1 + r) ** t for t, a in pts)
    lo, hi = -0.9999, 10.0
    if f(lo) * f(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if f(lo) * f(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def _moments(x):
    x = np.asarray(x, float)
    m, n = x.mean(), len(x)
    s2 = ((x - m) ** 2).mean()
    if n < 3 or s2 <= 0:
        return None, None
    return float(((x - m) ** 3).mean() / s2 ** 1.5), float(((x - m) ** 4).mean() / s2 ** 2 - 3)


def _sd(x):
    return float(np.std(x, ddof=1)) if len(x) > 1 else None


def series(nav, bench, start, end, key=HEADLINE):
    """Aligned daily arrays for a window: dates, levels, and weekday returns of book, benchmark, cash."""
    rows = nav[nav["date"] <= end].to_dict("records")
    b = bench.set_index("date") if len(bench) else None
    i0 = max([i for i, r in enumerate(rows) if r["date"] < start], default=0)
    rows = rows[i0:]
    wk = [r for r in rows if _d(r["date"]).weekday() < 5]
    out = {"dates": [r["date"] for r in rows], "levels": [r["twr_index"] for r in rows],
           "nav": [r["nav_gbp"] for r in rows], "flows": [(r["date"], r["flow_gbp"]) for r in rows[1:] if r["flow_gbp"]],
           "rdates": [], "r": [], "b": [], "rf": []}

    def get(day, col):
        if b is None or day not in b.index:
            return None
        v = b.at[day, col]
        return float(v) if _ok(v) else None
    out["blevels"] = [get(d, key) for d in out["dates"]]
    for p, q in zip(wk, wk[1:]):
        pb, qb, s = get(p["date"], key), get(q["date"], key), get(p["date"], "sonia_pct")
        out["rdates"].append(q["date"])
        out["r"].append(q["twr_index"] / p["twr_index"] - 1)
        out["b"].append(qb / pb - 1 if pb and qb else None)
        out["rf"].append((s or 0.0) / 100 * (_d(q["date"]) - _d(p["date"])).days / 365)
    return out


def monthly(dates, levels):
    """{YYYY-MM: return}, each month measured from the previous month's last level."""
    out, base, last = {}, levels[0], None
    for d, x in zip(dates, levels):
        m = d[:7]
        if last and m != last[0]:
            base = last[1]
        out[m] = x / base - 1
        last = (m, x)
    if len(dates) > 1 and dates[0][:7] != dates[1][:7]:
        out.pop(dates[0][:7], None)     # the base point alone is not a month
    return out


def core(nav, bench, start, end, key=HEADLINE):
    """Return, risk and ratio statistics for one window against one benchmark."""
    s = series(nav, bench, start, end, key)
    lv, r, rf = s["levels"], np.array(s["r"]), np.array(s["rf"])
    if len(lv) < 2:
        return {"days": 0, "n": 0}
    days = (_d(s["dates"][-1]) - _d(s["dates"][0])).days
    total, year = lv[-1] / lv[0] - 1, days >= 365
    dd = drawdown_path(lv)
    k = max(1, math.ceil(0.05 * len(dd) - 1e-9))
    out = {"base_date": s["dates"][0], "end_date": s["dates"][-1], "days": days, "n": len(r), "return": total,
           "cagr": (1 + total) ** (365 / days) - 1 if year else None,
           "pnl_gbp": s["nav"][-1] - s["nav"][0] - sum(a for _, a in s["flows"]),
           "net_flows_gbp": sum(a for _, a in s["flows"]),
           "max_drawdown": min(dd), "drawdown": dd[-1], "ulcer": math.sqrt(sum(x * x for x in dd) / len(dd)),
           "cdar95": sum(sorted(dd)[:k]) / k, "drawdowns": drawdown_table(s["dates"], lv),
           "avg_nav_gbp": sum(s["nav"]) / len(s["nav"])}
    irr = xirr([(s["dates"][0], -s["nav"][0])] + [(d, -a) for d, a in s["flows"]] + [(s["dates"][-1], s["nav"][-1])])
    out["mwr"] = None if irr is None else (1 + irr) ** (days / 365) - 1
    out["calmar"] = _div(out["cagr"], -out["max_drawdown"])
    if len(r) > 1:
        ex = r - rf
        v5 = _quantile(list(r), 0.05)
        sk, ku = _moments(r)
        dside = math.sqrt(float((np.minimum(ex, 0) ** 2).mean()))
        neg = -float(ex[ex < 0].sum())
        out.update({"vol": _sd(r) * math.sqrt(ANN), "downside_dev": dside * math.sqrt(ANN),
                    "sharpe": _div(float(ex.mean()) * math.sqrt(ANN), _sd(ex)),
                    "sortino": _div(float(ex.mean()) * math.sqrt(ANN), dside),
                    "omega": _div(float(ex[ex > 0].sum()), neg),
                    "var95": -v5, "cvar95": -float(r[r <= v5 + 1e-15].mean()), "skew": sk, "kurtosis": ku,
                    "best_day": float(r.max()), "worst_day": float(r.min()), "positive_days": float((r > 0).mean())})
    if len(r) > 2 and all(x is not None for x in s["b"]):
        b = np.array(s["b"], float)
        bx, act = b - rf, r - b
        ex = r - rf
        beta = _div(float(((bx - bx.mean()) * (ex - ex.mean())).sum()), float(((bx - bx.mean()) ** 2).sum()))
        te = _sd(act) * math.sqrt(ANN)
        bt = s["blevels"][-1] / s["blevels"][0] - 1
        out.update({"bench_return": bt, "excess": total - bt, "bench_vol": _sd(b) * math.sqrt(ANN),
                    "bench_max_drawdown": min(drawdown_path(s["blevels"])),
                    "bench_sharpe": _div(float(bx.mean()) * math.sqrt(ANN), _sd(bx)), "beta": beta,
                    "alpha": None if beta is None else float(ex.mean() - beta * bx.mean()) * ANN,
                    "correlation": float(np.corrcoef(r, b)[0, 1]) if _sd(r) and _sd(b) else None,
                    "tracking_error": te, "information_ratio": _div(float(act.mean()) * ANN, te),
                    "up_capture": _div(float(r[b > 0].mean()), float(b[b > 0].mean())) if (b > 0).any() else None,
                    "down_capture": _div(float(r[b < 0].mean()), float(b[b < 0].mean())) if (b < 0).any() else None})
    return out


def rolling(nav, bench, start, end, key=HEADLINE, n=63):
    """Rolling volatility, Sharpe and beta over n weekdays; windows may reach back before `start`."""
    s = series(nav, bench, "0000-00-00", end, key)
    r, rf = np.array(s["r"]), np.array(s["rf"])
    b = np.array([np.nan if x is None else x for x in s["b"]], float)
    out = {"dates": [], "vol": [], "sharpe": [], "beta": []}
    for i in range(n, len(r) + 1):
        if s["rdates"][i - 1] < start:
            continue
        x, y, f = r[i - n:i], b[i - n:i], rf[i - n:i]
        ex, bx = x - f, y - f
        v = float(((bx - bx.mean()) ** 2).sum())
        out["dates"].append(s["rdates"][i - 1])
        out["vol"].append(_sd(x) * math.sqrt(ANN))
        out["sharpe"].append(_div(float(ex.mean()) * math.sqrt(ANN), _sd(ex)))
        out["beta"].append(_div(float(((bx - bx.mean()) * (ex - ex.mean())).sum()), v) if math.isfinite(v) else None)
    return out


def cone(r_before, n, z=1.6448536269514722):
    """Expected path of 1.0 over n days from the mean and spread of earlier daily log returns, with a
    90% band. A description of the earlier period, not a forecast."""
    g = np.log1p(np.asarray(r_before, float))
    mu, sd = float(g.mean()), float(np.std(g, ddof=1))
    return [{"mid": math.exp(mu * i), "lo": math.exp(mu * i - z * sd * math.sqrt(i)),
             "hi": math.exp(mu * i + z * sd * math.sqrt(i))} for i in range(n + 1)]


# ---------------------------------------------------------------- Python-only extras
def bootstrap(nav, bench, start, end, key=HEADLINE, block=10, reps=4000, seed=7):
    """Circular block-bootstrap 90% intervals for Sharpe and annual alpha, and how often each is above 0."""
    s = series(nav, bench, start, end, key)
    n = len(s["r"])
    if n < 60:
        return {"n": n, "note": "fewer than 60 daily returns: no interval"}
    ex = np.array(s["r"]) - np.array(s["rf"])
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n, size=(reps, math.ceil(n / block)))
    ix = ((starts[:, :, None] + np.arange(block)) % n).reshape(reps, -1)[:, :n]
    e = ex[ix]
    sh = e.mean(1) / e.std(1, ddof=1) * math.sqrt(ANN)
    out = {"n": n, "block_days": block, "reps": reps, "sharpe_lo": float(np.quantile(sh, 0.05)),
           "sharpe_hi": float(np.quantile(sh, 0.95)), "sharpe_p_positive": float((sh > 0).mean())}
    if all(x is not None for x in s["b"]):
        bx = (np.array(s["b"], float) - np.array(s["rf"]))[ix]
        db = bx - bx.mean(1, keepdims=True)
        beta = (db * (e - e.mean(1, keepdims=True))).sum(1) / (db ** 2).sum(1)
        al = (e.mean(1) - beta * bx.mean(1)) * ANN
        out.update({"alpha_lo": float(np.quantile(al, 0.05)), "alpha_hi": float(np.quantile(al, 0.95)),
                    "alpha_p_positive": float((al > 0).mean())})
    return out


def risk_contribution(prices, weights):
    """Share of book volatility and of expected shortfall (worst 5% of days) per holding. prices: daily GBP
    prices by holding, NaN where a holding has none; weights: fraction of NAV (cash contributes nothing).
    Volatility takes the moves between days every holding has a price (portfolio_opt.common_day_returns). The
    worst days are one-day losses, so they take each holding's own returns, on the days all have one.
    window.short_history names the holdings that lack days."""
    from cluster_stress import own_returns
    from holdings_review import es_shares
    from portfolio_opt import common_day_returns, lw_cov
    cols = [c for c in prices.columns if weights.get(c)]
    moves, rows_per_day = common_day_returns(prices[cols])
    S, _, _ = lw_cov(moves)
    w = np.array([weights[c] for c in cols])
    var = float(w @ S @ w)
    es, window, gaps = es_shares(own_returns(prices[cols]), {c: weights[c] for c in cols})
    return {"book_vol": math.sqrt(var * ANN * rows_per_day), "days": len(moves), "window": window,
            "rows": sorted(({"symbol": c, "weight": weights[c], "vol_share": float(w[i] * (S @ w)[i] / var),
                             "es_share": es.get(c)} for i, c in enumerate(cols)), key=lambda x: -x["vol_share"]),
            "gaps": gaps}


def holding_prices(positions, errs):
    """Daily GBP prices of the current holdings over two years (network); NaN on a day a holding has none."""
    from portfolio_opt import price_frame
    rows = [{"ticker": r["symbol"], "yahoo": r["yahoo"], "ccy": r["currency"], "px_book": r["price"]}
            for r in positions.to_dict("records") if r["asset_class"] != "cash" and " " not in r["symbol"]]
    return price_frame(rows, "2y", errs, base="GBP")[0]


def book_dict(positions, nav):
    """The latest positions.csv snapshot in the portfolio_context.json shape the book tools read."""
    day = positions["date"].max()
    cur = positions[positions["date"] == day]
    held, cash = cur[cur["asset_class"] != "cash"], float(cur.loc[cur["asset_class"] == "cash", "value_gbp"].sum())
    total = float(cur["value_gbp"].sum())
    year = nav[nav["date"] >= day[:4]]
    peak, last = year.loc[year["nav_gbp"].idxmax()], float(nav.iloc[-1]["nav_gbp"])
    levels = nav[nav["date"] < day[:4]]["twr_index"]
    ytd = float(nav.iloc[-1]["twr_index"] / levels.iloc[-1] - 1) if len(levels) else None
    fx = {r["currency"]: r["value_gbp"] / (r["qty"] * r["price"]) for r in held.to_dict("records")
          if r["qty"] and r["price"] and " " not in r["symbol"]}
    return {"as_of": day, "base_currency": "GBP", "nav": total, "cash": cash, "fx_rates_to_gbp": {**fx, "GBP": 1.0},
            "performance_twr": {"YTD": ytd} if ytd is not None else {},
            "drawdown": {"peak_nav": float(peak["nav_gbp"]), "peak_date": peak["date"].replace("-", ""),
                         "current_nav": last, "pct": last / float(peak["nav_gbp"]) - 1},
            "rows": [{"ticker": r["symbol"], "yahoo": r["yahoo"], "currency": r["currency"], "qty": r["qty"],
                      "price_local": r["price"], "gbp": r["value_gbp"], "weight": r["weight"], "cluster": r["theme"]}
                     for r in held.to_dict("records")]}


def attribution(book, trades, nav):
    """Held-versus-traded split of the year-to-date gap to the benchmark (tools/book_attribution.py; network).
    That tool reports against VWRP.L, the committee's benchmark, not the headline one here."""
    import book_attribution as ba
    from common import load_config_json
    fills = [{k: (None if isinstance(v, float) and v != v else v) for k, v in r.items()} for r in trades.to_dict("records")]
    flows = [{"date": r["date"], "amount_gbp": r["flow_gbp"]} for r in nav.to_dict("records") if r["flow_gbp"]]
    first = min(_d(trades["trade_time"].min()), dt.date(_d(book["as_of"]).year, 1, 1)) - dt.timedelta(days=10)
    res = ba.build(book, fills, ba.default_price_fn(first), flows=flows, taxonomy=load_config_json("taxonomy.json"),
                   n_files=1, fx_fn=ba.default_fx_fn())
    y = res["windows"].get("ytd") or {}
    return {"status": res["status"], "window": {k: y.get(k) for k in ("start", "end")}, "returns_pct": y.get("returns_pct"),
            "decomposition_pp": y.get("decomposition_pp"), "by_cluster_pp": (y.get("by_cluster_pp") or [])[:12],
            "by_ticker_trading_effect_pp": y.get("by_ticker_trading_effect_pp"), "reconciliation": res["reconciliation"], "n_gaps": len(res["gaps"])}


def costs(trades, nav_gbp):
    """Turnover and cost ledger by year (tools/trade_stats.ledger: commissions charged, the rest estimated)."""
    import trade_stats
    return trade_stats.ledger(trades.to_dict("records"), nav_gbp)


WINDOWS = ("1M", "3M", "YTD", "1Y", "ALL")


def build(store, extras=True, errs=None):
    """The statistics document. store: {name: frame}."""
    errs = errs if errs is not None else []
    nav, bench, trades, pos = (store[k] for k in ("nav", "benchmarks", "trades", "positions"))
    if not len(nav):
        raise ValueError("nav.csv is empty: run the sync first")
    end, first = nav.iloc[-1]["date"], nav.iloc[0]["date"]
    ords = orders(on_oldest_lots(trades, pos))
    out = {"as_of": end, "calc_version": CALC_VERSION, "headline_benchmark": BENCHES[HEADLINE],
           "history": {"nav_from": first, "trades_from": trades["trade_time"].min()[:10] if len(trades) else None},
           "provisional": bool(nav.iloc[-1]["provisional"]), "windows": {}}
    for w in WINDOWS:
        start = window_start(end, w, first)
        if w != "ALL" and start <= first:
            out["windows"][w] = {"note": f"NAV history starts {first}"}
            continue
        c = core(nav, bench, start, end)
        c["start"] = start
        c["vs"] = {}
        for k, label in BENCHES.items():
            x = core(nav, bench, start, end, k)
            c["vs"][label] = {m: x.get(m) for m in ("bench_return", "excess", "beta", "alpha", "information_ratio")}
        c["trading"] = trading(ords, start, end, c.get("avg_nav_gbp"))
        out["windows"][w] = c
    s = series(nav, bench, first, end)
    out["monthly"] = {"book": monthly(s["dates"], s["levels"])}
    if all(x is not None for x in s["blevels"]):
        out["monthly"]["benchmark"] = monthly(s["dates"], s["blevels"])
    if len(pos):
        day = pos["date"].max()
        cur = pos[pos["date"] == day]
        held = cur[cur["asset_class"] != "cash"]
        w = held["weight"]
        out["book"] = {"date": day, "lines": len(held), "cash_weight": float(cur["weight"].sum() - w.sum()),
                       "top5_weight": float(w.nlargest(5).sum()), "effective_lines": _div(w.sum() ** 2, (w ** 2).sum()),
                       "unrealized_gbp": float(held["unrealized_gbp"].sum()),
                       "by_theme": held.groupby("theme")["weight"].sum().sort_values(ascending=False).to_dict(),
                       "by_currency": cur.groupby("currency")["weight"].sum().sort_values(ascending=False).to_dict()}
    if extras:
        out["bootstrap"] = {w: bootstrap(nav, bench, out["windows"][w]["start"], end)
                            for w in ("YTD", "ALL") if "start" in out["windows"][w]}
        if len(pos):
            try:
                prices = holding_prices(cur, errs)
                out["risk_contribution"] = risk_contribution(prices, dict(zip(cur["symbol"], cur["weight"])))
            except Exception as ex:  # noqa: BLE001 - network or sparse data: reported, not fatal
                errs.append(f"risk contribution: {type(ex).__name__}: {ex}")
            book = book_dict(pos, nav)
            import policy
            out["policy_drawdown"] = policy.drawdown_reading(policy.load_policy(), book["drawdown"]["pct"])
            out["policy_drawdown"]["basis"] = "NAV against its year-to-date peak, deposits included (the policy's measure)"
            try:
                out["attribution"] = attribution(book, trades, nav)
            except Exception as ex:  # noqa: BLE001
                errs.append(f"attribution: {type(ex).__name__}: {ex}")
        try:
            out["costs"] = costs(trades, float(nav.iloc[-1]["nav_gbp"]))
        except Exception as ex:  # noqa: BLE001
            errs.append(f"cost ledger: {type(ex).__name__}: {ex}")
    out["gaps"] = errs
    return out


HISTORY_METRICS = ("return", "excess", "bench_return", "vol", "sharpe", "sortino", "calmar", "max_drawdown", "drawdown",
                   "cvar95", "beta", "alpha", "information_ratio", "mwr")
HISTORY_TRADING = ("closes", "win_rate", "profit_factor", "expectancy_gbp", "realized_gbp", "commission_gbp", "turnover")


def history_rows(stats):
    """stats_history.csv rows for one run: as_of x window x metric."""
    rows = []
    for w, c in stats["windows"].items():
        for src, names, pre in ((c, HISTORY_METRICS, ""), (c.get("trading") or {}, HISTORY_TRADING, "trade_")):
            for m in names:
                if _ok(src.get(m)):
                    rel = m in ("excess", "bench_return", "beta", "alpha", "information_ratio")
                    rows.append({"as_of": stats["as_of"], "window": w, "metric": pre + m,
                                 "value": round(float(src[m]), 8), "benchmark": HEADLINE if rel else "",
                                 "calc_version": stats["calc_version"]})
    return pd.DataFrame(rows, columns=["as_of", "window", "metric", "value", "benchmark", "calc_version"])
