"""The owner's investment policy (config/policy.json) and the pure readings against it.

One file holds the rules: objective, benchmark, maximum drawdown and its ladder, maximum number of
lines, minimum position size, new buy tickets a week, the cooling-off period before re-buying a name
sold at a loss, and the FX stance. Each rule names the decision that set it in `decided_by`. A rule
with `status: proposed` has not been decided by the owner: it is reported and never enforced.

Everything here is offline and pure. Readings carry counts, percentages, tickers and gate words only,
never quantities, prices or amounts. Nothing here proposes a trade.

CLI:
  python tools/policy.py show            -> the rules, with file sha
  python tools/policy.py check           -> every decided rule has a decided_by and a review_by
"""
import argparse
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard  # noqa: E402

POLICY_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "policy.json")
FILE_LABEL = "config/policy.json"


def load_policy(path=None):
    """Parsed config/policy.json plus `sha` (first 12 hex of its sha256), so a reading can say exactly
    which rules it was computed against."""
    with open(path or POLICY_PATH, "rb") as fh:
        blob = fh.read()
    pol = json.loads(blob.decode("utf-8"))
    pol["sha"] = hashlib.sha256(blob).hexdigest()[:12]
    return pol


def rule(policy, name):
    """The named rule dict, or {} when the file does not carry it."""
    return dict((policy.get("rules") or {}).get(name) or {})


def is_proposed(r):
    return (r.get("status") or "").lower() == "proposed"


def check_policy(policy):
    """Problems as plain strings: a decided rule with no `decided_by` or `review_by`, a ladder whose
    rungs are not in rising order, or a ladder that does not end at the drawdown limit."""
    errs = []
    rules = policy.get("rules") or {}
    for name, r in sorted(rules.items()):
        if is_proposed(r):
            continue
        if not r.get("decided_by"):
            errs.append(f"{name}: no decided_by")
        if not r.get("review_by"):
            errs.append(f"{name}: no review_by")
    rungs = (rules.get("drawdown_ladder") or {}).get("rungs") or []
    froms = [float(x.get("from_pct", 0.0)) for x in rungs]
    if froms != sorted(froms) or len(set(froms)) != len(froms):
        errs.append("drawdown_ladder: rungs must rise strictly by from_pct")
    limit = (rules.get("max_drawdown") or {}).get("limit_pct")
    if rungs and limit is not None and abs(froms[-1] - float(limit)) > 1e-9:
        errs.append("drawdown_ladder: the last rung must start at max_drawdown.limit_pct")
    return errs


def drawdown_reading(policy, drawdown_pct):
    """Reading for a drawdown given as a fraction of the peak (the snapshot's `drawdown.pct`: -0.12 is
    12% below the peak; a positive number is read as zero depth). `gate` is BREACH at or beyond the
    limit. The rung is the highest whose `from_pct` the depth has reached."""
    limit = rule(policy, "max_drawdown").get("limit_pct")
    ladder = rule(policy, "drawdown_ladder")
    if drawdown_pct is None:
        return {"depth_pct": None, "limit_pct": limit, "gate": "UNKNOWN", "rung": None, "rung_name": None,
                "requires": None, "ladder_status": ladder.get("status") or "decided"}
    depth = max(0.0, -float(drawdown_pct)) * 100.0
    hit = None
    for r in ladder.get("rungs") or []:
        if depth >= float(r.get("from_pct", 0.0)) - 1e-9:
            hit = r
    return {
        "depth_pct": round(depth, 2), "limit_pct": limit,
        "gate": "UNKNOWN" if limit is None else ("BREACH" if depth >= float(limit) - 1e-9 else "PASS"),
        "headroom_pp": round(float(limit) - depth, 2) if limit is not None else None,
        "rung": hit.get("rung") if hit else None, "rung_name": hit.get("name") if hit else None,
        "requires": hit.get("requires") if hit else None,
        "ladder_status": ladder.get("status") or "decided",
    }


