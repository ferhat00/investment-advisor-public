"""CSV store behind the portfolio performance desk (tools/portfolio_perf.py): schemas, sync, checks.

The store is `portfolio_data/` at the repo root. It is the long-term record of the account: the IBKR
connector only reaches about five quarters of fills and one year of daily NAV. One file per kind of row:

  trades.csv         one row per fill (stocks, bonds and FX conversions). APPEND ONLY, key trade_id. GBP
                     columns use the trade-date FX rate and are frozen when first written. `theme` is a
                     label from config/taxonomy.json and is refreshed. `transfer_tax` is UK stamp duty
                     reserve tax, Hong Kong stamp duty, or the French, Italian or Spanish financial
                     transaction tax, in the trade currency. The broker's fills carry no field for any of
                     them, so transfer_tax() works it out from config/costs.json. The broker puts UK and
                     Hong Kong stamp duty in the trade's cost and realised P&L, but charges the other three
                     apart from the trade, so neither commission nor realised P&L shows them. It is frozen
                     when first written.
  nav.csv            one row per day: NAV, daily time-weighted return, chained index, inferred external
                     flow. The latest point is provisional until IBKR settles it, so it can be revised.
  positions.csv      one row per holding per snapshot date, plus a CASH row.
  benchmarks.csv     daily GBP total-return index levels and SONIA; rebuilt each run.
  stats_history.csv  one row per run date, window and metric (a log of what was reported).
  sync_log.csv       one row per sync.

Broker responses arrive as *captures*: {"tool", "input", "captured_utc", "response"} files in the
git-ignored inbox .claude/state/broker_inbox/ (written by scripts/hooks/broker_capture.py), or are read
from a Claude Code transcript, or from plain response files. Nothing here talks to the broker.

Library module; the command line is tools/portfolio_perf.py.
"""
import csv
import datetime as dt
import glob
import io
import json
import math
import os
import re
import subprocess
import tempfile

import pandas as pd

from common import BOND_CLUSTER, IBKR_YAHOO, load_config_json, transaction_tax_rate

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = os.path.join(ROOT, "portfolio_data")
INBOX = os.path.join(ROOT, ".claude", "state", "broker_inbox")
BASE = "GBP"

SCHEMAS = {
    "trades": ["trade_id", "trade_time", "order_id", "symbol", "company_name", "yahoo", "theme", "sec_type",
               "side", "size", "price", "unit_price", "currency", "net_amount", "commission", "transfer_tax",
               "realized_pnl", "exchange", "order_type", "fx_to_gbp", "net_gbp", "commission_gbp",
               "realized_pnl_gbp", "first_seen_utc"],
    "nav": ["date", "nav_gbp", "ret", "twr_index", "flow_gbp", "provisional", "updated_utc"],
    "positions": ["date", "symbol", "yahoo", "theme", "asset_class", "currency", "qty", "price", "avg_price",
                  "value_gbp", "unrealized_gbp", "weight", "taken_utc"],
    "benchmarks": ["date", "spy_gbp", "vwrp", "qqq_gbp", "mix_60_40", "sonia_pct"],
    "stats_history": ["as_of", "window", "metric", "value", "benchmark", "calc_version"],
    "sync_log": ["run_utc", "trades_covered_to", "trades_added", "trades_total", "nav_days_added",
                 "nav_days_revised", "nav_last_date", "nav_last_gbp", "positions_date", "warnings"],
}
# Columns added after a file was first written. A file without them still reads, with them blank; the next sync
# fills them in. Another checkout's copy (read_ref) can predate the column, and an unreadable copy would drop the
# rows it holds from the union.
ADDED = {"trades": ["transfer_tax"]}
KEYS = {"trades": ["trade_id"], "nav": ["date"], "positions": ["date", "symbol"], "benchmarks": ["date"],
        "stats_history": ["as_of", "window", "metric"], "sync_log": ["run_utc"]}
SORT = {"trades": ["trade_time", "trade_id"], "stats_history": ["as_of", "window", "metric"]}
NUMERIC = {
    "trades": ["size", "price", "unit_price", "net_amount", "commission", "transfer_tax", "realized_pnl", "fx_to_gbp",
               "net_gbp", "commission_gbp", "realized_pnl_gbp"],
    "nav": ["nav_gbp", "ret", "twr_index", "flow_gbp", "provisional"],
    "positions": ["qty", "price", "avg_price", "value_gbp", "unrealized_gbp", "weight"],
    "benchmarks": ["spy_gbp", "vwrp", "qqq_gbp", "mix_60_40", "sonia_pct"],
    "stats_history": ["value"],
    "sync_log": ["trades_added", "trades_total", "nav_days_added", "nav_days_revised", "nav_last_gbp"],
}
TOOLS = {"get_account_trades": "trades", "get_pa_performance_all_periods": "performance",
         "get_account_positions": "positions", "get_account_balances": "balances",
         "get_account_summary": "summary"}
FLOW_FLOOR_GBP = 1.0        # IBKR rounds cumulative returns to 8 dp, which leaves noise of about 0.001 GBP
OVERLAP_DAYS = 3


class StoreError(ValueError):
    pass


# ---------------------------------------------------------------- files
def path_of(name, data_dir=None):
    return os.path.join(data_dir or DATA_DIR, name + ".csv")


