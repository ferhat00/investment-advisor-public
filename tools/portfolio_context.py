#!/usr/bin/env python3
"""Build portfolio_context.json / _norm.json / book_pca.json from a raw IBKR pull.

Promoted into tools/ per ORCHESTRATOR.md step 6 ("if the same script shape appears in a second
run, promote it into tools/") after three earlier run-local copies each carried a near-identical build_context.py.

Deterministic. Every number comes from the IBKR connector: get_account_positions /
get_account_summary / get_account_balances / get_pa_performance_all_periods, captured verbatim
into <run>/ibkr_raw.json. FX rates are IBKR's own `exchange_rate` field (currency -> base),
never yfinance -- a naive FX refresh silently misstates the foreign lines.

Schema is deliberately unchanged from the run-local versions so the downstream tools
(portfolio_opt, book_scenario, systemic_tail, risk_sizing --book) and cross-run DEC comparisons
keep reading the same keys. Exception (DEC-20991020-083200): the AI keys ai_cluster_core_pct /
ai_cluster_broad_pct / ai_cluster_factor_true_* are replaced by ai_cluster_pct / ai_cluster_names /
ai_cluster_rule, the memory-basket overlap key is overlap_with_ai, and cash_rule is new.

CLI:
    python3 tools/portfolio_context.py <run_dir>            # reads <run_dir>/ibkr_raw.json
    python3 tools/portfolio_context.py <run_dir> --raw <path/to/ibkr_raw.json>
    ... [--taken-utc 2099-01-01T09:30:00Z]     # UTC time of the broker pull -> snapshot.source "live"
    ... [--copied-from <run folder name>]      # the raw file was copied from another run -> stale
With neither flag the `snapshot` block still appears with source "unknown" and stale true.
    ... [--trades <trade_history.json> ...]    # fills for the policy's weekly buy-ticket reading (else UNKNOWN)
On a live pull (--taken-utc, not --copied-from) for a run under theses/, new fills in --trades are also added
to the performance history in portfolio_data/ (`history` in the printed summary); --no-history skips that.
The `policy` block reports each rule of config/policy.json against the book (advisory; no amounts).
    ... [--orders-raw <ibkr_orders.json>]      # saved get_account_orders result (default <run_dir>/ibkr_orders.json
                                               # when present) -> `working_orders` block, `resting` on the scorecard
    ... [--decisions decisions] [--log DECISION_LOG.md] [--no-decisions]
                                               # decision entries for `differs_from_last_decision`
The orders file is only READ; the broker is read-only and nothing here places, changes or cancels an order.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import BOND_CLUSTER, IBKR_YAHOO
import policy as policy_mod
import working_orders as wo_mod

# --- Reference data ---------------------------------------------------------
# IBKR contract_description -> yfinance symbol. The foreign lines are the ones that matter:
# an EUR-quoted Stuttgart/Frankfurt line is NOT the primary listing and must not be priced as one.
# The map now lives in common.IBKR_YAHOO (single canonical copy shared with portfolio_opt and
# book_scenario); YAHOO stays as an alias so existing importers keep working.
YAHOO = IBKR_YAHOO

# --- Taxonomy and standing limits: loaded from config/taxonomy.json ------------------------------
# ONE source of truth. The member lists and caps used to live here as constants AND in prose in
# agents/internal/cro.md, and the two drifted (AMD was in neither, so it sat "unclassified" and
# outside the AI ceiling). Change a membership or a limit in config/taxonomy.json, with the DEC id
# that decided it; this module and tools/limits_gate.py pick it up, and cro.md cites the file.
#
# DEC-20991020-083200 (canonical limits, owner decision via Firstmate, 2027-01-20): ONE AI cluster
# key ("ai") replaces ai_megacap / ai_neocloud / ai_power and every "factor-true" variant; gold is
# ALL gold (bullion + miners). CRWD stays OUT of "ai" (DEC-765). memory_basket is an OVERLAY, not a
# primary cluster (its members also sit in their primary cluster, so its headroom is never
# double-counted); match on the IBKR ticker OR the yahoo symbol so a KRX line held directly counts.
# FX exposure follows the ISSUER's home currency (issuer_ccy), not the trading currency of the line.
TAXONOMY_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "config", "taxonomy.json")


def load_taxonomy(path=None):
    """Parsed config/taxonomy.json plus `sha` (first 12 hex of its sha256), so a CRO CHECK can
    cite exactly which membership list it was computed against."""
    import hashlib
    with open(path or TAXONOMY_PATH, "rb") as fh:
        blob = fh.read()
    tax = json.loads(blob.decode("utf-8"))
    tax["sha"] = hashlib.sha256(blob).hexdigest()[:12]
    return tax


TAXONOMY = load_taxonomy()
AI_KEY = TAXONOMY["ai_cluster"]["key"]
AI_CLUSTER = frozenset(TAXONOMY["ai_cluster"]["members"])
# Physical-gold ETCs (bullion leg of the gold sleeve). Anything else tagged "gold" is a miner.
BULLION = tuple(TAXONOMY["bullion"]["members"])
CLUSTER = dict(TAXONOMY["clusters"]["members"])
for _tk in BULLION:
    CLUSTER.setdefault(_tk, "gold")
for _tk in AI_CLUSTER:
    CLUSTER[_tk] = AI_KEY
MEMORY_BASKET = set(TAXONOMY["memory_basket"]["members"])
ISSUER_CCY = dict(TAXONOMY["issuer_ccy"])
# Canonical standing limits. Floors and ceilings are fractions of NAV.
CLUSTER_CAPS = dict(TAXONOMY["caps"])
CLUSTER_FLOORS = dict(TAXONOMY["floors"])
CASH_LIMITS = dict(TAXONOMY["cash_limits"])
GOLD_MIN_BULLION = TAXONOMY["gold_min_bullion"]  # bullion share of the gold sleeve (DEC-722)
LIMITS_SOURCE = TAXONOMY["limits_source"]
PENDING = {p["ticker"]: p for p in TAXONOMY.get("pending", [])}
UNCLASSIFIED_OK = frozenset(TAXONOMY.get("unclassified_ok", []))


def cluster_of(ticker, broker_asset_class=None):
    """The cluster of one holding. A directly held bond (broker asset_class BOND) is rates duration
    unless the taxonomy places it: its description carries coupon and maturity, so it cannot be listed
    in advance. Every bond counts, corporate ones included (they carry duration too)."""
    if ticker in CLUSTER:
        return CLUSTER[ticker]
    return BOND_CLUSTER if broker_asset_class == "BOND" else "unclassified"


def classification_report(tickers):
    """Held tickers the taxonomy does not place: {unclassified: [...], pending: [{ticker, question}]}.
    `pending` names are a subset of `unclassified` that already have an open classification
    question; anything in `unclassified_ok` is left out on purpose."""
    un = sorted(t for t in set(tickers) if t not in CLUSTER and t not in UNCLASSIFIED_OK)
    return {"unclassified": un,
            "pending": [{"ticker": t, "question": PENDING[t]["question"]} for t in un if t in PENDING]}


def ai_incl_pending(rows, ai_gbp, nav):
    """AI-cluster reading if the held `pending` tickers were counted too (reporting only: no gate
    reads this). `rows` = [{ticker, gbp}]. A pending entry may name its target cluster in
    `target_cluster` (or `cluster`); entries that do not are all counted, and `pending_note` says so."""
    held = {r["ticker"]: float(r["gbp"]) for r in rows}
    names, unnamed = [], []
    for tk, ent in PENDING.items():
        if tk not in held or tk in CLUSTER:
            continue
        target = ent.get("target_cluster") or ent.get("cluster")
        if target is None:
            unnamed.append(tk)
        elif target != AI_KEY:
            continue
        names.append(tk)
    pct = (ai_gbp + sum(held[t] for t in names)) / nav if nav else 0.0
    note = None
    if unnamed:
        note = ("pending entries in config/taxonomy.json name no target cluster, so ALL held pending "
                "tickers were counted as AI: " + ", ".join(sorted(unnamed)))
    return {"ai_cluster_pct_incl_pending": round(pct, 6),
            "ai_cap_breached_incl_pending": pct > CLUSTER_CAPS[AI_KEY],
            "ai_pending_names": sorted(names), "pending_note": note}


def band_rule(gbp, nav, floor, ceiling):
    """Floor/ceiling gate on a NAV share. Gates read PASS/BREACH like the other rules."""
    pct = gbp / nav if nav else 0.0
    floor_gate = "PASS" if floor is None or pct >= floor else "BREACH"
    ceiling_gate = "PASS" if ceiling is None or pct <= ceiling else "BREACH"
    return {
        "pct_nav": round(pct, 6), "gbp": round(gbp, 2),
        "floor_pct_nav": floor, "ceiling_pct_nav": ceiling,
        "floor_gate": floor_gate, "ceiling_gate": ceiling_gate,
        "gate": "PASS" if floor_gate == ceiling_gate == "PASS" else "BREACH",
        "headroom_to_ceiling_gbp": round(ceiling * nav - gbp, 2) if ceiling is not None else None,
        "cushion_above_floor_gbp": round(gbp - floor * nav, 2) if floor is not None else None,
    }


# Asset-class tag for CRO buckets. Derived from known ETC/bond/FX lists + cluster —
# no live yfinance (this builder stays deterministic from the IBKR pull).
_ETC = set(BULLION) | {"WEAT", "COFF", "SSLN", "BRNT", "COCO", "CORN"}
_BOND_ETF = {"IGLT", "IEF", "TLT", "IBTM", "IGLS", "IBGL", "VGB", "XBB"}
_FX_ETP = {"FXY", "LJPY", "UUP", "FXB", "FXE"}
_CRYPTO = {"IBIT", "GBTC", "ETHE"}
_RESOURCES_CLUSTER = {"lithium", "copper", "gold"}


def _asset_class(tk, yahoo, broker_asset_class=None):
    if broker_asset_class == "BOND":
        return "rates"
    if tk in _CRYPTO:
        return "crypto"
    if tk in _FX_ETP:
        return "fx_etp"
    if tk in _BOND_ETF:
        return "rates"
    if tk in _ETC or tk in BULLION:
        return "commodity_etc"
    if CLUSTER.get(tk) in _RESOURCES_CLUSTER and tk not in BULLION:
        return "resources"
    return "equity"


def in_memory_basket(ticker, yahoo):
    return ticker in MEMORY_BASKET or yahoo in MEMORY_BASKET


def policy_block(policy, rows, nav, drawdown_pct, fx_expo, base, buy_orders_this_week=None,
                 buy_orders_note=None):
    """The `policy` block and `drawdown_rung`: each rule's reading against config/policy.json.
    Counts, percentages, tickers, gate words and rule text only; no GBP amounts. A policy that cannot
    be loaded or read never stops the snapshot: it becomes {"file", "error"} and a None rung."""
    try:
        pol = policy if policy is not None else policy_mod.load_policy()
        held = [{"ticker": r["ticker"], "gbp": r["gbp"]} for r in rows]
        br = policy_mod.book_readings(held, nav, pol)
        dd = policy_mod.drawdown_reading(pol, drawdown_pct)
        total = sum(fx_expo.values())
        non_base = sum(v for k, v in fx_expo.items() if k != base)
        stance = policy_mod.rule(pol, "fx").get("stance")
        block = {
            "file": policy_mod.FILE_LABEL, "version": pol.get("version"), "sha": pol.get("sha"),
            "advisory": True,
            "objective": policy_mod.rule(pol, "objective").get("value"),
            "benchmark": policy_mod.rule(pol, "benchmark").get("symbol"),
            "fx_stance": stance,
            "readings": {
                "lines": br["lines"],
                "sub_minimum": br["sub_minimum"],
                "drawdown": dd,
                "buy_tickets_week": {**policy_mod.buy_ticket_reading(buy_orders_this_week, pol),
                                     "note": buy_orders_note},
                "fx": {"stance": stance,
                       "non_base_pct_nav": round(100.0 * non_base / total, 2) if total else None},
            },
        }
        rung = {"rung": dd["rung"], "name": dd["rung_name"], "requires": dd["requires"],
                "depth_pct": dd["depth_pct"], "status": dd["ladder_status"]}
        return block, rung
    except Exception as ex:
        return ({"file": policy_mod.FILE_LABEL, "error": f"{type(ex).__name__}: {ex}"}, None)


def working_orders_block(orders_raw):
    """({working_orders block}, working list or None). `orders_raw` is the parsed saved get_account_orders
    result (None = not read). A result that cannot be parsed becomes {"error"} and never stops the snapshot."""
    if orders_raw is None:
        return ({"read": False, "note": "orders not read: pass --orders-raw or save <run>/ibkr_orders.json",
                 "count": None, "orders": None}, None)
    try:
        p = wo_mod.parse_orders(orders_raw)
        return ({"read": True, "count": len(p["working"]), "orders": p["working"],
                 "unparsed": p["unparsed"], "gaps": p["gaps"]}, p["working"])
    except Exception as ex:
        return ({"error": f"{type(ex).__name__}: {ex}"}, None)


def build(raw, orders=None, prior_readings=None, policy=None, buy_orders_this_week=None,
          buy_orders_note=None, orders_raw=None, decisions=None):
    """Return the context dict. `raw` is the parsed ibkr_raw.json. `orders` = standing orders for the
    scorecard; `orders_raw` = the parsed saved get_account_orders result (working orders at the broker);
    `decisions` = loaded decision entries for differs_from_last_decision."""
    summary = raw["summary"]
    nav = summary["net_liquidation"]
    cash = summary["total_cash_value"]
    fx = {b["currency"]: b["exchange_rate"] for b in raw["balances"] if b["currency"] != "BASE"}
    fx.setdefault(summary["currency"], 1.0)
    nav_balances = next((b["net_liquidation_value"] for b in raw["balances"]
                         if b["currency"] == "BASE"), nav)

    rows = []
    for p in raw["positions"]:
        # "ASML @AEB" -> "ASML"; the venue suffix is display-only.
        tk = p["contract_description"].split(" @")[0].strip()
        ccy = p["currency"]
        gbp = p["market_value"] * fx[ccy]
        avg = p["average_price"]
        yahoo = YAHOO.get(tk, tk)
        broker_class = p.get("asset_class")
        rows.append({
            "ticker": tk, "yahoo": yahoo, "currency": ccy, "qty": p["position"],
            "price_local": p["market_price"], "mkt_value_local": round(p["market_value"], 2),
            "avg_price_local": avg, "unrealized_local": round(p["unrealized_pnl"], 2),
            "unrealized_pct": round(100.0 * (p["market_price"] / avg - 1.0), 2) if avg else None,
            "gbp": round(gbp, 2), "weight": round(gbp / nav, 6),
            "cluster": cluster_of(tk, broker_class),
            "asset_class": _asset_class(tk, yahoo, broker_class),
            "broker_asset_class": broker_class,     # kept so limits_gate can re-derive the cluster
            "memory_basket": in_memory_basket(tk, yahoo),
        })
    rows.sort(key=lambda r: -r["gbp"])

    equity_gbp = sum(r["gbp"] for r in rows)
    recon = (equity_gbp + cash) / nav

    clusters = {}
    for r in rows:
        c = clusters.setdefault(r["cluster"], {"gbp": 0.0, "names": []})
        c["gbp"] += r["gbp"]
        c["names"].append(r["ticker"])
    for c in clusters.values():
        c["gbp"] = round(c["gbp"], 2)
        c["weight"] = round(c["gbp"] / nav, 6)

    def cw(name):
        return clusters.get(name, {"weight": 0.0})["weight"]

    ai_gbp = clusters.get(AI_KEY, {"gbp": 0.0})["gbp"]
    ai_rule = band_rule(ai_gbp, nav, CLUSTER_FLOORS[AI_KEY], CLUSTER_CAPS[AI_KEY])
    ai_rule["names"] = sorted(clusters.get(AI_KEY, {"names": []})["names"])
    ai_rule["definition"] = sorted(AI_CLUSTER)
    ai_rule["excluded_note"] = "CRWD excluded (cyber, DEC-765)"

    cash_rule = band_rule(cash, nav, CASH_LIMITS["floor"], CASH_LIMITS["ceiling"])

    gold_gbp = clusters.get("gold", {"gbp": 0.0})["gbp"]
    bullion_gbp = sum(r["gbp"] for r in rows if r["ticker"] in BULLION)
    g_band = band_rule(gold_gbp, nav, CLUSTER_FLOORS["gold_sleeve"], CLUSTER_CAPS["gold_sleeve"])
    bullion_share = bullion_gbp / gold_gbp if gold_gbp else None
    gold_sleeve = {
        "sleeve_pct_nav": g_band["pct_nav"], "sleeve_gbp": g_band["gbp"],
        "bullion_gbp": round(bullion_gbp, 2), "miners_gbp": round(gold_gbp - bullion_gbp, 2),
        "bullion_pct_of_sleeve": round(bullion_share, 4) if bullion_share is not None else None,
        "floor_pct_nav": g_band["floor_pct_nav"], "cap_pct_nav": g_band["ceiling_pct_nav"],
        "min_bullion": GOLD_MIN_BULLION,
        "floor_gate": g_band["floor_gate"],
        "size_gate": g_band["ceiling_gate"],
        "bullion_gate": "PASS" if (bullion_share is not None
                                   and bullion_share >= GOLD_MIN_BULLION) else "BREACH",
        "headroom_to_cap_gbp": g_band["headroom_to_ceiling_gbp"],
        "cushion_above_floor_gbp": g_band["cushion_above_floor_gbp"],
        "names": clusters.get("gold", {"names": []})["names"],
    }
    gold_sleeve["gate"] = ("PASS" if gold_sleeve["floor_gate"] == gold_sleeve["size_gate"]
                           == gold_sleeve["bullion_gate"] == "PASS" else "BREACH")

    mem_rows = [r for r in rows if r["memory_basket"]]
    mem_gbp = sum(r["gbp"] for r in mem_rows)
    mem_cap = CLUSTER_CAPS["memory_basket"]
    memory_basket = {
        "pct_nav": round(mem_gbp / nav, 6),
        "cap_pct_nav": mem_cap,
        "gate": "PASS" if mem_gbp / nav <= mem_cap else "BREACH",
        "headroom_gbp": round(mem_cap * nav - mem_gbp, 2),
        "names": sorted(r["ticker"] for r in mem_rows),
        "overlap_with_ai": sorted(r["ticker"] for r in mem_rows if r["cluster"] == AI_KEY),
        "note": "overlay, not a primary cluster; names stay in their primary cluster, so "
                "headroom is not independent of the ai cluster cap",
    }

    fx_expo, fx_settle = {}, {}
    for r in rows:
        ic = ISSUER_CCY.get(r["ticker"], r["currency"])
        fx_expo[ic] = round(fx_expo.get(ic, 0.0) + r["gbp"], 2)
        fx_settle[r["currency"]] = round(fx_settle.get(r["currency"], 0.0) + r["gbp"], 2)
    base = summary["currency"]
    fx_expo[base] = round(fx_expo.get(base, 0.0) + cash, 2)
    fx_settle[base] = round(fx_settle.get(base, 0.0) + cash, 2)

    by_tk = {r["ticker"]: r for r in rows}
    wo_block, working = working_orders_block(orders_raw)
    scorecard = []
    for o in (orders or []):
        now_qty = by_tk[o["ticker"]]["qty"] if o["ticker"] in by_tk else 0
        actual = now_qty - o["prior_qty"]
        ordered = o["ordered_qty_delta"]
        if actual == 0:
            status = "unexecuted"
        elif (ordered < 0) and (actual > 0):
            status = "REVERSED"          # ordered a sell, the position grew instead
        elif actual == ordered:
            status = "full"
        else:
            status = "partial"
        try:
            rest = wo_mod.resting(working, o["ticker"], "SELL" if ordered < 0 else "BUY",
                                  by_tk[o["ticker"]]["yahoo"] if o["ticker"] in by_tk else None)
        except Exception:
            rest = None
        scorecard.append({**o, "now_qty": now_qty, "actual_qty_delta": actual, "status": status,
                          "resting": rest})

    sells = [s for s in scorecard if s["ordered_qty_delta"] < 0]
    n_unexec = sum(1 for s in sells if s["status"] in ("unexecuted", "REVERSED"))
    n_reversed = sum(1 for s in sells if s["status"] == "REVERSED")

    dd_pct = round(raw["performance_twr"]["nav_now"] / raw["performance_twr"]["nav_peak_ytd"] - 1, 4)
    if decisions is None:
        differs = {"items": None, "note": "decisions not supplied"}
    else:
        try:
            differs = wo_mod.reconcile(rows, decisions, working, asof=str(raw["as_of"])[:10])
        except Exception as ex:
            differs = {"error": f"{type(ex).__name__}: {ex}"}
    pol_block, dd_rung = policy_block(policy, rows, nav, dd_pct, fx_expo, base, buy_orders_this_week,
                                      buy_orders_note)

    return {
        "as_of": raw["as_of"], "source": "IBKR connector (provenance: see snapshot block)",
        "base_currency": base,
        "wrapper": "ISA (user-confirmed 2026-08-13)",
        "nav": nav, "cash": cash, "cash_pct": round(cash / nav, 6),
        "equity_gbp": round(equity_gbp, 2), "n_positions": len(rows),
        "gross_position_value_reported": summary["gross_position_value"],
        "leverage": summary["leverage"], "margin_used": summary["initial_margin"],
        "fx_rates_to_gbp": fx,
        "reconciliation": {"equity_plus_cash_over_nav": round(recon, 5),
                           "gate": "PASS" if 0.99 <= recon <= 1.01 else "FAIL"},
        "nav_source_discrepancy": {
            "get_account_summary": nav, "get_account_balances_base": nav_balances,
            "gbp": round(nav_balances - nav, 4),
            "pct_of_nav": round(100 * (nav_balances - nav) / nav, 6),
        },
        "performance_twr": raw["performance_twr"]["cps"],
        "drawdown": {
            "peak_nav": raw["performance_twr"]["nav_peak_ytd"],
            "peak_date": raw["performance_twr"]["nav_peak_ytd_date"],
            "current_nav": raw["performance_twr"]["nav_now"],
            "pct": round(raw["performance_twr"]["nav_now"] / raw["performance_twr"]["nav_peak_ytd"] - 1, 4),
        },
        "clusters": clusters,
        "taxonomy": {"file": "config/taxonomy.json", "version": TAXONOMY.get("version"), "sha": TAXONOMY["sha"]},
        "classification": classification_report(r["ticker"] for r in rows if r["cluster"] == "unclassified"),
        "policy": pol_block,
        "drawdown_rung": dd_rung,
        "cluster_caps": CLUSTER_CAPS,
        "cluster_floors": CLUSTER_FLOORS,
        "cash_limits": CASH_LIMITS,
        "limits_source": LIMITS_SOURCE,
        "cluster_caps_note": "Canonical limits per " + LIMITS_SOURCE + ": cash 5-30% NAV; gold "
                             "(all gold, bullion + miners) 5-15% NAV with bullion >=65% of the "
                             "sleeve; ONE AI cluster ('ai') 10-50% NAV. ai_megacap/ai_neocloud/"
                             "ai_power and the AI factor-true variants are retired. frontier_spec "
                             "4% and china_internet 6% (DEC-788) unchanged but SPCX and NNND now "
                             "sit in 'ai'. memory_basket 10% is an overlay basket (members also "
                             "sit in their primary cluster), enforced via memory_basket_rule.",
        "cash_rule": cash_rule,
        "ai_cluster_rule": ai_rule,
        "ai_cluster_pct": ai_rule["pct_nav"],
        "ai_cluster_names": ai_rule["names"],
        **ai_incl_pending([{"ticker": r["ticker"], "gbp": r["gbp"]} for r in rows], ai_gbp, nav),
        "ai_cluster_prior_readings": prior_readings or {},
        "gold_sleeve_rule": gold_sleeve,
        "memory_basket_rule": memory_basket,
        "fx_exposure_gbp": fx_expo,
        "fx_exposure_settlement_gbp": fx_settle,
        "execution_scorecard": scorecard,
        "working_orders": wo_block,
        "differs_from_last_decision": differs,
        "execution_summary": {
            "ordered_sells": len(sells), "unexecuted_or_reversed": n_unexec,
            "reversed": n_reversed,
            "record": f"{len(sells) - n_unexec}-for-{len(sells)}",
        },
        "rows": rows,
    }


STALE_SNAPSHOT_DAYS = 1


def snapshot_info(as_of, copied_from=None, now=None):
    """How fresh the book snapshot is. A snapshot more than a day old, or one copied from another
    run, must be labelled as such wherever sizes are quoted: sizing a BUY off positions that have
    since traded is how a cluster cap gets breached by accident."""
    import datetime
    today = datetime.date.fromisoformat(now) if now else datetime.datetime.now(datetime.timezone.utc).date()
    try:
        age = (today - datetime.date.fromisoformat(str(as_of)[:10])).days
    except (TypeError, ValueError):
        age = None
    stale = bool(copied_from) or age is None or age > STALE_SNAPSHOT_DAYS
    info = {"taken": as_of, "source": f"copied_from:{copied_from}" if copied_from else "live",
            "age_days": age, "stale": stale}
    if stale:
        why = "copied from another run" if copied_from else ("unknown date" if age is None else f"{age} days old")
        info["banner"] = f"STALE BOOK SNAPSHOT ({why}): re-pull positions before sizing any BUY"
    return info


RAW_TS_KEYS = ("taken_utc", "pulled_utc", "pulled_at", "fetched_at", "timestamp", "as_of_utc", "as_of")
STALE_SNAPSHOT_HOURS = 24


def _parse_utc(v):
    """ISO-8601 date-time string -> aware UTC datetime; None for junk or a date without a time."""
    import datetime
    if not v or not isinstance(v, str):
        return None
    t = v.strip().replace("Z", "+00:00").replace("z", "+00:00")
    if len(t) <= 10:
        return None
    try:
        d = datetime.datetime.fromisoformat(t)
    except ValueError:
        return None
    return d.replace(tzinfo=datetime.timezone.utc) if d.tzinfo is None else d.astimezone(datetime.timezone.utc)


def _parse_now(now):
    import datetime
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if isinstance(now, datetime.datetime):
        return now if now.tzinfo else now.replace(tzinfo=datetime.timezone.utc)
    d = _parse_utc(str(now))
    if d is None:   # YYYY-MM-DD
        d = datetime.datetime.combine(datetime.date.fromisoformat(str(now)[:10]), datetime.time(),
                                      tzinfo=datetime.timezone.utc)
    return d


def snapshot_block(taken_utc=None, copied_from=None, raw=None, now=None):
    """Provenance of the book snapshot, always present in portfolio_context.json:
    {taken_utc, source: live | copied_from:<run> | unknown, age_hours, age_days, stale, banner?, taken}.
    `taken_utc` (the --taken-utc flag) wins; else a full-timestamp field in the raw pull; else unknown.
    stale: copied, unknown, or older than 24 hours. `taken` is the legacy as_of date."""
    import datetime
    now_dt = _parse_now(now)
    raw = raw if isinstance(raw, dict) else {}
    taken = _parse_utc(taken_utc)
    if taken_utc and taken is None:
        raise ValueError(f"--taken-utc must be an ISO-8601 UTC timestamp with a time, got {taken_utc!r}")
    if taken is None:
        for k in RAW_TS_KEYS:
            taken = _parse_utc(raw.get(k))
            if taken:
                break
    if copied_from:
        source = f"copied_from:{copied_from}"
    elif taken is not None:
        source = "live"
    else:
        source = "unknown"
    as_of = raw.get("as_of")
    age_hours = age_days = None
    if taken is not None:
        age_hours = max(0.0, round((now_dt - taken).total_seconds() / 3600.0, 2))
        age_days = max(0, (now_dt.date() - taken.date()).days)
    else:
        try:
            age_days = max(0, (now_dt.date() - datetime.date.fromisoformat(str(as_of)[:10])).days)
        except (TypeError, ValueError):
            pass
    stale = source != "live" or age_hours > STALE_SNAPSHOT_HOURS
    info = {"taken_utc": taken.strftime("%Y-%m-%dT%H:%M:%SZ") if taken else None, "source": source,
            "age_hours": age_hours, "age_days": age_days, "stale": stale, "taken": as_of}
    if copied_from:
        info["banner"] = (f"STALE BOOK SNAPSHOT (copied from {copied_from}): "
                          "re-pull positions before sizing any BUY")
    elif source == "unknown":
        info["banner"] = "BOOK SNAPSHOT PROVENANCE UNKNOWN: pass --taken-utc or --copied-from"
    elif stale:
        info["banner"] = (f"STALE BOOK SNAPSHOT ({age_hours:g} hours old): "
                          "re-pull positions before sizing any BUY")
    return info


def update_history(run_dir, trades, live, root):
    """Add a live pull's new fills to portfolio_data/. Reported, never fatal: the snapshot does not depend on it."""
    runs = os.path.realpath(os.path.join(root, "theses")) + os.sep
    if not (live and trades and os.path.realpath(run_dir).startswith(runs)):
        return {"status": "skipped", "note": "only a live pull with --trades, for a run under theses/, updates the history"}
    try:
        import perf_store
        return perf_store.add_trades(trades)
    except Exception as ex:
        return {"status": "failed", "note": f"{type(ex).__name__}: {ex}"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--raw", default=None)
    ap.add_argument("--orders", default=None, help="JSON file of standing orders for the scorecard")
    ap.add_argument("--copied-from", default=None,
                    help="run folder this ibkr_raw.json was copied from (the pull was NOT made for this run)")
    ap.add_argument("--taken-utc", default=None,
                    help="ISO-8601 UTC time of the broker pull, e.g. 2099-01-01T09:30:00Z (snapshot.source 'live'; "
                         "with --copied-from, the time of the ORIGINAL pull)")
    ap.add_argument("--now", default=None, help="YYYY-MM-DD or ISO-8601 timestamp used for the snapshot age "
                    "(default: now, UTC)")
    ap.add_argument("--trades", action="append", default=None,
                    help="trade_history.json (repeatable): counts the buy orders in the snapshot's ISO week "
                         "for the policy's weekly buy-ticket reading; without it that reading is UNKNOWN")
    ap.add_argument("--orders-raw", default=None,
                    help="saved get_account_orders result (default: <run_dir>/ibkr_orders.json when it exists)")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--decisions", default=os.path.join(root, "decisions"))
    ap.add_argument("--log", default=os.path.join(root, "DECISION_LOG.md"))
    ap.add_argument("--no-decisions", action="store_true",
                    help="skip differs_from_last_decision (no decision entries loaded)")
    ap.add_argument("--no-history", action="store_true", help="do not add new fills to portfolio_data/")
    a = ap.parse_args()

    raw_path = a.raw or os.path.join(a.run_dir, "ibkr_raw.json")
    raw = json.load(open(raw_path))
    orders = json.load(open(a.orders)) if a.orders else None
    prior = None
    prior_path = os.path.join(a.run_dir, "prior_readings.json")
    if os.path.exists(prior_path):
        prior = json.load(open(prior_path))

    n_buys, buys_note = None, "no fills supplied"
    if a.trades:
        try:
            import trade_stats
            seen, fills = set(), []
            for p in a.trades:
                for t in trade_stats.load(p):
                    tid = t.get("trade_id")
                    if tid is not None and tid in seen:
                        continue
                    seen.add(tid)
                    fills.append(t)
            n_buys, buys_note = policy_mod.buy_orders_in_week(fills, str(raw["as_of"])[:10])
        except Exception as ex:
            n_buys, buys_note = None, f"trade file could not be read ({type(ex).__name__}: {ex})"

    orders_raw, orders_gap = None, None
    op = a.orders_raw or os.path.join(a.run_dir, "ibkr_orders.json")
    if a.orders_raw or os.path.exists(op):
        try:
            with open(op, encoding="utf-8") as fh:
                orders_raw = json.load(fh)
        except (OSError, ValueError) as ex:
            orders_gap = f"orders file {os.path.basename(op)} could not be read ({type(ex).__name__}: {ex})"
    decisions = None
    if not a.no_decisions:
        try:
            from adherence import load_entries
            decisions = load_entries(a.log, a.decisions)
        except Exception:
            decisions = None

    ctx = build(raw, orders=orders, prior_readings=prior, buy_orders_this_week=n_buys,
                buy_orders_note=buys_note, orders_raw=orders_raw, decisions=decisions)
    if orders_gap:
        ctx["working_orders"] = {"read": False, "count": None, "orders": None, "gaps": [orders_gap],
                                 "note": "orders not read: " + orders_gap}
    ctx["snapshot"] = snapshot_block(a.taken_utc, a.copied_from, raw, a.now)
    ctx["source"] = ("IBKR connector (live)" if ctx["snapshot"]["source"] == "live" else
                     f"IBKR connector (copied from {a.copied_from})" if a.copied_from else
                     "IBKR connector (snapshot provenance unknown)")

    json.dump(ctx, open(os.path.join(a.run_dir, "portfolio_context.json"), "w"), indent=1)

    legs = [{"ticker": r["yahoo"], "gbp": r["gbp"], "cluster": r["cluster"]} for r in ctx["rows"]]
    json.dump({"nav": ctx["nav"], "cash": ctx["cash"], "rows": legs},
              open(os.path.join(a.run_dir, "portfolio_context_norm.json"), "w"), indent=1)
    # systemic_tail._load_universe needs the `positions` key.
    json.dump({"nav": ctx["nav"], "cash": ctx["cash"], "positions": legs},
              open(os.path.join(a.run_dir, "book_pca.json"), "w"), indent=1)

    history = {"status": "skipped", "note": "--no-history"} if a.no_history else update_history(
        a.run_dir, a.trades, ctx["snapshot"]["source"] == "live", root)

    print(json.dumps({
        "nav": ctx["nav"], "cash_pct": round(100 * ctx["cash_pct"], 2), "n": ctx["n_positions"],
        "equity_gbp": ctx["equity_gbp"],
        "recon_pct": round(100 * ctx["reconciliation"]["equity_plus_cash_over_nav"], 3),
        "recon_gate": ctx["reconciliation"]["gate"],
        "cash_floor_gate": ctx["cash_rule"]["floor_gate"],
        "cash_ceiling_gate": ctx["cash_rule"]["ceiling_gate"],
        "ai_pct": round(100 * ctx["ai_cluster_pct"], 2),
        "ai_pct_incl_pending": round(100 * ctx["ai_cluster_pct_incl_pending"], 2),
        "ai_cap_breached_incl_pending": ctx["ai_cap_breached_incl_pending"],
        "ai_floor_gate": ctx["ai_cluster_rule"]["floor_gate"],
        "ai_ceiling_gate": ctx["ai_cluster_rule"]["ceiling_gate"],
        "ai_headroom_to_cap_gbp": ctx["ai_cluster_rule"]["headroom_to_ceiling_gbp"],
        "ai_names": ctx["ai_cluster_names"],
        "gold_sleeve_pct": round(100 * ctx["gold_sleeve_rule"]["sleeve_pct_nav"], 2),
        "gold_bullion_pct_of_sleeve": round(100 * (ctx["gold_sleeve_rule"]["bullion_pct_of_sleeve"] or 0), 2),
        "gold_floor_gate": ctx["gold_sleeve_rule"]["floor_gate"],
        "gold_size_gate": ctx["gold_sleeve_rule"]["size_gate"],
        "gold_bullion_gate": ctx["gold_sleeve_rule"]["bullion_gate"],
        "memory_basket_pct": round(100 * ctx["memory_basket_rule"]["pct_nav"], 2),
        "memory_basket_gate": ctx["memory_basket_rule"]["gate"],
        "clusters": {k: round(100 * v["weight"], 2) for k, v in
                     sorted(ctx["clusters"].items(), key=lambda kv: -kv[1]["weight"])},
        "execution": {s["ticker"]: s["status"] for s in ctx["execution_scorecard"]},
        "execution_record": ctx["execution_summary"]["record"],
        "drawdown_from_peak_pct": round(100 * ctx["drawdown"]["pct"], 2),
        "unclassified": ctx["classification"]["unclassified"],
        "pending_classification": [p["ticker"] for p in ctx["classification"]["pending"]],
        "snapshot": ctx["snapshot"],
        "history": history,
    }, indent=1))


if __name__ == "__main__":
    main()
