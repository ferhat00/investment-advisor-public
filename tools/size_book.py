"""Book-level position size with costs: what the scenario tree actually supports, and what binds.

The standing rule is "3% NAV at risk per idea, 20% max position". That rule ignores three things
that matter on a small concentrated book: the probabilities in a scenario tree are estimates
(over-confident ones produce over-sized positions), trading is not free (stamp duty, FX minimums
and spreads take a visible bite out of a GBP 1,000 tranche), and the book already carries
clusters with caps. This tool puts them in one place and names the constraint that binds.

Steps, each reported in `trace`:
  1. Scenario returns from targets and the current price.
  2. Shrink the probabilities toward equal weights. The weight kept on the stated probabilities is
     w = n/(n+k) * s: n = resolved probability forecasts (aggregate.brier.n) on the scorecard, k =
     config/costs.json `shrink_k`, s = skill factor = clip(1 - brier_upper / no_skill, 0, 1) from the
     UPPER end of the Brier 95% interval, so stated probabilities earn weight only once their Brier
     score is distinguishable from coin-flipping. An untested or unskilled forecaster's 70% is not 70%.
  3. Edge = sum(p x return) + net dividend yield over the horizon - round-trip cost
     (stamp duty on UK shares, commission, half-spread each way, FX conversion each way).
  4. Raw size = kelly_fraction x edge / variance  (quarter Kelly; never full Kelly on a tree).
  5. Caps: the 3% risk rule against the bear scenario; single-name convention and hard cap;
     cluster headroom and cash floor from the book (config/taxonomy.json via portfolio_context);
     a one-month 95% expected-shortfall budget; and a tranche minimum below which costs dominate.
  6. Size = the smallest of these, rounded DOWN to 0.25% NAV, with the binding constraint named.

Advisory to the CRO and the CIO: it never overrides a limit breach and never places anything.
Precision is deliberately coarse; a size quoted to 0.01% NAV would be pretending.

CLI:
  python size_book.py <TICKER> --price 132.5 --scenarios "bull 171 (0.25) | base 128 (0.45) | bear 87 (0.30) EUR"
         [--nav 90000] [--book <run>/portfolio_context.json] [--vol 0.42] [--horizon-months 12]
         [--div-yield 0.01] [--track-n N | --scorecard audits/scorecard-<date>.json] [--skill S] [--no-stamp]
         [--run-dir theses/<run>] [--allow-stale-book]

A book whose `snapshot` block is stale (copied, unknown provenance, > 24 hours) or absent is refused:
size_pct_nav / tranche_gbp are null and `refused` says why, exit code 0 (advisory). --allow-stale-book
sizes anyway and adds `snapshot_warning` and `allow_stale_book: true`. With no book at all the tool sizes
without cluster caps and `inputs.book` is "none".

--run-dir fills any input not given on the command line from the run folder: annualised vol from
risk.json, dividend yield from dividend.json, NAV and book from portfolio_context.json. Explicit
arguments always win; `inputs` in the output records where each input came from.

Track record: n is the number of RESOLVED PROBABILITY forecasts (`aggregate.brier.n` on the newest
audits/scorecard-*.json), not the count of directional calls. With n = 0 the stated scenario
probabilities get weight 0 (equal weights): an untested forecaster's 70% is not 70%.

A scorecard older than 45 days adds a `warnings` line (refresh it monthly with tools/scorecard.py).

Skill: s comes from the same scorecard (`aggregate.brier.ci95[1]`, `aggregate.brier.no_skill`); a
missing interval (n too small) or n = 0 gives s = 0. --track-n still multiplies by s; --skill S is an
explicit override (to reproduce old sizes and for tests). Output carries `skill_factor`,
`skill_source` and `scorecard_headline` (one plain sentence quoted on every decision card).
"""
import argparse
import datetime
import glob
import json
import math
import os
import re

from common import jprint, main_guard, quote_currency, rnd, transaction_tax_entry, transaction_tax_rate, venue_suffix
from decision_scoring import parse_scenarios

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
COSTS_PATH = os.path.join(ROOT, "config", "costs.json")
NO_SKILL_DEFAULT = 0.25   # Brier score of a coin-flip forecaster (used if the scorecard omits it)
SCORECARD_MAX_AGE_DAYS = 45   # the Brier skill and track n come from the scorecard; older than this and they are guesses
ES_Z = {0.95: 2.0627, 0.975: 2.3378, 0.99: 2.6652}   # normal expected-shortfall multipliers