def empty(name):
    return pd.DataFrame({c: pd.Series(dtype=float if c in NUMERIC[name] else object) for c in SCHEMAS[name]})


def _parse(name, text, where):
    df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    added = [c for c in ADDED.get(name, ()) if c not in df.columns]
    if added and list(df.columns) == [c for c in SCHEMAS[name] if c not in added]:
        df = df.reindex(columns=SCHEMAS[name], fill_value="")
    if list(df.columns) != SCHEMAS[name]:
        raise StoreError(f"{where}: columns {list(df.columns)} do not match the {name} schema")
    for c in NUMERIC[name]:
        bad = (df[c] != "") & pd.to_numeric(df[c], errors="coerce").isna()
        if bad.any():
            raise StoreError(f"{where}: non-numeric {c} on {int(bad.sum())} row(s), first at data row "
                             f"{int(bad.to_numpy().argmax()) + 1}")
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def read(name, data_dir=None):
    p = path_of(name, data_dir)
    if not os.path.isfile(p):
        return empty(name)
    with open(p, encoding="utf-8", newline="") as fh:
        return _parse(name, fh.read(), os.path.basename(p))


def read_ref(name, ref="origin/main", root=ROOT):
    """The same file on the local copy of `ref` (no fetch), or an empty frame. Lets a run in one
    worktree keep rows that another session already merged."""
    try:
        r = subprocess.run(["git", "-C", root, "show", f"{ref}:portfolio_data/{name}.csv"],
                           capture_output=True, timeout=30)
        if r.returncode == 0:
            return _parse(name, r.stdout.decode("utf-8"), f"{ref}:{name}.csv")
    except (OSError, subprocess.SubprocessError, StoreError):
        pass
    return empty(name)


def _fmt(v):
    if v is None or (isinstance(v, float) and v != v) or v is pd.NaT:
        return ""
    if isinstance(v, float):
        return str(int(v)) if v == int(v) and abs(v) < 1e15 else repr(round(v, 10))
    return str(v)


def write(name, df, data_dir=None):
    """Sorted, deduplicated-by-key, LF, written to a temp file and renamed into place."""
    d = data_dir or DATA_DIR
    df = df[SCHEMAS[name]]
    dup = df.duplicated(KEYS[name])
    if dup.any():
        raise StoreError(f"{name}: {int(dup.sum())} duplicate key(s) on {KEYS[name]}")
    df = df.sort_values(SORT.get(name, KEYS[name]), kind="stable")
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(SCHEMAS[name])
            w.writerows([_fmt(v) for v in row] for row in df.itertuples(index=False, name=None))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path_of(name, d))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def concat(name, *frames):
    frames = [f[SCHEMAS[name]] for f in frames if f is not None and len(f)]
    return pd.concat(frames, ignore_index=True) if frames else empty(name)


def union(name, first, *rest):
    """Rows of all frames; on a key clash the earliest frame in the argument list wins."""
    return concat(name, first, *rest).drop_duplicates(KEYS[name], keep="first").reset_index(drop=True)


# ---------------------------------------------------------------- captures
def _now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _payload(resp):
    """A broker response in any of the shapes hosts hand over -> dict. Raises on a shortened one."""
    if isinstance(resp, dict) and "content" in resp and "trades" not in resp:
        resp = resp["content"]
    if isinstance(resp, list):
        resp = "".join(b.get("text", "") for b in resp if isinstance(b, dict))
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except ValueError:
            raise StoreError(f"broker response is not complete JSON (starts {resp[:60]!r})") from None
        return _payload(resp) if isinstance(resp, (list, str)) else resp
    if not isinstance(resp, dict):
        raise StoreError("broker response has an unexpected shape")
    return resp


def kind_of(payload):
    if "trades" in payload:
        return "trades"
    if "portfolio_measure" in payload or "accounts" in payload:
        return "performance"
    if "positions" in payload:
        return "positions"
    if "balances" in payload:
        return "balances"
    if "net_liquidation" in payload:
        return "summary"
    return None


def load_inbox(inbox=None):
    """Captures in the inbox, oldest first. Returns (captures, problems)."""
    caps, bad = [], []
    for p in sorted(glob.glob(os.path.join(inbox or INBOX, "*.json"))):
        try:
            with open(p, encoding="utf-8") as fh:
                c = json.load(fh)
            caps.append({"kind": TOOLS[c["tool"]], "input": c.get("input") or {}, "path": p,
                         "utc": c["captured_utc"], "data": _payload(c["response"])})
        except (OSError, ValueError, KeyError) as ex:
            bad.append(f"{os.path.basename(p)}: {ex}")
    return caps, bad