def book_readings(rows, nav, policy):
    """Line-count and minimum-size readings for a book. `rows` = [{ticker, gbp}]; rows with no
    positive value are not lines. Weights are shares of NAV in percent."""
    held = [r for r in rows if float(r.get("gbp") or 0.0) > 0]
    max_lines = rule(policy, "max_lines").get("value")
    min_pct = rule(policy, "min_position_pct_nav").get("value")
    n = len(held)
    lines = {"value": n, "max": max_lines,
             "gate": "UNKNOWN" if max_lines is None else ("PASS" if n <= max_lines else "BREACH"),
             "headroom": (max_lines - n) if max_lines is not None else None}
    small = []
    if min_pct is not None and nav:
        small = sorted(((r["ticker"], 100.0 * float(r["gbp"]) / nav) for r in held
                        if 100.0 * float(r["gbp"]) / nav < float(min_pct) - 1e-9), key=lambda x: x[1])
    sub = {"min_pct_nav": min_pct, "count": len(small),
           "names": [{"ticker": t, "weight_pct": round(w, 2)} for t, w in small],
           "gate": "UNKNOWN" if min_pct is None or not nav else ("PASS" if not small else "BREACH")}
    return {"lines": lines, "sub_minimum": sub}


def buy_ticket_reading(n_buy_orders, policy):
    """Reading for the number of buy orders in one week. None (no fills supplied) reads UNKNOWN.
    A week at or under `max` passes; `over_target` says it is above the lower figure."""
    r = rule(policy, "new_buy_tickets_per_week")
    mx, target = r.get("max"), r.get("target")
    if n_buy_orders is None or mx is None:
        return {"value": n_buy_orders, "target": target, "max": mx, "gate": "UNKNOWN", "over_target": None}
    return {"value": int(n_buy_orders), "target": target, "max": mx,
            "gate": "PASS" if n_buy_orders <= mx else "BREACH",
            "over_target": (n_buy_orders > target) if target is not None else None}


def buy_orders_in_week(trades, day):
    """(n, note): stock BUY orders in the ISO week containing `day` (a date or 'YYYY-MM-DD').
    Fills sharing an order_id are one order, dated by its earliest fill; a fill with no order_id is its
    own order. When the fills do not reach the Monday of that week the count is unknown, not zero:
    (None, reason)."""
    import datetime
    if isinstance(day, datetime.datetime):
        day = day.date()
    elif not isinstance(day, datetime.date):
        day = datetime.date.fromisoformat(str(day)[:10])
    iso = day.isocalendar()
    monday = day - datetime.timedelta(days=day.weekday())
    dated, orders = [], {}
    for i, t in enumerate(trades or []):
        ts = t.get("trade_time")
        if not ts:
            continue
        d = datetime.date.fromisoformat(str(ts)[:10])
        dated.append(d)
        if t.get("sec_type") != "STK" or t.get("side") != "BUY":
            continue
        key = t.get("order_id") or f"_fill{i}"
        if key not in orders or d < orders[key]:
            orders[key] = d
    if not dated:
        return None, "no fills supplied"
    if max(dated) < monday:
        return None, (f"the fills end {max(dated).isoformat()}, before the week starting "
                      f"{monday.isoformat()}: the count for that week is unknown")
    n = sum(1 for d in orders.values() if d.isocalendar()[:2] == iso[:2])
    return n, None


def summary(policy):
    """The plain values other tools read as defaults, plus where they came from."""
    return {
        "file": FILE_LABEL, "version": policy.get("version"), "sha": policy.get("sha"),
        "objective": rule(policy, "objective").get("value"),
        "benchmark": rule(policy, "benchmark").get("symbol"),
        "max_drawdown_pct": rule(policy, "max_drawdown").get("limit_pct"),
        "max_lines": rule(policy, "max_lines").get("value"),
        "min_position_pct_nav": rule(policy, "min_position_pct_nav").get("value"),
        "buy_tickets_per_week_max": rule(policy, "new_buy_tickets_per_week").get("max"),
        "rebuy_cooling_off_days": rule(policy, "rebuy_cooling_off_days").get("value"),
        "fx_stance": rule(policy, "fx").get("stance"),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("show", "check"))
    ap.add_argument("--file", default=None, help="policy file (default config/policy.json)")
    a = ap.parse_args()
    pol = load_policy(a.file)
    if a.cmd == "show":
        jprint({"summary": summary(pol), "rules": pol.get("rules")})
        return
    errs = check_policy(pol)
    jprint({"file": a.file or FILE_LABEL, "sha": pol["sha"], "errors": errs})
    if errs:
        sys.exit(1)


if __name__ == "__main__":
    main_guard(main)