def load_costs(path=None):
    with open(path or COSTS_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def shrink(ps, n_track, k):
    """Pull probabilities toward equal weights: p' = (n p + k / K) / (n + k). Sums to 1."""
    w = n_track / (n_track + k) if (n_track + k) > 0 else 0.0
    return shrink_w(ps, w)


def shrink_w(ps, w):
    """Pull probabilities toward equal weights keeping weight `w` on the stated ones. Sums to 1."""
    K = len(ps)
    return [w * p + (1.0 - w) / K for p in ps]


def round_trip_cost(ticker, tranche_gbp, costs, stamp=True, hold_ccy=None):
    """Round-trip cost as a fraction of the tranche, with the parts. Pure.

    `stamp` False means an ETF / ETC / AIM / exempt line: no UK stamp duty and no statutory
    transaction tax (costs['transaction_tax'], buy + sell legs for the ticker's suffix)."""
    sfx = venue_suffix(ticker)
    c = costs["commission"]["by_suffix"].get(sfx, costs["commission"]["default"])
    parts = {}
    one_way = max(c["rate"], c["min_gbp"] / tranche_gbp) if tranche_gbp > 0 else c["rate"]
    parts["commission"] = 2 * one_way
    parts["spread"] = 2 * costs["half_spread"]["default"]
    sd = costs["stamp_duty"]
    parts["stamp_duty"] = sd["rate"] if (stamp and sfx in sd["suffixes"]) else 0.0
    parts["transaction_tax"] = (transaction_tax_rate(costs, sfx, "buy") + transaction_tax_rate(costs, sfx, "sell")
                                if stamp else 0.0)
    ccy = hold_ccy or quote_currency(ticker)
    if ccy is None:
        raise ValueError(f"{ticker}: a quote currency is required to estimate FX costs")
    ccy = "GBP" if ccy in ("GBp", "GBX") else ccy.upper()
    if ccy != costs.get("base_currency", "GBP"):
        fx = costs["fx"]
        min_gbp = fx["min_usd"] / fx["usd_per_gbp"]
        parts["fx"] = 2 * (max(fx["rate"], min_gbp / tranche_gbp) if tranche_gbp > 0 else fx["rate"])
    else:
        parts["fx"] = 0.0
    return sum(parts.values()), {k: rnd(v * 100, 3) for k, v in parts.items()}


def _tax_dominates(ticker, costs):
    """True when a statutory transaction tax alone exceeds the cost cap: the warning to batch the
    FX or trade larger tranches would not help, as with UK stamp duty."""
    sfx = venue_suffix(ticker)
    tax = transaction_tax_rate(costs, sfx, "buy") + transaction_tax_rate(costs, sfx, "sell")
    return tax > 0 and tax >= costs["sizing"]["max_cost_pct_of_tranche"]


def tax_gap(ticker, costs, stamp=True):
    """Note when the transaction tax applied to this line is not fully official-verified; else None."""
    sfx = venue_suffix(ticker)
    e = transaction_tax_entry(costs, sfx)
    taxed = transaction_tax_rate(costs, sfx, "buy") or transaction_tax_rate(costs, sfx, "sell")
    if stamp and e and taxed and e.get("verified") != "official":
        return (f"transaction tax for {sfx or 'US'} ({e.get('name')}) is '{e.get('verified')}', not verified "
                f"in full against the tax authority: {e.get('source')}")
    return None


def kelly_fraction(edge, variance):
    """Continuous-outcome Kelly: edge / variance (0 when either is non-positive)."""
    return edge / variance if edge > 0 and variance > 0 else 0.0


def book_limits(ticker, book, taxonomy=None):
    """Headroom from a portfolio_context.json dict: {cluster, cluster_headroom, cash_headroom,
    held_pct}. All fractions of NAV; None where the book does not say."""
    import portfolio_context as pc
    nav = float(book["nav"])
    rows = book.get("rows") or []
    root = ticker.split(".")[0]
    inv = {v: k for k, v in pc.YAHOO.items()}
    ib = inv.get(ticker, root)
    cluster = pc.CLUSTER.get(ib) or pc.CLUSTER.get(root)
    held = sum(float(r["gbp"]) for r in rows if r.get("ticker") in (ib, root) or r.get("yahoo") == ticker) / nav
    out = {"cluster": cluster or "unclassified", "held_pct": held, "cluster_headroom": None,
           "cash_headroom": float(book["cash"]) / nav - pc.CASH_LIMITS["floor"]}
    cap = pc.CLUSTER_CAPS.get("gold_sleeve" if cluster == "gold" else cluster)
    if cluster and cap is not None:
        w = sum(float(r["gbp"]) for r in rows if (r.get("cluster") or pc.CLUSTER.get(r.get("ticker"))) == cluster) / nav
        out["cluster_weight"], out["cluster_cap"] = w, cap
        out["cluster_headroom"] = cap - w
    return out


REFUSED = "stale, copied or unverified book snapshot"


def book_snapshot_problem(book):
    """Banner when the book's provenance cannot support sizing a BUY (snapshot block absent, or
    `snapshot.stale`); None when the book is fresh. Pure."""
    snap = book.get("snapshot") if isinstance(book, dict) else None
    if not isinstance(snap, dict) or not snap:
        return ("BOOK SNAPSHOT PROVENANCE UNKNOWN: no snapshot block in the book; rebuild it with "
                "portfolio_context.py --taken-utc/--copied-from")
    if snap.get("stale"):
        return snap.get("banner") or "STALE BOOK SNAPSHOT: re-pull positions before sizing any BUY"
    return None


def size(ticker, price, scenarios, nav, costs, book=None, vol=None, horizon_months=12, div_yield=0.0,
         track_n=None, stamp=True, track_source=None, allow_stale_book=False, skill=None, skill_source=None,
         scorecard_headline=None, quote_ccy=None):
    """-> {size_pct_nav, binding, edge_pct, ..., trace}. Pure given its inputs. With a book whose
    snapshot is stale or absent it refuses (size_pct_nav None) unless `allow_stale_book`."""
    problem = book_snapshot_problem(book) if book else None
    if problem and not allow_stale_book:
        return {"ticker": ticker, "size_pct_nav": None, "tranche_gbp": None, "binding": None,
                "refused": REFUSED, "banner": problem, "advisory": True,
                "note": "no size quoted: re-pull positions, rebuild portfolio_context.json with "
                        "--taken-utc, then re-run (or pass --allow-stale-book to size off this book anyway)"}
    cfg = costs["sizing"]
    trace = []
    rets = [s["target"] / price - 1.0 for s in scenarios]
    ps_raw = [s["p"] for s in scenarios]
    n = cfg["default_track_n"] if track_n is None else track_n
    if track_source is None:
        track_source = "explicit track_n argument" if track_n is not None else "config default_track_n"
    if skill is None:
        skill, skill_source = 0.0, skill_source or "none: no skill factor supplied"
    skill = min(max(float(skill), 0.0), 1.0)
    skill_source = skill_source or "explicit skill argument"
    stated_w = (n / (n + cfg["shrink_k"]) if (n + cfg["shrink_k"]) > 0 else 0.0) * skill
    ps = shrink_w(ps_raw, stated_w)
    gross_raw = sum(p * r for p, r in zip(ps_raw, rets))
    gross = sum(p * r for p, r in zip(ps, rets))
    trace.append(f"scenario returns {[rnd(r * 100, 1) for r in rets]}%; stated p {ps_raw} -> shrunk "
                 f"{[rnd(p, 3) for p in ps]} (n={n} from {track_source}, k={cfg['shrink_k']}, "
                 f"skill s={skill:.2f} from {skill_source}; stated probabilities carry weight "
                 f"n/(n+k) x s = {stated_w:.2f})")
    wht = costs["dividend_wht"]["by_suffix"].get(venue_suffix(ticker), costs["dividend_wht"]["default"])
    div = div_yield * (horizon_months / 12.0) * (1.0 - wht)
    var = sum(p * (r - gross) ** 2 for p, r in zip(ps, rets))

    # cost depends on the tranche, the tranche on the size: two passes from a 2% NAV guess
    tranche = 0.02 * nav
    for _ in range(3):
        cost, parts = round_trip_cost(ticker, tranche, costs, stamp, hold_ccy=quote_ccy)
        edge = gross + div - cost
        raw = cfg["kelly_fraction"] * kelly_fraction(edge, var)
        tranche = max(min(raw, 0.20) * nav, cfg["min_tranche_gbp"])
    trace.append(f"edge: gross {gross * 100:.1f}% (stated {gross_raw * 100:.1f}%) + net dividend {div * 100:.2f}% "
                 f"- round-trip cost {cost * 100:.2f}% {parts} = {edge * 100:.1f}%")
    trace.append(f"quarter Kelly: {cfg['kelly_fraction']} x {edge * 100:.1f}% / variance {var:.4f} = {raw * 100:.2f}% NAV")

    caps = {"quarter-Kelly on the shrunk, after-cost edge": raw}
    worst = min(rets)
    if worst < 0:
        caps[f"{cfg['risk_pct_nav'] * 100:g}% NAV risk rule vs the bear scenario ({worst * 100:.0f}%)"] = cfg["risk_pct_nav"] / abs(worst)
    import portfolio_context as pc
    held = 0.0
    if book:
        bl = book_limits(ticker, book)
        held = bl["held_pct"]
        if bl["cluster_headroom"] is not None:
            caps[f"{bl['cluster']} cluster cap ({bl['cluster_cap'] * 100:g}% NAV, now {bl['cluster_weight'] * 100:.1f}%)"] = max(bl["cluster_headroom"], 0.0)
        caps[f"cash floor ({pc.CASH_LIMITS['floor'] * 100:g}% NAV)"] = max(bl["cash_headroom"], 0.0)
        trace.append(f"book: cluster {bl['cluster']}, already held {held * 100:.2f}% NAV")
    caps[f"single-name convention ({pc.CLUSTER_CAPS['single_name_convention'] * 100:g}% NAV)"] = max(
        pc.CLUSTER_CAPS["single_name_convention"] - held, 0.0)
    warnings = []
    _gap = tax_gap(ticker, costs, stamp)
    if _gap:
        warnings.append(_gap)
    es_cap = {"applied": False, "reason": "no volatility input"}
    if vol:
        z = ES_Z.get(cfg["es_confidence"], ES_Z[0.95])
        es_1m = z * vol / math.sqrt(12.0)
        caps[f"expected-shortfall budget ({cfg['es_budget_pct_nav'] * 100:g}% NAV at 1m {cfg['es_confidence'] * 100:g}%; "
             f"name ES {es_1m * 100:.0f}%)"] = cfg["es_budget_pct_nav"] / es_1m
        es_cap = {"applied": True, "vol_ann": rnd(vol, 4), "es_1m_name_pct": rnd(es_1m * 100, 1),
                  "cap_pct_nav": rnd(cfg["es_budget_pct_nav"] / es_1m * 100, 2)}
    else:
        warnings.append("expected-shortfall cap NOT applied: no volatility input (pass --vol or --run-dir "
                        "with risk.json); the size below ignores tail risk")
        trace.append("expected-shortfall cap skipped: no volatility input")
    binding = min(caps, key=caps.get)
    target = caps[binding]
    step = cfg["round_to_pct_nav"] / 100.0
    sized = math.floor(target / step + 1e-9) * step
    out = {"ticker": ticker, "size_pct_nav": rnd(sized * 100, 2), "binding": binding,
           "edge_pct": rnd(edge * 100, 2), "edge_stated_pct": rnd((gross_raw + div - cost) * 100, 2),
           "round_trip_cost_pct": rnd(cost * 100, 3), "cost_parts_pct": parts,
           "caps_pct_nav": {k: rnd(v * 100, 2) for k, v in sorted(caps.items(), key=lambda kv: kv[1])},
           "tranche_gbp": rnd(sized * nav, 0), "advisory": True,
           "es_cap": es_cap, "track_n": n, "track_n_source": track_source,
           "stated_p_weight": rnd(stated_w, 4), "skill_factor": rnd(skill, 4), "skill_source": skill_source}
    if scorecard_headline:
        out["scorecard_headline"] = scorecard_headline
    if warnings:
        out["warnings"] = warnings
    if edge <= 0:
        out.update(size_pct_nav=0.0, tranche_gbp=0.0, binding="no positive edge after shrinkage and costs")
    elif sized * nav < cfg["min_tranche_gbp"]:
        out.update(size_pct_nav=0.0, tranche_gbp=0.0,
                   binding=f"tranche minimum: {sized * nav:.0f} GBP is below {cfg['min_tranche_gbp']} GBP, where "
                           f"fixed costs dominate (was limited by: {binding})")
    else:
        c2, _ = round_trip_cost(ticker, sized * nav, costs, stamp, hold_ccy=quote_ccy)
        statutory = stamp and (venue_suffix(ticker) in costs["stamp_duty"]["suffixes"]
                               or _tax_dominates(ticker, costs))
        if c2 > cfg["max_cost_pct_of_tranche"] and not statutory:
            out["cost_warning"] = (f"round-trip cost {c2 * 100:.2f}% of the tranche exceeds "
                                   f"{cfg['max_cost_pct_of_tranche'] * 100:.1f}%: batch the FX or trade in fewer, larger tranches")
    trace.append(f"size = min of caps = {target * 100:.2f}% NAV ({binding}), rounded down to {cfg['round_to_pct_nav']}% steps")
    out["trace"] = trace
    if problem:
        out["snapshot_warning"] = problem
        out["allow_stale_book"] = True
    out["note"] = "advisory: the CRO's limit check and the user's judgement come after this; nothing is placed"
    return out


def _posix(path):
    """Path text with forward slashes, so the JSON reads the same on Windows and POSIX."""
    return str(path).replace(os.sep, "/")


def _scorecard_file(path=None):
    """(path or None, display path): `path`, else the newest audits/scorecard-*.json."""
    if path is None:
        files = sorted(glob.glob(os.path.join(ROOT, "audits", "scorecard-*.json")))
        path = files[-1] if files else None
    if not path or not os.path.isfile(path):
        return None, None
    ap_ = os.path.abspath(path)
    return path, (os.path.relpath(ap_, ROOT).replace(os.sep, "/") if ap_.startswith(ROOT) else _posix(path))


def skill_from_scorecard(path=None):
    """(s, source): s = clip(1 - brier_upper / no_skill, 0, 1), brier_upper = aggregate.brier.ci95[1],
    no_skill = aggregate.brier.no_skill (0.25). Missing interval, n = 0, or no file -> s = 0."""
    path, rel = _scorecard_file(path)
    if not path:
        return 0.0, "none: no resolved probability forecasts (no scorecard found)"
    rep = _read_json(path)
    try:
        b = rep["aggregate"]["brier"]
        n = int(b.get("n") or 0)
        ci = b.get("ci95")
        upper = float(ci[1]) if ci and len(ci) > 1 and _num(ci[1]) else None
        ns = float(b["no_skill"]) if _num(b.get("no_skill")) and b["no_skill"] > 0 else NO_SKILL_DEFAULT
    except (KeyError, TypeError, ValueError, AttributeError):
        return 0.0, f"none: {rel} has no aggregate.brier block"
    if n <= 0:
        return 0.0, "none: no resolved probability forecasts"
    if upper is None:
        return 0.0, f"none: {rel} aggregate.brier.ci95 missing (n={n} too small for an interval)"
    return min(max(1.0 - upper / ns, 0.0), 1.0), f"{rel} aggregate.brier.ci95[1] / no_skill"


def scorecard_age_warning(path=None, today=None):
    """Warning text when the scorecard feeding the skill and track-n is older than SCORECARD_MAX_AGE_DAYS,
    else None (also None when there is no scorecard: skill and track n are then already 0). Age runs from
    the scorecard's own `asof`, falling back to the date in its file name. Refresh it with
    `tools/scorecard.py` (see its usage line)."""
    path, rel = _scorecard_file(path)
    if not path:
        return None
    rep = _read_json(path)
    asof = rep.get("asof") if isinstance(rep, dict) else None
    if not asof:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(path))
        asof = m.group(1) if m else None
    try:
        d = datetime.date.fromisoformat(str(asof)[:10])
    except (TypeError, ValueError):
        return f"scorecard {rel} has no readable asof date; its age is unknown, so the skill and track n may be stale"
    age = ((today or datetime.date.today()) - d).days
    if age > SCORECARD_MAX_AGE_DAYS:
        return (f"scorecard {rel} is {age} days old (as of {d.isoformat()}; limit {SCORECARD_MAX_AGE_DAYS}): the skill and "
                "track n sizing uses are stale. Regenerate it with tools/scorecard.py before sizing a BUY")
    return None


