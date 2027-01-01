"""Portfolio performance desk: sync IBKR history into portfolio_data/, compute statistics, build the dashboard.

  tools/py tools/portfolio_perf.py need                  which read-only IBKR calls to make now
  tools/py tools/portfolio_perf.py run [sources] [--offline]
                                                         sync + statistics + dashboard + summary (JSON)
  tools/py tools/portfolio_perf.py stats [--window YTD] [--from D --to D] [--offline]
                                                         statistics from the stored CSVs, no sync
  tools/py tools/portfolio_perf.py dashboard [--empty]   rebuild the page from the last statistics (--empty: the committed "Load data" page)
  tools/py tools/portfolio_perf.py sql "select ..."      read-only SQL over an in-memory copy of the CSVs
  tools/py tools/portfolio_perf.py check                 structural checks on the CSVs; exit 1 on a problem

`run` sources, all optional and combined:
  (default)            captures left in .claude/state/broker_inbox/ by scripts/hooks/broker_capture.py; when
                       there are none, the responses in this checkout's newest Claude Code transcript
  --transcript PATH    a Claude Code transcript (.jsonl), or `latest` for this checkout's newest one
  --file PATH ...      saved IBKR responses or a run folder's trade_history.json
--offline skips the parts that need prices for every holding (risk contribution, attribution).
--data-dir DIR uses another folder than portfolio_data/ (tests, trials).

The broker is read-only: this tool never talks to it. The session makes the calls that `need` lists.
Statistics: tools/perf_stats.py. Files: tools/perf_store.py. Page: tools/perf_dashboard.py.
"""
import argparse
import datetime as dt
import glob
import json
import os
import re

import perf_dashboard
import perf_stats
import perf_store as ps
from common import jprint, main_guard




def need(today=None, data_dir=None):
    today = today or dt.datetime.now(dt.timezone.utc).date()
    log = ps.union("sync_log", ps.read("sync_log", data_dir), ps.read_ref("sync_log") if data_dir is None else None)
    done = ps.covered_to(log)
    periods, gap = ps.plan_periods(done, today)
    out = {"trades_covered_to": done.isoformat() if done else None,
           "calls": [{"tool": "get_account_trades", "period": p} for p in periods]
           + [{"tool": t} for t in ("get_pa_performance_all_periods", "get_account_positions", "get_account_balances",
                                    "get_account_summary")],
           "then": "tools/py tools/portfolio_perf.py run"}
    if gap:
        out["warning"] = (f"IBKR no longer supplies trades from {gap[0]} to {gap[1]}: that gap can only be filled from an "
                          "activity statement")
    nav = ps.read("nav", data_dir)
    if len(nav) and (today - dt.date.fromisoformat(nav.iloc[-1]["date"])).days > 360:
        out["nav_warning"] = "the stored NAV is about a year old: days older than one year can no longer be pulled"
    return out


def latest_transcript():
    base = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects",
                        re.sub(r"[^A-Za-z0-9]", "-", ps.ROOT))
    found = glob.glob(os.path.join(base, "*.jsonl"))
    if not found:
        raise ps.StoreError(f"no transcript found under {base}")
    return max(found, key=os.path.getmtime)


def _store(data_dir):
    return {n: ps.read(n, data_dir) for n in ps.SCHEMAS}


def _r(v, nd=4):
    return round(float(v), nd) if isinstance(v, (int, float)) and not isinstance(v, bool) and v is not None else v


def headline(stats, window):
    """The figures a short answer needs, for one window."""
    c = stats["windows"].get(window) or {}
    if "return" not in c:
        return c
    t = c["trading"]
    keys = ("base_date", "end_date", "return", "bench_return", "excess", "pnl_gbp", "net_flows_gbp", "mwr", "vol", "sharpe",
            "max_drawdown", "drawdown", "beta", "alpha")
    return {**{k: _r(c.get(k)) for k in keys}, "trading": {k: _r(t[k]) for k in (
        "closes", "win_rate", "win_rate_lo", "win_rate_hi", "profit_factor", "realized_gbp", "expectancy_gbp", "median_hold_win",
        "median_hold_loss", "rebuys_after_loss", "commission_gbp", "turnover")}}