def load_files(paths):
    """Plain response files (saved tool results, or a run folder's trade_history.json)."""
    caps = []
    for p in paths:
        with open(p, encoding="utf-8") as fh:
            data = _payload(json.load(fh))
        if "tool" in data and "response" in data:
            caps.append({"kind": TOOLS[data["tool"]], "input": data.get("input") or {}, "path": None,
                         "utc": data["captured_utc"], "data": _payload(data["response"])})
            continue
        k = kind_of(data)
        if not k:
            raise StoreError(f"{p}: not a recognised IBKR response")
        utc = dt.datetime.fromtimestamp(os.path.getmtime(p), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if k == "performance":      # the response says when it was made; a copied file's mtime does not
            made = str(next(iter(data["accounts"].values())).get("last_successful_update") or "")
            utc = made.replace(" ", "T") + "Z" if len(made) == 19 else utc
        caps.append({"kind": k, "input": {}, "utc": utc, "data": data, "path": None})
    return caps


def load_transcript(path):
    """Broker responses recorded verbatim in a Claude Code transcript (.jsonl): the fallback when the
    capture hook did not run. A response the host moved to a file is followed only when that file
    sits in the transcript's own tool-results folder."""
    uses, caps, bad = {}, [], []
    own = os.path.realpath(os.path.splitext(path)[0])
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if "get_account_" not in line and "get_pa_performance" not in line and "tool_result" not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            content = (rec.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if b.get("type") == "tool_use" and b["name"].rsplit("__", 1)[-1] in TOOLS:
                    uses[b["id"]] = (b["name"].rsplit("__", 1)[-1], b.get("input") or {})
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in uses and not b.get("is_error"):
                    tool, inp = uses[b["tool_use_id"]]
                    body = b.get("content")
                    text = body if isinstance(body, str) else "".join(x.get("text", "") for x in body or [])
                    if "saved to" in text[:600].lower():
                        saved = next((w.strip("`'\"().,") for w in text.split() if "tool-results" in w), None)
                        if saved and os.path.realpath(saved).startswith(own + os.sep) and os.path.isfile(saved):
                            with open(saved, encoding="utf-8") as sf:
                                text = sf.read()
                    try:
                        caps.append({"kind": TOOLS[tool], "input": inp, "path": None, "data": _payload(text),
                                     "utc": (rec.get("timestamp") or _now())[:19] + "Z"})
                    except StoreError as ex:
                        bad.append(f"{tool}: {ex}")
    return caps, bad


# ---------------------------------------------------------------- which calls are needed
def _qstart(d, back=0):
    y, q = d.year, (d.month - 1) // 3 - back
    while q < 0:
        y, q = y - 1, q + 4
    return dt.date(y, 3 * q + 1, 1)


_QUARTERS = ["LAST_QUARTER", "TWO_QUARTERS_AGO", "THREE_QUARTERS_AGO", "FOUR_QUARTERS_AGO"]


def period_window(period, day):
    """(first, last) date covered by an IBKR trades period requested on `day`."""
    if period in (None, "", "TODAY"):
        return day, day
    if period.startswith("DAYS_"):
        return day - dt.timedelta(days=int(period[5:]) - 1), day
    if period == "MONTH_TO_DATE":
        return day.replace(day=1), day
    if period == "YEAR_TO_DATE":
        return dt.date(day.year, 1, 1), day
    if period in _QUARTERS:
        n = _QUARTERS.index(period) + 1
        return _qstart(day, n), _qstart(day, n - 1) - dt.timedelta(days=1)
    raise StoreError(f"unknown trades period {period!r}")


def plan_periods(covered_to, today):
    """Smallest set of get_account_trades periods that covers covered_to - OVERLAP_DAYS .. today.
    Returns (periods, gap): gap is the (from, to) stretch IBKR can no longer supply, or None."""
    reach = _qstart(today, 4)
    start = reach if covered_to is None else covered_to - dt.timedelta(days=OVERLAP_DAYS)
    gap = (covered_to + dt.timedelta(days=1), reach - dt.timedelta(days=1)) \
        if covered_to and covered_to + dt.timedelta(days=1) < reach else None
    start = max(start, reach)
    for p in ("DAYS_7", "DAYS_30", "DAYS_60", "DAYS_90", "YEAR_TO_DATE"):
        if period_window(p, today)[0] <= start:
            return [p], gap
    out = ["YEAR_TO_DATE"]
    for p in _QUARTERS:
        a, b = period_window(p, today)
        if b < dt.date(today.year, 1, 1) and b >= start:
            out.append(p)
    return out, gap


def covered_to(log):
    v = [x for x in log["trades_covered_to"] if x] if len(log) else []
    return dt.date.fromisoformat(max(v)) if v else None


# ---------------------------------------------------------------- trades
def theme_map():
    from book_attribution import cluster_map
    return cluster_map(load_config_json("taxonomy.json"))


def theme_of(symbol, sec_type, themes):
    """Theme label of a fill: fx for conversions; a bond the taxonomy does not name is rates duration."""
    if sec_type == "CASH":
        return "fx"
    return themes.get(symbol) or (BOND_CLUSTER if sec_type == "BOND" else "unclassified")


def yahoo_of(symbol, currency, exchange, sec_type="STK"):
    if sec_type != "STK":
        return ""
    if symbol in IBKR_YAHOO:
        return IBKR_YAHOO[symbol]
    if currency == "USD":
        return symbol
    from book_attribution import CCY_SUFFIX, EXCH_SUFFIX
    sfx = EXCH_SUFFIX.get(exchange or "") or (CCY_SUFFIX.get(currency) or [""])[0]
    base = symbol.rstrip(".").replace(".", "-")
    return (base.zfill(4) if sfx == ".HK" and base.isdigit() else base) + sfx


# Words in a broker company name that mark a fund, which none of these taxes reaches. The broker also fills ETFs on dark
# venues whose code does not say ETF, and an iShares name need not say ETF.
FUND_WORDS = {"ETF", "ETC", "ETN", "UCITS", "ISHARES", "REIT", "TRACKER"}
# Last words of a company name that give a legal form no French, Italian or Spanish company uses: a Dutch NV such
# as STMicroelectronics or Stellantis has its home listing in Paris or Milan but is outside those taxes.
FOREIGN_FORMS = {"NV", "PLC", "AG", "LTD", "LIMITED"}
# Home-listing suffixes (tools/common.py IBKR_YAHOO, else the venue) whose costs transaction_tax entry falls on the
# issuer: France, Italy and Spain tax shares of their own companies wherever the shares are bought.
ISSUER_TAXES = ("PA", "MI", "MC")


def _tax_key(row):
    """The costs.json entry a stock fill's transfer tax falls under: 'stamp_duty' (UK), a transaction_tax suffix
    ('HK', 'PA', 'MI', 'MC'), or None. Exemptions are left to transfer_tax()."""
    if row.get("sec_type") != "STK":
        return None
    ccy, exch = row.get("currency"), str(row.get("exchange") or "").upper()
    if ccy == "GBP":
        return "stamp_duty"
    if ccy == "HKD" or exch == "SEHK":
        return "HK"
    sfx = yahoo_of(str(row.get("symbol") or ""), ccy, exch).rpartition(".")[2]
    return sfx if ccy == "EUR" and sfx in ISSUER_TAXES else None


def transfer_tax(row, costs):
    """Transfer tax on one fill, in its trade currency; 0.0 on any fill none of these taxes reaches.

    UK: costs stamp_duty.rate on a purchase of a stock in GBP, unless it was filled on an ETF venue, its name marks
    a fund, or its name ends in DI (a depositary interest in a foreign company) or LTD (a company incorporated
    outside the UK: a UK company whose shares trade must be a PLC). AIM shares are exempt too, but a fill cannot
    show one, so they are charged.
    Hong Kong: the HK transaction_tax rate on each side of a stock filled on SEHK or in HKD, unless its name marks a
    fund, with any fraction rounded up to round_up_to, per fill.
    France, Italy, Spain: the PA, MI or MC transaction_tax rate on a purchase of a stock in EUR whose home listing is
    Paris, Milan or Madrid, unless its name marks a fund or ends in a foreign legal form. Companies below each
    country's market-cap floor are exempt, but a fill cannot show one, so they are charged. The broker taxes a day's
    net purchase of a line at one settlement place, so a buy sold again the same day is charged here and not by
    it. A US-listed ADR of such a company can be taxed too, but a USD fill does not show the issuer's country, so it
    is not charged."""
    key = _tax_key(row)
    if key is None:
        return 0.0
    words = re.findall(r"[A-Z0-9]+", str(row.get("company_name") or "").upper())
    if FUND_WORDS & set(words):
        return 0.0
    net, side, exch = abs(float(row["net_amount"])), str(row.get("side")).lower(), str(row.get("exchange") or "").upper()
    if key == "stamp_duty":
        if side != "buy" or "ETF" in exch or (words and words[-1] in ("DI", "LTD", "LIMITED")):
            return 0.0
        return float(costs["stamp_duty"]["rate"]) * net
    if key == "HK":
        step = float(costs["transaction_tax"]["by_suffix"]["HK"]["round_up_to"])
        return math.ceil(transaction_tax_rate(costs, "HK", side) * net / step) * step
    if words and (words[-1] in FOREIGN_FORMS or words[-2:] == ["N", "V"]):
        return 0.0
    return transaction_tax_rate(costs, key, side) * net


def tax_outside_cost_basis(row, costs):
    """True when the broker charges this fill's transfer tax apart from the trade, so its commission and realised
    P&L leave the tax out (costs in_broker_cost_basis: false, the French, Italian and Spanish taxes)."""
    key = _tax_key(row)
    if key is None:
        return False
    entry = costs["stamp_duty"] if key == "stamp_duty" else costs["transaction_tax"]["by_suffix"][key]
    return entry.get("in_broker_cost_basis") is False


def default_fx(ccys, errs):
    """fx(ccy, 'YYYY-MM-DD') -> GBP per unit at that date's close, or None. One download per currency."""
    from common import fx_series
    ser = {}
    for c in sorted(set(ccys) - {BASE}):
        try:
            ser[c] = fx_series(c, BASE, period="5y").dropna()
        except Exception as ex:  # noqa: BLE001 - reported as a gap; the row stays blank and is retried
            errs.append(f"no FX history for {c}: {ex}")

    def fx(ccy, day):
        if ccy == BASE:
            return 1.0
        s = ser.get(ccy)
        if s is None:
            return None
        ix = s.index.tz_localize(None) if s.index.tz is not None else s.index
        s = s[ix <= pd.Timestamp(day)]
        return float(s.iloc[-1]) if len(s) else None
    return fx


def _gbp_columns(row, rate):
    row["fx_to_gbp"] = rate
    row["net_gbp"] = None if rate is None else round(row["net_amount"] * rate, 4)
    row["commission_gbp"] = None if rate is None else round(row["commission"] * rate, 4)
    row["realized_pnl_gbp"] = None if rate is None else round(row["realized_pnl"] * rate, 4)


def trade_rows(fills, fx, themes, seen_utc, costs=None):
    costs = load_config_json("costs.json") if costs is None else costs
    out = []
    for t in fills:
        for k in ("trade_id", "trade_time", "symbol", "side", "size", "net_amount", "currency"):
            if t.get(k) in (None, ""):
                raise StoreError(f"fill {t.get('trade_id')!r} has no {k}")
        size, net = float(t["size"]), abs(float(t["net_amount"]))
        st = t.get("sec_type") or ""
        row = {"trade_id": str(t["trade_id"]), "trade_time": t["trade_time"], "order_id": str(t.get("order_id") or ""),
               "symbol": t["symbol"], "company_name": t.get("company_name") or "",
               "yahoo": yahoo_of(t["symbol"], t["currency"], t.get("exchange"), st),
               "theme": theme_of(t["symbol"], st, themes),
               "sec_type": st, "side": t["side"], "size": size, "price": float(t.get("price") or 0),
               # LSE fills quote `price` in pence while net_amount is pounds: value comes from net_amount
               "unit_price": net / size if size else None, "currency": t["currency"], "net_amount": net,
               "commission": abs(float(t.get("commission") or 0)),
               "realized_pnl": float(t.get("realized_pnl") or 0), "exchange": t.get("exchange") or "",
               "order_type": t.get("order_type") or "", "first_seen_utc": seen_utc}
        row["transfer_tax"] = transfer_tax(row, costs)
        _gbp_columns(row, fx(t["currency"], t["trade_time"][:10]))
        out.append(row)
    return pd.DataFrame(out, columns=SCHEMAS["trades"]) if out else empty("trades")


def merge_trades(existing, fills, seen_utc, fx=None, themes=None, errs=None, costs=None):
    """Append the fills not stored yet. Stored rows never change, except a blank GBP conversion (filled
    when the rate becomes available), a blank transfer tax (a file written before the column) and the
    theme label."""
    errs = errs if errs is not None else []
    themes = theme_map() if themes is None else themes
    costs = load_config_json("costs.json") if costs is None else costs
    have, new = set(existing["trade_id"]), {}
    for t in fills:
        tid = str(t.get("trade_id") or "")
        if tid not in have:
            new.setdefault(tid, t)
    blank = existing["fx_to_gbp"].isna() if len(existing) else pd.Series(dtype=bool)
    ccys = {t["currency"] for t in new.values()} | set(existing.loc[blank, "currency"] if len(existing) else [])
    fx = fx or (default_fx(ccys, errs) if ccys - {BASE} else (lambda c, d: 1.0))
    df = existing.copy()
    for i in df.index[blank] if len(df) else []:
        row = df.loc[i].to_dict()
        _gbp_columns(row, fx(row["currency"], row["trade_time"][:10]))
        for c in ("fx_to_gbp", "net_gbp", "commission_gbp", "realized_pnl_gbp"):
            df.loc[i, c] = row[c]
    for i in df.index[df["transfer_tax"].isna()] if len(df) else []:
        df.loc[i, "transfer_tax"] = transfer_tax(df.loc[i].to_dict(), costs)
    df = concat("trades", df, trade_rows(new.values(), fx, themes, seen_utc, costs))
    if len(df):
        df["theme"] = [theme_of(s, st, themes) for s, st in zip(df["symbol"], df["sec_type"])]
        n = int(df["fx_to_gbp"].isna().sum())
        if n:
            errs.append(f"{n} fill(s) have no GBP conversion yet; they are left out of GBP totals until the next sync")
    return df, len(new)


# ---------------------------------------------------------------- NAV
def nav_rows(perf, utc):
    """Daily rows from a get_pa_performance_all_periods response: the longest window, weekend points
    dropped except a trailing one (kept as provisional), returns re-derived between the kept points."""
    acct = next(iter(perf["accounts"].values()))
    if acct.get("base_currency") != BASE:
        raise StoreError(f"performance is in {acct.get('base_currency')}, expected {BASE}")
    if perf.get("portfolio_measure") != "TWR":
        raise StoreError(f"performance measure is {perf.get('portfolio_measure')}, expected TWR")
    p = max(acct["periods"].values(), key=lambda x: len(x["dates"]))
    if not len(p["dates"]) == len(p["nav"]) == len(p["cps"]):
        raise StoreError("performance arrays differ in length (response cut short?)")
    pts = list(zip(p["dates"], p["nav"], p["cps"]))
    if p.get("start_nav"):
        pts.insert(0, (p["start_date"], p["start_nav"], 0.0))
    pts = [(dt.datetime.strptime(str(d), "%Y%m%d").date(), float(n), float(c)) for d, n, c in pts]
    pts = [x for i, x in enumerate(pts) if x[0].weekday() < 5 or i == len(pts) - 1]
    today, out, prev = dt.date.fromisoformat(utc[:10]), [], None
    for d, nav, cps in pts:
        ret = None if prev is None else (1 + cps) / (1 + prev[2]) - 1
        out.append({"date": d.isoformat(), "nav_gbp": nav, "ret": ret, "twr_index": None, "flow_gbp": None,
                    "provisional": int(d.weekday() > 4 or d >= today), "updated_utc": utc})
        prev = (d, nav, cps)
    return pd.DataFrame(out, columns=SCHEMAS["nav"])


def chain_nav(df):
    """Recompute the index and the inferred external flows from NAV and daily return."""
    df = df.sort_values("date", kind="stable").reset_index(drop=True)
    idx, flows, prev_nav, level = [], [], None, 1.0
    for nav, ret in zip(df["nav_gbp"], df["ret"]):
        known = ret is not None and ret == ret
        if known:
            level *= 1 + ret
        flow = nav - prev_nav * (1 + ret) if known and prev_nav is not None else 0.0
        flows.append(round(flow, 2) if abs(flow) >= FLOW_FLOOR_GBP else 0.0)
        idx.append(level)
        prev_nav = nav
    df["twr_index"], df["flow_gbp"] = idx, flows
    return df


def merge_nav(existing, perfs, errs=None):
    """perfs: [(response, captured_utc)]. The most recently captured pull wins on overlapping days."""
    errs = errs if errs is not None else []
    old = {r["date"]: r for r in existing.to_dict("records")}
    cur = dict(old)
    for perf, utc in sorted(perfs, key=lambda x: x[1]):
        rows = nav_rows(perf, utc).to_dict("records")
        first, last = rows[0]["date"], rows[-1]["date"]
        # a provisional weekend mark from an earlier run goes once later days exist
        for d in [d for d in cur if first <= d <= last and cur[d]["provisional"] and d not in {r["date"] for r in rows}]:
            del cur[d]
        if cur and first > max(cur):
            errs.append(f"NAV history has a gap: nothing between {max(cur)} and {first}")
        for r in rows:
            have = cur.get(r["date"])
            if have and str(have["updated_utc"]) > utc:
                continue
            if pd.isna(r["ret"]) and have is not None:      # first point of a pull has no return of its own
                r["ret"] = have["ret"]
            if have and abs(have["nav_gbp"] - r["nav_gbp"]) < 0.005 and have["provisional"] == r["provisional"]:
                continue                                   # unchanged: keep the stored row and its timestamp
            cur[r["date"]] = r
    df = pd.DataFrame(list(cur.values()), columns=SCHEMAS["nav"]) if cur else empty("nav")
    added = len(set(cur) - set(old))
    revised = sum(1 for d in set(cur) & set(old) if abs(cur[d]["nav_gbp"] - old[d]["nav_gbp"]) >= 0.005)
    settled = [d for d in set(cur) & set(old) if not old[d]["provisional"]
               and abs(cur[d]["nav_gbp"] - old[d]["nav_gbp"]) >= 1.0]
    if settled:
        errs.append(f"IBKR restated {len(settled)} settled NAV day(s), first {min(settled)}")
    return (chain_nav(df) if len(df) else df), added, revised


# ---------------------------------------------------------------- book
def build_book(summary, positions, balances, nav, taken_utc, fills=None):
    """portfolio_context.build() on today's captures: rows, clusters, policy readings, drawdown rung."""
    import portfolio_context as pc
    year = nav[nav["date"] >= taken_utc[:4]]
    peak = year.loc[year["nav_gbp"].idxmax()] if len(year) else None
    last = nav.iloc[-1] if len(nav) else None
    raw = {"as_of": taken_utc, "taken_utc": taken_utc, "source": "IBKR connector", "summary": summary,
           "positions": positions["positions"], "balances": balances["balances"],
           "performance_twr": {"cps": {}, "portfolio_measure": "TWR",
                               "nav_now": float(last["nav_gbp"]) if last is not None else summary["net_liquidation"],
                               "nav_peak_ytd": float(peak["nav_gbp"]) if peak is not None else summary["net_liquidation"],
                               "nav_peak_ytd_date": peak["date"].replace("-", "") if peak is not None else None}}
    buys, note = None, "no fills supplied"
    if fills:
        import policy as policy_mod
        buys, note = policy_mod.buy_orders_in_week(fills, taken_utc[:10])
    book = pc.build(raw, buy_orders_this_week=buys, buy_orders_note=note)
    book["as_of"] = taken_utc[:10]
    return book


def position_rows(book, taken_utc):
    day, fx, out = taken_utc[:10], book["fx_rates_to_gbp"], []
    for r in book["rows"]:
        out.append({"date": day, "symbol": r["ticker"], "yahoo": r["yahoo"], "theme": r["cluster"],
                    "asset_class": r["asset_class"], "currency": r["currency"], "qty": float(r["qty"]),
                    "price": r["price_local"], "avg_price": r["avg_price_local"], "value_gbp": r["gbp"],
                    "unrealized_gbp": round(r["unrealized_local"] * fx[r["currency"]], 2), "weight": r["weight"],
                    "taken_utc": taken_utc})
    out.append({"date": day, "symbol": "CASH", "yahoo": "", "theme": "cash", "asset_class": "cash",
                "currency": BASE, "qty": book["cash"], "price": 1.0, "avg_price": 1.0, "value_gbp": book["cash"],
                "unrealized_gbp": 0.0, "weight": round(book["cash"] / book["nav"], 6), "taken_utc": taken_utc})
    return pd.DataFrame(out, columns=SCHEMAS["positions"])


# ---------------------------------------------------------------- benchmarks
def build_benchmarks(dates, errs=None, price_fn=None, sonia_fn=None):
    """GBP total-return levels on the NAV calendar (100 at the first date), and SONIA in percent."""
    errs = errs if errs is not None else []
    from common import to_base_prices, yf_history

    def default_price(tk):
        return to_base_prices(yf_history(tk, "5y")["Close"].dropna(), tk, BASE, period="5y")

    def default_sonia(start):
        from boe_data import series
        return series(["IUDSOIA"], start=start)["IUDSOIA"].dropna()

    ix = pd.DatetimeIndex(pd.to_datetime(list(dates)))
    out = pd.DataFrame(index=ix)

    def on_calendar(s):
        s = pd.Series(s).astype(float)
        six = pd.DatetimeIndex(s.index)
        s.index = (six.tz_localize(None) if six.tz is not None else six).normalize()
        s = s[~s.index.duplicated(keep="last")].sort_index()
        return s.reindex(s.index.union(ix)).ffill().reindex(ix)

    got = {}
    for col, tk in (("spy_gbp", "SPY"), ("vwrp", "VWRP.L"), ("qqq_gbp", "QQQ"), ("_bond", "IGLT.L")):
        try:
            s = on_calendar((price_fn or default_price)(tk))
            if s.isna().any():
                raise ValueError("no price at the start of the NAV history")
            got[col] = s / s.iloc[0] * 100
        except Exception as ex:  # noqa: BLE001 - one missing benchmark must not lose the others
            errs.append(f"benchmark {tk}: {ex}")
    for col in ("spy_gbp", "vwrp", "qqq_gbp"):
        out[col] = got.get(col)
    if "vwrp" in got and "_bond" in got:
        r = 0.6 * got["vwrp"].pct_change() + 0.4 * got["_bond"].pct_change()
        out["mix_60_40"] = (1 + r.fillna(0)).cumprod() * 100
    else:
        out["mix_60_40"] = None
    try:
        start = (ix[0] - pd.Timedelta(days=15)).strftime("%Y-%m-%d")
        out["sonia_pct"] = on_calendar((sonia_fn or default_sonia)(start))
    except Exception as ex:  # noqa: BLE001
        errs.append(f"SONIA: {ex}")
        out["sonia_pct"] = None
    out.insert(0, "date", ix.strftime("%Y-%m-%d"))
    for c in NUMERIC["benchmarks"]:
        out[c] = pd.to_numeric(out[c], errors="coerce").round(6)
    return out.reset_index(drop=True)[SCHEMAS["benchmarks"]]


# ---------------------------------------------------------------- sync
def sync(caps, data_dir=None, ref="origin/main", fx=None, themes=None, bench_fn=build_benchmarks, now=None):
    """Merge captures into the store. Returns a report dict; `book` is set when a full book was captured."""
    now, warn = now or _now(), []
    cur = {n: read(n, data_dir) for n in SCHEMAS}
    other = {n: (read_ref(n, ref) if ref else empty(n)) for n in SCHEMAS}
    by = {}
    for c in sorted(caps, key=lambda c: c["utc"]):
        by.setdefault(c["kind"], []).append(c)

    # trades
    have = union("trades", cur["trades"], other["trades"])
    log = union("sync_log", cur["sync_log"], other["sync_log"])
    fills, windows = [], []
    for c in by.get("trades", []):
        fills += c["data"]["trades"]
        if "period" in c["input"]:
            windows.append(period_window(c["input"]["period"], dt.date.fromisoformat(c["utc"][:10])))
        elif c["data"]["trades"]:
            t = [x["trade_time"][:10] for x in c["data"]["trades"]]
            windows.append((dt.date.fromisoformat(min(t)), dt.date.fromisoformat(max(t))))
    first_load = not len(have)
    trades, added = merge_trades(have, fills, now, fx=fx, themes=themes, errs=warn)
    reach = covered_to(log)
    for a, b in sorted(windows):
        if reach and a > reach + dt.timedelta(days=1):
            warn.append(f"trades between {reach} and {a} were not pulled: any fills in that gap are missing")
            if reach + dt.timedelta(days=1) >= _qstart(dt.date.fromisoformat(now[:10]), 4):
                break       # IBKR can still supply the gap: leave the date where it is, so `need` asks for it
        reach = max(reach, b) if reach else b
    new_ids = set(trades["trade_id"]) - set(have["trade_id"])

    # NAV
    nav = union("nav", concat("nav", cur["nav"], other["nav"]).sort_values("updated_utc", ascending=False, kind="stable"))
    nav, nav_added, nav_revised = merge_nav(nav, [(c["data"], c["utc"]) for c in by.get("performance", [])], warn)

    # book
    book, pos = None, union("positions", cur["positions"], other["positions"])
    last = {k: by[k][-1] for k in ("summary", "positions", "balances") if k in by}
    if len(last) == 3:
        taken = last["positions"]["utc"]
        book = build_book(last["summary"]["data"], last["positions"]["data"], last["balances"]["data"], nav, taken, fills)
        rows = position_rows(book, taken)
        pos = concat("positions", pos[pos["date"] != taken[:10]], rows)
        gap = rows["value_gbp"].sum() / book["nav"] - 1
        if abs(gap) > 0.005:
            warn.append(f"holdings plus cash differ from NAV by {100 * gap:.2f}%")
        if len(nav) and abs(nav.iloc[-1]["nav_gbp"] / book["nav"] - 1) > 0.005:
            warn.append(f"latest daily NAV differs from the account summary by "
                        f"{100 * (nav.iloc[-1]['nav_gbp'] / book['nav'] - 1):.2f}%")
    elif last:
        warn.append("holdings not updated: positions, balances and summary are all needed, got " + ", ".join(sorted(last)))

    bench = cur["benchmarks"]
    if len(nav) and bench_fn:
        fresh = bench_fn(nav["date"], warn)
        for c in NUMERIC["benchmarks"]:
            if fresh[c].isna().all() and len(bench) and bench[c].notna().any():
                fresh[c] = fresh["date"].map(bench.set_index("date")[c]).ffill()
                warn.append(f"{c}: kept the previous run's values")
        bench = fresh

    entry = {"run_utc": now, "trades_covered_to": reach.isoformat() if reach else "", "trades_added": added,
             "trades_total": len(trades), "nav_days_added": nav_added, "nav_days_revised": nav_revised,
             "nav_last_date": nav.iloc[-1]["date"] if len(nav) else "",
             "nav_last_gbp": nav.iloc[-1]["nav_gbp"] if len(nav) else None,
             "positions_date": pos["date"].max() if len(pos) else "", "warnings": " | ".join(warn)}
    prev = log.iloc[-1].to_dict() if len(log) else None
    log = concat("sync_log", log, pd.DataFrame([entry], columns=SCHEMAS["sync_log"]))
    for name, df in (("trades", trades), ("nav", nav), ("positions", pos), ("benchmarks", bench),
                     ("stats_history", union("stats_history", cur["stats_history"], other["stats_history"])),
                     ("sync_log", log)):
        write(name, df, data_dir)
    return {"entry": entry, "previous": prev, "first_load": first_load, "warnings": warn, "book": book,
            "new_trades": trades[trades["trade_id"].isin(new_ids)].copy()}


def add_trades(paths, data_dir=None, ref="origin/main", **kw):
    """Add the fills in a committee run's trade_history.json to the history; nothing else is refreshed.
    Writes nothing when every fill is already stored, so a run without new trades leaves no diff."""
    if not os.path.isfile(path_of("trades", data_dir)):
        return {"status": "skipped", "note": "no portfolio_data/trades.csv in this checkout"}
    caps = [c for c in load_files(paths) if c["kind"] == "trades"]
    known = set(union("trades", read("trades", data_dir), read_ref("trades", ref) if ref else empty("trades"))["trade_id"])
    if not {str(t.get("trade_id")) for c in caps for t in c["data"]["trades"]} - known:
        return {"status": "ok", "new_fills": 0}
    rep = sync(caps, data_dir=data_dir, ref=ref, bench_fn=None, **kw)
    return {"status": "ok", "new_fills": rep["entry"]["trades_added"], "fills_total": rep["entry"]["trades_total"],
            "warnings": rep["warnings"], "note": "portfolio_data/ changed: commit it with this run"}


# ---------------------------------------------------------------- check / sql
def check(data_dir=None):
    """Structural checks over the stored files. Returns a list of problems (empty = fine)."""
    bad, df = [], {}
    for n in SCHEMAS:
        try:
            df[n] = read(n, data_dir)
            dup = int(df[n].duplicated(KEYS[n]).sum())
            if dup:
                bad.append(f"{n}.csv: {dup} duplicate key(s)")
        except StoreError as ex:
            bad.append(str(ex))
    t = df.get("trades")
    if t is not None and len(t):
        odd = ~t["side"].isin(["BUY", "SELL"])
        if odd.any():
            bad.append(f"trades.csv: {int(odd.sum())} row(s) with side other than BUY or SELL")
        if (t["size"] < 0).any():       # zero is legitimate: IBKR books FX rounding residuals as size 0
            bad.append("trades.csv: negative size")
    nav = df.get("nav")
    if nav is not None and len(nav):
        if not nav["date"].is_monotonic_increasing:
            bad.append("nav.csv: dates out of order")
        re = chain_nav(nav)
        if (re["twr_index"] - nav["twr_index"]).abs().max() > 1e-6:
            bad.append("nav.csv: twr_index does not match the chained daily returns")
        if (nav["nav_gbp"] <= 0).any():
            bad.append("nav.csv: non-positive NAV")
        holes = int(nav["ret"].isna().iloc[1:].sum())
        if holes:
            bad.append(f"nav.csv: {holes} day(s) after the first have no return")
    return bad


def query(sql, data_dir=None):
    """Run one SELECT over an in-memory SQLite copy of the CSVs (the files are never touched)."""
    import sqlite3
    if not sql.strip().lower().startswith(("select", "with")):
        raise StoreError("only a SELECT (or WITH ... SELECT) statement is accepted")
    con = sqlite3.connect(":memory:")
    try:
        for n in SCHEMAS:
            read(n, data_dir).to_sql(n, con, index=False)
        con.execute("PRAGMA query_only = ON")
        cur = con.execute(sql)
        return [c[0] for c in cur.description], cur.fetchall()
    finally:
        con.close()