def scorecard_headline(path=None):
    """One plain sentence from the scorecard (quoted on every decision card), or None when there is
    no readable scorecard. Clauses whose keys are missing are omitted."""
    path, _rel = _scorecard_file(path)
    rep = _read_json(path) if path else None
    if not isinstance(rep, dict):
        return None
    agg = rep.get("aggregate") if isinstance(rep.get("aggregate"), dict) else {}
    reg = agg.get("passive_index_regret") if isinstance(agg.get("passive_index_regret"), dict) else {}
    parts = []
    mean, nn, ci = reg.get("mean"), reg.get("n"), reg.get("ci95")
    if _num(mean):
        bench = rep.get("primary_benchmark")
        clause = f"fresh-capital calls {mean:+.1f}%" + (f" vs {bench}" if bench else "")
        det = []
        if _num(nn):
            det.append(f"n={int(nn)}")
        if isinstance(ci, (list, tuple)) and len(ci) == 2 and all(_num(x) for x in ci):
            det.append(f"95% CI {ci[0]:+.1f} to {ci[1]:+.1f}")
        parts.append(clause + (f" ({', '.join(det)})" if det else ""))
    bn = agg["brier"].get("n") if isinstance(agg.get("brier"), dict) else None
    if _num(bn):
        parts.append(f"probability forecasts resolved: {int(bn)}")
    if not parts:
        return None
    asof = rep.get("asof")
    return f"Committee record{f' to {asof}' if asof else ''}: " + "; ".join(parts) + "."


