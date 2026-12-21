"""Offline tests for tools/policy.py, the `policy` block of tools/portfolio_context.py, and the policy-driven
CLI defaults of tools/fill_tags.py and tools/holdings_review.py.

Fixtures are built in code with invented tickers and small numbers; no network, no broker. Expected values are
hand-computed in the comments. Run: python tests/test_policy.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import policy as pol  # noqa: E402
import portfolio_context as pc  # noqa: E402

FAILURES = []
N_CHECKS = [0]


def check(name, ok, detail=""):
    N_CHECKS[0] += 1
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def synth(limit=20.0, froms=(0, 10, 15, 20), max_lines=30, min_pct=1.0, max_tix=3, target=2):
    return {"rules": {
        "max_drawdown": {"limit_pct": limit, "decided_by": "DEC-X", "review_by": "2027-01-01"},
        "drawdown_ladder": {"rungs": [{"rung": i, "name": f"r{i}", "from_pct": float(f), "requires": f"req{i}"}
                                      for i, f in enumerate(froms)], "status": "proposed"},
        "max_lines": {"value": max_lines, "decided_by": "DEC-X", "review_by": "2027-01-01"},
        "min_position_pct_nav": {"value": min_pct, "decided_by": "DEC-X", "review_by": "2027-01-01"},
        "new_buy_tickets_per_week": {"target": target, "max": max_tix, "decided_by": "DEC-X",
                                     "review_by": "2027-01-01"},
    }}


# ------------------------------------------------------------------ 1. the real file
def test_real_file():
    p = pol.load_policy()
    check("real policy: check_policy is clean", pol.check_policy(p) == [], str(pol.check_policy(p)))
    rules = p["rules"]
    missing = [n for n, r in rules.items()
               if not pol.is_proposed(r) and not (r.get("decided_by") and r.get("review_by"))]
    check("real policy: every non-proposed rule has decided_by and review_by", not missing, str(missing))
    froms = [r["from_pct"] for r in rules["drawdown_ladder"]["rungs"]]
    check("real policy: rungs rise strictly", all(b > a for a, b in zip(froms, froms[1:])), str(froms))
    check("real policy: last rung starts at the drawdown limit", froms[-1] == rules["max_drawdown"]["limit_pct"])
    check("real policy: sha is 12 hex chars", bool(re.fullmatch(r"[0-9a-f]{12}", p["sha"])), p["sha"])


# ------------------------------------------------------------------ 2. check_policy on synthetic policies
def test_check_policy():
    check("check: clean synthetic policy", pol.check_policy(synth()) == [], str(pol.check_policy(synth())))
    s = synth()
    del s["rules"]["max_lines"]["decided_by"]
    e = pol.check_policy(s)
    check("check: decided rule with no decided_by", e == ["max_lines: no decided_by"], str(e))
    s = synth()
    del s["rules"]["max_lines"]["review_by"]
    e = pol.check_policy(s)
    check("check: decided rule with no review_by", e == ["max_lines: no review_by"], str(e))
    e = pol.check_policy(synth(froms=(0, 15, 10, 20)))
    check("check: rungs out of order", any("rise strictly" in x for x in e), str(e))
    e = pol.check_policy(synth(froms=(0, 10, 15, 18)))
    check("check: last rung not at the limit", any("last rung" in x for x in e), str(e))
    s = synth()
    s["rules"]["extra"] = {"status": "proposed", "decided_by": None}
    check("check: a proposed rule with no decided_by is allowed", pol.check_policy(s) == [])


# ------------------------------------------------------------------ 3. drawdown_reading
def test_drawdown():
    p = synth()
    d = pol.drawdown_reading(p, -0.0999)      # 9.99% deep: below rung 1 (10)
    check("dd -9.99%: rung 0 PASS", d["rung"] == 0 and d["gate"] == "PASS" and d["depth_pct"] == 9.99, str(d))
    d = pol.drawdown_reading(p, -0.10)        # 10.00 -> rung 1
    check("dd -10%: rung 1", d["rung"] == 1 and d["gate"] == "PASS", str(d))
    d = pol.drawdown_reading(p, -0.15)        # 15.00 -> rung 2
    check("dd -15%: rung 2", d["rung"] == 2 and d["requires"] == "req2", str(d))
    d = pol.drawdown_reading(p, -0.1999)      # 19.99 -> rung 2, headroom 20 - 19.99 = 0.01
    check("dd -19.99%: rung 2 PASS, headroom 0.01",
          d["rung"] == 2 and d["gate"] == "PASS" and d["headroom_pp"] == 0.01, str(d))
    d = pol.drawdown_reading(p, -0.20)        # 20.00 -> limit rung, BREACH
    check("dd -20%: rung 3 BREACH", d["rung"] == 3 and d["gate"] == "BREACH", str(d))
    d = pol.drawdown_reading(p, -0.31)
    check("dd -31%: rung 3 BREACH", d["rung"] == 3 and d["gate"] == "BREACH" and d["depth_pct"] == 31.0, str(d))
    d = pol.drawdown_reading(p, 0.02)         # above peak -> depth 0
    check("dd +2%: depth 0, rung 0", d["depth_pct"] == 0.0 and d["rung"] == 0, str(d))
    d = pol.drawdown_reading(p, None)
    check("dd None: UNKNOWN", d["gate"] == "UNKNOWN" and d["rung"] is None, str(d))


# ------------------------------------------------------------------ 4. book_readings
def test_book():
    p = synth()
    rows = [{"ticker": "A", "gbp": 50.0}, {"ticker": "Z", "gbp": 0.0}, {"ticker": "B", "gbp": 0.0}]
    r = pol.book_readings(rows, 100.0, p)
    check("book: zero-value rows are not lines", r["lines"]["value"] == 1, str(r["lines"]))
    rows = [{"ticker": f"T{i}", "gbp": 10.0} for i in range(30)]
    r = pol.book_readings(rows, 1000.0, p)
    check("book: exactly 30 lines passes (headroom 0)", r["lines"]["gate"] == "PASS" and r["lines"]["headroom"] == 0)
    r = pol.book_readings(rows + [{"ticker": "T30", "gbp": 10.0}], 1000.0, p)
    check("book: 31 lines breaches (headroom -1)", r["lines"]["gate"] == "BREACH" and r["lines"]["headroom"] == -1)
    # NAV 1000: 9.9 -> 0.99% (sub-min), 10.0 -> 1.00% (not), 5.0 -> 0.50% (sub-min, lighter)
    rows = [{"ticker": "P", "gbp": 9.9}, {"ticker": "Q", "gbp": 10.0}, {"ticker": "R", "gbp": 5.0},
            {"ticker": "S", "gbp": 500.0}]
    r = pol.book_readings(rows, 1000.0, p)["sub_minimum"]
    names = [x["ticker"] for x in r["names"]]
    check("book: 0.99% is sub-minimum, 1.00% is not; sorted by weight ascending",
          names == ["R", "P"] and r["count"] == 2 and r["gate"] == "BREACH", str(r))
    check("book: sub-minimum weights", [x["weight_pct"] for x in r["names"]] == [0.5, 0.99], str(r["names"]))
    r = pol.book_readings(rows, None, p)["sub_minimum"]
    check("book: no NAV -> UNKNOWN", r["gate"] == "UNKNOWN" and r["count"] == 0, str(r))


# ------------------------------------------------------------------ 5. buy_ticket_reading
def test_tickets():
    p = synth()
    r = pol.buy_ticket_reading(2, p)
    check("tickets 2: PASS, not over target", r["gate"] == "PASS" and r["over_target"] is False, str(r))
    r = pol.buy_ticket_reading(3, p)
    check("tickets 3: PASS, over target", r["gate"] == "PASS" and r["over_target"] is True, str(r))
    r = pol.buy_ticket_reading(4, p)
    check("tickets 4: BREACH", r["gate"] == "BREACH", str(r))
    r = pol.buy_ticket_reading(None, p)
    check("tickets None: UNKNOWN", r["gate"] == "UNKNOWN" and r["value"] is None, str(r))


# ------------------------------------------------------------------ 6. buy_orders_in_week
def fill(oid, side, day, sec="STK", sym="AAA"):
    return {"trade_id": f"{oid}{day}{side}", "sec_type": sec, "side": side, "order_id": oid,
            "trade_time": f"{day}T10:00:00Z", "symbol": sym}


def test_week():
    # ISO week 2026-W46 = Mon 2026-11-09 .. Sun 2026-11-15. Day asked: Wed 2026-11-11.
    day = "2026-11-11"
    fills = [fill("o1", "BUY", "2026-11-10"), fill("o1", "BUY", "2026-11-11"), fill("o1", "BUY", "2026-11-12"),
             fill("o2", "BUY", "2026-11-12", sym="BBB")]
    n, note = pol.buy_orders_in_week(fills, day)
    check("week: a multi-fill order counts once (o1 + o2 = 2)", (n, note) == (2, None), str((n, note)))
    fills = fills + [fill("o3", "SELL", "2026-11-12"), fill("o4", "BUY", "2026-11-12", sec="CASH"),
                     fill("o5", "BUY", "2026-11-12", sec="BOND")]
    check("week: SELL, CASH and BOND are ignored", pol.buy_orders_in_week(fills, day) == (2, None))
    sun = [fill("a", "BUY", "2026-11-15"), fill("b", "BUY", "2026-11-16")]   # Sunday in week, Monday out
    check("week: Sunday belongs to the week, next Monday does not",
          pol.buy_orders_in_week(sun, day) == (1, None))
    # an order whose fills straddle the week boundary is dated by its earliest fill: 2026-11-08 (prior week)
    st = [fill("c", "BUY", "2026-11-08"), fill("c", "BUY", "2026-11-10")]
    check("week: an order is dated by its earliest fill", pol.buy_orders_in_week(st, day) == (0, None))
    nofill = [{"sec_type": "STK", "side": "BUY", "trade_time": f"2026-11-1{i}T10:00:00Z", "symbol": "A"}
              for i in (0, 1)]
    check("week: fills with no order_id are one order each", pol.buy_orders_in_week(nofill, day) == (2, None))
    old = [fill("x", "BUY", "2026-11-06")]      # ends Friday before the Monday 11-09
    n, note = pol.buy_orders_in_week(old, day)
    check("week: fills ending before the week -> (None, reason)", n is None and bool(note), str(note))
    n, note = pol.buy_orders_in_week([], day)
    check("week: empty -> (None, reason)", n is None and bool(note), str(note))
    n, note = pol.buy_orders_in_week(None, day)
    check("week: None -> (None, reason)", n is None and bool(note), str(note))
    sell_only = [fill("s", "SELL", "2026-11-12")]     # covers the week, no buys
    check("week: covered week with no buys -> (0, None)", pol.buy_orders_in_week(sell_only, day) == (0, None))
    check("week: any fill kind extends the coverage (a CASH fill on Tue covers the week)",
          pol.buy_orders_in_week([fill("f", "BUY", "2026-11-10", sec="CASH")], day) == (0, None))


# ------------------------------------------------------------------ 7/8. portfolio_context.build
NAV = 100000.0
# FX to GBP: USD 0.5. Lines: AAA 50000 gbp (50%), BBB 60000 USD -> 30000 gbp (30%), EEE 9500 (9.5%), DDD 500
# (0.5%, below the 1% minimum); cash 10000 (10%). Sum = 100000.
# Peak NAV 123456, now 100000 -> 100000/123456 - 1 = -0.189995 -> round 4 -> -0.19 -> depth 19.0, headroom 1.0,
# rung 2 (from 15). Issuer currency of BBB is its trading currency (USD, not in the taxonomy): non-base share
# = 30000 / 100000 = 30.00%.
def raw_book(peak=123456.0):
    fxr = {"GBP": 1.0, "USD": 0.5}
    return {
        "as_of": "2026-11-11",
        "summary": {"net_liquidation": NAV, "total_cash_value": 10000.0, "currency": "GBP",
                    "gross_position_value": 0.0, "leverage": 0.0, "initial_margin": 0.0},
        "balances": [{"currency": c, "exchange_rate": r, "net_liquidation_value": 0.0} for c, r in fxr.items()]
        + [{"currency": "BASE", "exchange_rate": 1.0, "net_liquidation_value": NAV}],
        "positions": [{"contract_description": d, "currency": c, "market_value": mv, "average_price": 10.0,
                       "position": 1, "market_price": 10.0, "unrealized_pnl": 0.0}
                      for d, c, mv in [("AAA", "GBP", 50000.0), ("BBB", "USD", 60000.0),
                                       ("EEE", "GBP", 9500.0), ("DDD", "GBP", 500.0)]],
        "performance_twr": {"cps": {}, "nav_peak_ytd": peak, "nav_peak_ytd_date": "2026-10-01", "nav_now": NAV},
    }


def test_context():
    ctx = pc.build(raw_book())
    p = ctx.get("policy", {})
    rd = p.get("readings", {})
    check("ctx: policy block header", p.get("file") == "config/policy.json" and p.get("advisory") is True
          and bool(re.fullmatch(r"[0-9a-f]{12}", str(p.get("sha")))), str({k: p.get(k) for k in ("file", "sha")}))
    check("ctx: five readings", sorted(rd) == ["buy_tickets_week", "drawdown", "fx", "lines", "sub_minimum"],
          str(sorted(rd)))
    check("ctx: lines 4 of max 30 PASS", rd["lines"]["value"] == 4 and rd["lines"]["gate"] == "PASS"
          and rd["lines"]["headroom"] == 26, str(rd["lines"]))
    check("ctx: sub-minimum is DDD at 0.5%", rd["sub_minimum"]["names"] == [{"ticker": "DDD", "weight_pct": 0.5}]
          and rd["sub_minimum"]["gate"] == "BREACH", str(rd["sub_minimum"]))
    check("ctx: drawdown 19.0% rung 2 PASS, headroom 1.0",
          rd["drawdown"]["depth_pct"] == 19.0 and rd["drawdown"]["rung"] == 2
          and rd["drawdown"]["gate"] == "PASS" and rd["drawdown"]["headroom_pp"] == 1.0, str(rd["drawdown"]))
    check("ctx: fx non-base share 30.00% under the unhedged stance",
          rd["fx"] == {"stance": "unhedged", "non_base_pct_nav": 30.0}, str(rd["fx"]))
    check("ctx: buy tickets UNKNOWN by default", rd["buy_tickets_week"]["gate"] == "UNKNOWN"
          and rd["buy_tickets_week"]["note"] is None, str(rd["buy_tickets_week"]))
    dr = ctx["drawdown_rung"]
    check("ctx: drawdown_rung matches the reading", dr["rung"] == 2 and dr["name"] == rd["drawdown"]["rung_name"]
          and dr["requires"] == rd["drawdown"]["requires"] and dr["depth_pct"] == 19.0
          and dr["status"] == rd["drawdown"]["ladder_status"], str(dr))
    check("ctx: header fields from the policy", p["objective"] == "long-term growth" and p["benchmark"] == "SPY"
          and p["fx_stance"] == "unhedged")

    c4 = pc.build(raw_book(), buy_orders_this_week=4, buy_orders_note="n")
    t = c4["policy"]["readings"]["buy_tickets_week"]
    check("ctx: 4 buy orders -> BREACH, note carried", t["gate"] == "BREACH" and t["value"] == 4
          and t["note"] == "n", str(t))
    c2 = pc.build(raw_book(), None, None, None, 2, None)
    check("ctx: positional use of the first three params and 2 orders -> PASS",
          c2["policy"]["readings"]["buy_tickets_week"]["gate"] == "PASS")

    broken = pc.build(raw_book(), policy={"rules": {"max_lines": {"value": "x"}}})
    check("ctx: a broken policy still builds the snapshot",
          "error" in broken["policy"] and broken["drawdown_rung"] is None and broken["n_positions"] == 4,
          str(broken["policy"]))
    orig = pc.policy_mod.load_policy

    def boom(path=None):
        raise OSError("no file")
    pc.policy_mod.load_policy = boom
    try:
        b2 = pc.build(raw_book())
    finally:
        pc.policy_mod.load_policy = orig
    check("ctx: a loader that raises -> policy.error", b2["policy"].get("error", "").startswith("OSError")
          and b2["drawdown_rung"] is None, str(b2["policy"]))

    keys = ("as_of", "nav", "cash", "drawdown", "clusters", "taxonomy", "classification", "cash_rule",
            "ai_cluster_rule", "gold_sleeve_rule", "memory_basket_rule", "fx_exposure_gbp", "execution_scorecard",
            "rows", "reconciliation", "performance_twr", "cluster_caps")
    check("ctx: pre-existing keys still present", all(k in ctx for k in keys),
          str([k for k in keys if k not in ctx]))
    check("ctx: policy keys sit after classification",
          list(ctx).index("policy") == list(ctx).index("classification") + 1)

    # 8. privacy: no gbp key, none of the fixture's distinctive amounts
    text = json.dumps({"policy": ctx["policy"], "drawdown_rung": ctx["drawdown_rung"]})
    banned = ("gbp", "123456", "100000", "50000", "60000", "30000", "9500.0", "10000")
    hit = [b for b in banned if b in text.lower()]
    check("privacy: no gbp key and no fixture amounts in the policy block", not hit, str(hit))


# ------------------------------------------------------------------ 9. CLI defaults
def run_cli(script, args):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", script)] + args,
                       capture_output=True, text=True, env=env, encoding="utf-8")
    try:
        return r, json.loads(r.stdout)
    except ValueError:
        return r, None


DEC_TEXT = "\n".join([
    "### DEC-20261110-000001 — 2026-11-10 — test call (thesis)", "- Ticker(s): AAA", "- Ref-price: 100 USD",
    "- Stance: HOLD", "- Review-by: 2027-02-01", "- Horizon-days: 365", "- Benchmark: VWRP.L", "- P-thesis: 0.55",
    "- Run-mode: simulated", "- Decision:", "  - **Call:** test", "- Rationale:", "  - test", "- Context: test",
    "- Kill / invalidation: <what would make this call wrong>", "- Outcome: open", "- Link: theses/x/THESIS.md", ""])


def test_cli():
    with tempfile.TemporaryDirectory() as td:
        ddir = os.path.join(td, "decisions")
        os.makedirs(ddir)
        with open(os.path.join(ddir, "DEC-20261110-000001.md"), "w", encoding="utf-8") as f:
            f.write(DEC_TEXT)
        none_log = os.path.join(td, "none.md")
        tp = os.path.join(td, "trades.json")
        with open(tp, "w", encoding="utf-8") as f:
            json.dump({"trades": [{"trade_id": "1", "symbol": "AAA", "company_name": "x", "sec_type": "STK",
                                   "currency": "USD", "side": "BUY", "size": 1.0, "price": 10.0,
                                   "net_amount": 10.0, "realized_pnl": 0.0, "commission": 0.0,
                                   "order_id": "o1", "trade_time": "2026-11-11T10:00:00Z", "exchange": "X"}]}, f)
        base = ["--trades", tp, "--decisions", ddir, "--log", none_log]
        r, out = run_cli("fill_tags.py", base)
        ok = out is not None and r.returncode == 0
        check("fill_tags cli: exit 0 and JSON, no flags", ok, r.stderr[-200:])
        if ok:
            check("fill_tags cli: defaults come from the policy",
                  out["policy"]["rebuy_days_from"] == "policy" and out["policy"]["buys_per_week_limit_from"] == "policy"
                  and out["rebuy_days"] == 7 and out["orders_per_week"]["summary"]["limit"] == 3
                  and bool(re.fullmatch(r"[0-9a-f]{12}", str(out["policy"]["sha"]))), str(out["policy"]))
        r, out = run_cli("fill_tags.py", base + ["--rebuy-days", "30", "--buys-per-week-limit", "5"])
        ok = out is not None and r.returncode == 0
        check("fill_tags cli: flags win", ok and out["policy"]["rebuy_days_from"] == "flag"
              and out["policy"]["buys_per_week_limit_from"] == "flag" and out["rebuy_days"] == 30
              and out["orders_per_week"]["summary"]["limit"] == 5, r.stderr[-200:])

        # holdings_review: a one-line book, no --min-weight-pct
        bp = os.path.join(td, "portfolio_context.json")
        with open(bp, "w", encoding="utf-8") as f:
            json.dump({"as_of": "2026-11-12", "nav": 1000.0, "cash_pct": 0.05, "rows": [
                {"ticker": "AAA", "yahoo": "AAA", "currency": "USD", "qty": 1.0, "price_local": 10.0,
                 "gbp": 500.0, "weight": 0.5, "cluster": "ai", "asset_class": "equity"}]}, f)
        hb = ["--book", bp, "--decisions", ddir, "--log", none_log]
        r, out = run_cli("holdings_review.py", hb)
        ok = out is not None and r.returncode == 0
        check("holdings_review cli: minimum weight from the policy (1.0)",
              ok and out["inputs"]["min_weight_pct_from"] == "policy" and out["inputs"]["min_weight_pct"] == 1.0,
              r.stderr[-200:])
        r, out = run_cli("holdings_review.py", hb + ["--min-weight-pct", "2.5"])
        check("holdings_review cli: flag wins",
              out is not None and out["inputs"]["min_weight_pct_from"] == "flag"
              and out["inputs"]["min_weight_pct"] == 2.5, r.stderr[-200:])


if __name__ == "__main__":
    for fn in (test_real_file, test_check_policy, test_drawdown, test_book, test_tickets, test_week,
               test_context, test_cli):
        fn()
    print(f"\n{N_CHECKS[0]} checks, {len(FAILURES)} failure(s)" if FAILURES else f"\nall ok ({N_CHECKS[0]} checks)")
    sys.exit(1 if FAILURES else 0)