def compute(data_dir, offline, errs, save_history):
    store = _store(data_dir)
    stats = perf_stats.build(store, extras=not offline, errs=errs)
    stats["built_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats["offline"] = offline
    if save_history:
        new, old = perf_stats.history_rows(stats), store["stats_history"]
        ps.write("stats_history", ps.concat("stats_history", old[old["as_of"] != stats["as_of"]], new), data_dir)
    return perf_dashboard._clean(stats)


def new_trades(new, store):
    """One line per new stock or bond order, oldest first. `store` is the whole store with the new fills in it."""
    df = perf_stats.on_oldest_lots(store["trades"], store["positions"])
    df = df[df["trade_id"].isin(new["trade_id"])]
    return [{"date": o["time"][:10], "symbol": o["symbol"], "side": o["side"], "size": o["size"], "value_gbp": round(o["net_gbp"], 2),
             "pnl_gbp": round(o["pnl_gbp"], 2) if o["pnl_gbp"] else None} for o in perf_stats.orders(df)]


def run(a):
    caps, bad = ps.load_inbox()
    if a.transcript or not (caps or a.file):
        c, b = ps.load_transcript(latest_transcript() if a.transcript in (None, "latest") else a.transcript)
        caps, bad = caps + c, bad + b
    caps += ps.load_files(a.file or [])
    if not caps:
        raise ps.StoreError("no IBKR responses to sync" + (": " + "; ".join(bad) if bad else "")
                            + ". Make the calls listed by `need` first, or pass --file")
    rep = ps.sync(caps, data_dir=a.data_dir, ref=None if a.data_dir else "origin/main")
    errs = []
    stats = compute(a.data_dir, a.offline, errs, save_history=True)
    out_dir = a.out_dir or perf_dashboard.OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "stats.json"), "w", encoding="utf-8") as fh:
        json.dump(stats, fh, indent=1)
    page = perf_dashboard.build(stats, a.data_dir, os.path.join(out_dir, "dashboard.html"))
    done = os.path.join(ps.INBOX, "done")
    for c in caps:
        if c.get("path"):
            os.makedirs(done, exist_ok=True)
            os.replace(c["path"], os.path.join(done, os.path.basename(c["path"])))
    fresh = new_trades(rep["new_trades"], _store(a.data_dir)) if len(rep["new_trades"]) else []
    jprint({"as_of": stats["as_of"], "provisional": stats["provisional"], "first_load": rep["first_load"],
            "since": (rep["previous"] or {}).get("run_utc"), "new_fills": rep["entry"]["trades_added"],
            "new_orders": len(fresh), "new_orders_latest": fresh[-25:], "fills_total": rep["entry"]["trades_total"],
            "nav_gbp": _r(rep["entry"]["nav_last_gbp"], 2), "benchmark": stats["headline_benchmark"],
            "headline": {w: headline(stats, w) for w in ("1M", "YTD", "ALL")}, "confidence": stats.get("bootstrap"),
            "policy_drawdown": stats.get("policy_drawdown"), "warnings": rep["warnings"] + bad, "gaps": errs,
            "check": ps.check(a.data_dir) or "ok", "stats": os.path.join(out_dir, "stats.json"), "dashboard": page})


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("need", "run", "stats", "dashboard", "sql", "check"):
        p = sub.add_parser(name)
        p.add_argument("--data-dir")
        if name in ("run", "stats"):
            p.add_argument("--offline", action="store_true")
        if name in ("run", "dashboard"):
            p.add_argument("--out-dir")
        if name == "run":
            p.add_argument("--transcript")
            p.add_argument("--file", nargs="+")
        elif name == "stats":
            p.add_argument("--window", choices=perf_stats.WINDOWS)
            p.add_argument("--from", dest="start")
            p.add_argument("--to", dest="end")
        elif name == "dashboard":
            p.add_argument("--empty", action="store_true")
        elif name == "sql":
            p.add_argument("query")
    a = ap.parse_args()
    if a.cmd == "need":
        jprint(need(data_dir=a.data_dir))
    elif a.cmd == "run":
        run(a)
    elif a.cmd == "stats":
        if a.start or a.end:
            s = _store(a.data_dir)
            end = a.end or s["nav"].iloc[-1]["date"]
            start = a.start or s["nav"].iloc[0]["date"]
            c = perf_stats.core(s["nav"], s["benchmarks"], start, end)
            ords = perf_stats.orders(perf_stats.on_oldest_lots(s["trades"], s["positions"]))
            c["trading"] = perf_stats.trading(ords, start, end, c.get("avg_nav_gbp"))
            jprint(perf_dashboard._clean(c))
            return
        stats = compute(a.data_dir, a.offline, [], save_history=False)
        jprint(stats["windows"][a.window] if a.window else stats)
    elif a.cmd == "dashboard":
        out_dir, stats = a.out_dir or perf_dashboard.OUT_DIR, None
        if not a.empty:
            with open(os.path.join(out_dir, "stats.json"), encoding="utf-8") as fh:
                stats = json.load(fh)
        out = None if a.empty and not a.out_dir else os.path.join(out_dir, os.path.basename(perf_dashboard.PAGE) if a.empty else "dashboard.html")
        jprint({"wrote": perf_dashboard.build(stats, a.data_dir, out, a.empty)})
    elif a.cmd == "sql":
        cols, rows = ps.query(a.query, a.data_dir)
        jprint({"columns": cols, "rows": [list(r) for r in rows]})
    elif a.cmd == "check":
        bad = ps.check(a.data_dir)
        jprint({"ok": not bad, "problems": bad})
        raise SystemExit(1 if bad else 0)


if __name__ == "__main__":
    main_guard(main)