def track_n_from_scorecard(path=None):
    """(n, source) where n = resolved probability forecasts: `aggregate.brier.n` on the newest
    audits/scorecard-*.json (or `path`). A missing file or key gives n = 0, because no record
    means no weight on the stated probabilities; the source string says which."""
    path, rel = _scorecard_file(path)
    if not path:
        return 0, "no scorecard found (n=0)"
    try:
        with open(path, encoding="utf-8") as fh:
            rep = json.load(fh)
        n = int(rep["aggregate"]["brier"]["n"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0, f"{rel}: no aggregate.brier.n (n=0)"
    return n, f"{rel} aggregate.brier.n"


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def vol_from_risk(risk):
    """(annualised vol as a fraction, source key) from a run's risk.json dict, or (None, None).
    Uses the larger of the full-sample and trailing-quarter figures: a cap should not rely on a
    calm window."""
    if not isinstance(risk, dict):
        return None, None
    pcts = [(k, risk[k]) for k in ("vol_ann_pct", "vol_ann_63d_pct") if _num(risk.get(k)) and risk[k] > 0]
    if pcts:
        return max(v for _, v in pcts) / 100.0, "max(" + ", ".join(k for k, _ in pcts) + ")"
    for k in ("vol_ann", "annual_vol", "vol"):
        v = risk.get(k)
        if _num(v) and v > 0:
            return (v / 100.0 if v > 5 else float(v)), k
    return None, None


def yield_from_dividend(div):
    """(dividend yield as a fraction, source key) from a run's dividend.json dict, or (None, None)."""
    if not isinstance(div, dict):
        return None, None
    d = div.get("dividend") if isinstance(div.get("dividend"), dict) else div
    v = d.get("yield_pct")
    if _num(v) and v >= 0:
        return v / 100.0, "dividend.yield_pct"
    return None, None


def main():
    ap = argparse.ArgumentParser(description="Cost-aware, book-aware position size (advisory)")
    ap.add_argument("ticker")
    ap.add_argument("--price", type=float, required=True, help="current price in the quote currency of the scenarios")
    ap.add_argument("--scenarios", required=True, help="'bull 171 (0.25) | base 128 (0.45) | bear 87 (0.30) EUR'")
    ap.add_argument("--nav", type=float, default=None, help="NAV in GBP (default: from --book)")
    ap.add_argument("--book", default=None, help="portfolio_context.json")
    ap.add_argument("--vol", type=float, default=None, help="annualised volatility as a fraction, e.g. 0.42")
    ap.add_argument("--horizon-months", type=float, default=12)
    ap.add_argument("--div-yield", type=float, default=None)
    ap.add_argument("--track-n", type=int, default=None)
    ap.add_argument("--scorecard", default=None)
    ap.add_argument("--skill", type=float, default=None,
                    help="override the skill factor s in [0,1] (to reproduce old sizes; default: from the scorecard Brier CI)")
    ap.add_argument("--run-dir", default=None, help="run folder: fills vol (risk.json), dividend yield "
                    "(dividend.json), NAV and book (portfolio_context.json) when not given explicitly")
    ap.add_argument("--no-stamp", action="store_true", help="ETF / ETC / AIM / exempt line: no stamp duty or transaction tax")
    ap.add_argument("--costs", default=None)
    ap.add_argument("--allow-stale-book", action="store_true",
                    help="size even though the book snapshot is stale, copied or of unknown provenance")
    a = ap.parse_args()
    scen, ccy, errs = parse_scenarios(a.scenarios)
    if errs:
        raise ValueError("; ".join(errs))
    inputs, rd = {}, a.run_dir
    book, book_path = None, a.book
    if not book_path and rd and os.path.isfile(os.path.join(rd, "portfolio_context.json")):
        book_path = os.path.join(rd, "portfolio_context.json")
        inputs["book"] = _posix(book_path)
    elif book_path:
        inputs["book"] = f"--book {_posix(book_path)}"
    if not book_path:
        inputs["book"] = "none"
    if book_path:
        with open(book_path, encoding="utf-8") as fh:
            book = json.load(fh)
    if a.nav:
        nav, inputs["nav"] = a.nav, "--nav"
    elif book:
        nav, inputs["nav"] = float(book["nav"]), f"nav in {_posix(book_path)}"
    else:
        nav = None
    if not nav:
        raise ValueError("give --nav or --book (or --run-dir with portfolio_context.json)")
    vol = a.vol
    if vol is not None:
        inputs["vol"] = "--vol"
    elif rd:
        vol, vk = vol_from_risk(_read_json(os.path.join(rd, "risk.json")))
        inputs["vol"] = (f"{_posix(os.path.join(rd, 'risk.json'))} {vk}" if vol
                         else "missing (no --vol; risk.json absent or without a vol field)")
    else:
        inputs["vol"] = "missing (no --vol, no --run-dir)"
    dy = a.div_yield
    if dy is not None:
        inputs["div_yield"] = "--div-yield"
    else:
        dy, dk = (yield_from_dividend(_read_json(os.path.join(rd, "dividend.json"))) if rd else (None, None))
        if dy is None:
            dy, inputs["div_yield"] = 0.0, "default 0 (no --div-yield, no usable dividend.json)"
        else:
            inputs["div_yield"] = f"{_posix(os.path.join(rd, 'dividend.json'))} {dk}"
    if a.track_n is not None:
        n, src = a.track_n, "--track-n"
    else:
        n, src = track_n_from_scorecard(a.scorecard)
    inputs["track_n"] = src
    if a.skill is not None:
        skill, sk_src = min(max(a.skill, 0.0), 1.0), "override"
    else:
        skill, sk_src = skill_from_scorecard(a.scorecard)
    inputs["skill"] = sk_src
    res = size(a.ticker.upper(), a.price, scen, nav, load_costs(a.costs), book, vol, a.horizon_months,
               dy, n, not a.no_stamp, src, allow_stale_book=a.allow_stale_book, skill=skill,
               skill_source=sk_src, scorecard_headline=scorecard_headline(a.scorecard),
               quote_ccy=ccy if venue_suffix(a.ticker) == "L" else None)
    stale = scorecard_age_warning(a.scorecard)
    if stale:
        res.setdefault("warnings", []).append(stale)
    res["inputs"] = inputs
    res["track_record"] = {"n": n, "source": src}
    jprint(res)


if __name__ == "__main__":
    main_guard(main)
