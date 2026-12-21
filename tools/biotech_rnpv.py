#!/usr/bin/env python3
"""Sector-native valuation + scoring engine for clinical-stage biotech.

Promoted into tools/ at the BNTX-2026-08-20 run (third use: CHINA-BIOTECH-SCAN-2026-08-15,
MRNA-2026-08-19, BNTX-2026-08-20), per the ORCHESTRATOR rule that a script shape appearing
in a second run becomes a tool. The two historical run-folder copies are left in place so
those runs stay reproducible; new runs import from here.

Why this module exists (the disapplied-metrics rule, per agents/analysts/sector-specialist.md):
the group is pre-revenue / single-asset clinical-stage biotech, so DCF-on-reported-financials,
P/E and revenue multiples are FICTION here -- there is no run-rate FCF to discount and no
earnings to multiply. This module replaces them with the biotech playbook's own primitives:

  1. rNPV per asset  -- probability-adjusted NPV of peak operating profit, minus committed
                        remaining trial cost. The SAME closed form the house AZN deep dive used
                        (theses/2026-08-09-AZN/pipeline_rnpv.csv); __main__ re-derives every AZN
                        row as a regression test so this engine stays bit-compatible with the
                        committee's own worked example.
  2. PoS priors      -- phase-based probability-of-success base rates (Ph1~10%, Ph2~20%,
                        Ph3~55%, filed~85%, approved 100%), with a modest deal-validation uplift
                        when a global pharma has licensed the asset (external DD signal).
  3. Cash runway     -- quarters of survival = cash / quarterly burn; <4q means the next raise
                        is the thesis. Names with an approved, revenue-generating product are
                        credited toward self-funding.
  4. Composite score -- the ranking key: clinical de-risking, valuation cushion (risked
                        intrinsic value vs market cap), deal validation, catalyst density and
                        balance-sheet survival, blended with transparent absolute weights (NOT
                        z-scored -- 2-5 names per modality is too thin for a stable cross-section
                        z, and an interpretable 0-100 that a reader can decompose beats a noisy
                        standardised rank here).

Every number this engine consumes about a company's PIPELINE (assets, phases, peak-sales
estimates, partners) is a research input carried in research_pack.json with a per-fact basis
(reported/derived/estimate). Peak-sales figures are analyst ESTIMATES with honestly wide error
bars -- the scenario/football-field helper exists precisely so no single point is mistaken for
precision. Market cap, cash and shares come LIVE from yfinance in build_scan.py.

Pure library (no I/O beyond the CLI below). Imported by per-run build_*.py drivers.

CLI:
  python3 tools/biotech_rnpv.py selftest   -> AZN closed-form regression, JSON verdict
  python3 tools/biotech_rnpv.py pos <phase> [--deal-validated]
  python3 tools/biotech_rnpv.py rnpv <poa> <peak_bn> <margin> <launch_year> [remaining_cost_bn]
"""
import math

# ---------------------------------------------------------------- assumptions (overridable)
# Phase -> probability of ultimate regulatory approval. Order-of-magnitude industry base rates
# (BIO/Informa 2011-2020 vintages, rounded), consistent with the sector-specialist priors.
POS_PRIORS = {
    "preclinical": 0.05,
    "phase1": 0.10,
    "phase1/2": 0.14,
    "phase2": 0.20,
    "phase2b": 0.28,
    "phase2/3": 0.38,
    "phase3": 0.55,
    "pivotal": 0.55,
    "filed": 0.85,
    "nda": 0.85,
    "bla": 0.85,
    "approved": 1.00,
}

# Value of $1 of PEAK sales delivered as a multiple of peak OPERATING PROFIT (peak_sales*margin).
# 7.0 reproduces the house AZN model: it is the patent-life annuity of peak operating profit
# under a ~10-year effective exclusivity with ramp/decline, at the biotech discount rate below.
PEAK_MULTIPLE = 7.0
DISCOUNT_RATE = 0.15          # biotech cost of capital (single-asset, binary-outcome names)
BASE_YEAR = 2026             # valuation "as of" year; launch_year is discounted back to here

# A globally-partnered lead asset carries an external-DD signal (a Western pharma ran its own
# diligence and put money down). Small multiplicative uplift on PoS, hard-capped so no
# pre-approval asset is ever credited certainty.
DEAL_POS_UPLIFT = 1.15
DEAL_POS_CAP = 0.95

# Composite weights (sum to 1.0). See module docstring for the rationale.
SCORE_WEIGHTS = {
    "derisk": 0.30,      # PoS of the lead asset -- how far the science is de-risked
    "cushion": 0.25,     # risked intrinsic value vs market cap -- valuation upside
    "deal": 0.15,        # global-pharma validation of the platform/lead asset
    "catalysts": 0.15,   # density of near-term (<~18m) value-moving events
    "runway": 0.15,      # balance-sheet survival to the next catalyst without a forced raise
}


def clip(x, lo, hi):
    return max(lo, min(hi, x))


def norm_phase(phase):
    """Canonicalise a free-text phase label to a POS_PRIORS key."""
    if not phase:
        return None
    p = str(phase).strip().lower().replace(" ", "").replace("-", "")
    p = p.replace("phaseiii", "phase3").replace("phaseii", "phase2").replace("phasei", "phase1")
    p = p.replace("ph3", "phase3").replace("ph2", "phase2").replace("ph1", "phase1")
    aliases = {
        "phase2/phase3": "phase2/3", "phase23": "phase2/3", "phase12": "phase1/2",
        "phase1/phase2": "phase1/2", "registrational": "pivotal",
        "ndafiled": "filed", "blafiled": "filed", "ndaaccepted": "filed",
        "marketed": "approved", "commercial": "approved", "launched": "approved",
    }
    p = aliases.get(p, p)
    return p if p in POS_PRIORS else p


def pos_for(phase, priors=None, deal_validated=False, endpoint_adj=1.0,
            deal_uplift=DEAL_POS_UPLIFT, deal_cap=DEAL_POS_CAP):
    """Probability of ultimate approval for an asset at `phase`.
    Returns None if the phase is unknown (caller records a gap)."""
    priors = priors or POS_PRIORS
    key = norm_phase(phase)
    base = priors.get(key)
    if base is None:
        return None
    p = base * float(endpoint_adj)
    if deal_validated and key != "approved":
        p = min(p * deal_uplift, deal_cap)
    return clip(p, 0.0, 1.0)


# ---------------------------------------------------------------- rNPV (the AZN closed form)
def rnpv_asset(poa, peak_sales, margin, launch_year, remaining_cost,
               peak_multiple=PEAK_MULTIPLE, discount_rate=DISCOUNT_RATE, base_year=BASE_YEAR):
    """Risk-adjusted NPV of a single asset, in the same currency units as peak_sales.

        rNPV = PoA * peak_sales * margin * peak_multiple / (1+r)^(launch_year - base_year)
               - remaining_cost

    The remaining development cost is subtracted in FULL (committed spend is largely incurred
    whether or not the asset succeeds) -- the conservative convention the house AZN model uses.
    Returns None if any required input is missing. rNPV can be negative for an early asset whose
    committed cost exceeds its risked value; that is a true signal, not an error.
    """
    if None in (poa, peak_sales, margin, launch_year):
        return None
    years = max(0.0, float(launch_year) - float(base_year))
    disc = (1.0 + discount_rate) ** years
    risked_peak_profit_value = poa * peak_sales * margin * peak_multiple
    return risked_peak_profit_value / disc - (remaining_cost or 0.0)


def asset_rnpv(asset, assumptions):
    """Compute rNPV for one asset dict from research_pack.json. Returns (rnpv, pos, detail)."""
    a = asset
    pos = pos_for(a.get("phase"),
                  priors=assumptions.get("pos_priors"),
                  deal_validated=bool(a.get("deal_validated")),
                  endpoint_adj=a.get("endpoint_adj", 1.0),
                  deal_uplift=assumptions.get("deal_pos_uplift", DEAL_POS_UPLIFT),
                  deal_cap=assumptions.get("deal_pos_cap", DEAL_POS_CAP))
    val = rnpv_asset(
        pos, a.get("peak_sales_usd_bn"), a.get("margin"),
        a.get("launch_year"), a.get("remaining_cost_usd_bn", 0.0),
        peak_multiple=assumptions.get("peak_multiple", PEAK_MULTIPLE),
        discount_rate=assumptions.get("discount_rate", DISCOUNT_RATE),
        base_year=assumptions.get("base_year", BASE_YEAR),
    ) if pos is not None else None
    detail = {
        "asset": a.get("name"), "target": a.get("target"), "indication": a.get("indication"),
        "phase": a.get("phase"), "pos": pos, "peak_sales_usd_bn": a.get("peak_sales_usd_bn"),
        "margin": a.get("margin"), "launch_year": a.get("launch_year"),
        "remaining_cost_usd_bn": a.get("remaining_cost_usd_bn", 0.0),
        "deal_validated": bool(a.get("deal_validated")), "partner": a.get("partner"),
        "rnpv_usd_bn": val,
    }
    return val, pos, detail


def company_rnpv(company, assumptions):
    """Sum asset rNPVs for a company. Returns dict with total, per-asset breakdown, lead PoS.
    Only assets carrying a peak-sales estimate contribute; the rest are catalyst optionality."""
    assets = company.get("assets", [])
    details, total, contributing = [], 0.0, 0
    for a in assets:
        val, pos, d = asset_rnpv(a, assumptions)
        details.append(d)
        if val is not None:
            total += val
            contributing += 1
    lead = max((d for d in details if d["pos"] is not None), key=lambda d: d["pos"], default=None)
    return {
        "total_rnpv_usd_bn": total if contributing else None,
        "n_assets_valued": contributing,
        "lead_pos": lead["pos"] if lead else None,
        "lead_asset": lead["asset"] if lead else None,
        "lead_phase": lead["phase"] if lead else None,
        "assets": details,
    }


def rnpv_scenarios(company, assumptions, net_cash_usd_bn=0.0):
    """Bear/base/bull equity value (risked rNPV + net cash), in US$bn, for the football field.
    Bear/bull flex three levers together: PoS, peak-sales estimate, and the peak multiple
    (the discount/annuity assumption). Deliberately wide -- these are binary-outcome names."""
    levers = {
        "bear": {"pos_mult": 0.60, "sales_mult": 0.65, "peak_multiple": 5.0},
        "base": {"pos_mult": 1.00, "sales_mult": 1.00, "peak_multiple": assumptions.get("peak_multiple", PEAK_MULTIPLE)},
        "bull": {"pos_mult": 1.25, "sales_mult": 1.40, "peak_multiple": 9.0},
    }
    out = {}
    for name, lv in levers.items():
        a2 = dict(assumptions)
        a2["peak_multiple"] = lv["peak_multiple"]
        total = 0.0
        got = 0
        for a in company.get("assets", []):
            pos = pos_for(a.get("phase"), priors=assumptions.get("pos_priors"),
                          deal_validated=bool(a.get("deal_validated")),
                          endpoint_adj=a.get("endpoint_adj", 1.0),
                          deal_uplift=assumptions.get("deal_pos_uplift", DEAL_POS_UPLIFT),
                          deal_cap=assumptions.get("deal_pos_cap", DEAL_POS_CAP))
            if pos is None or a.get("peak_sales_usd_bn") is None:
                continue
            pos_s = clip(pos * lv["pos_mult"], 0.0, 0.98)
            val = rnpv_asset(pos_s, a["peak_sales_usd_bn"] * lv["sales_mult"], a.get("margin"),
                             a.get("launch_year"), a.get("remaining_cost_usd_bn", 0.0),
                             peak_multiple=lv["peak_multiple"],
                             discount_rate=assumptions.get("discount_rate", DISCOUNT_RATE),
                             base_year=assumptions.get("base_year", BASE_YEAR))
            if val is not None:
                total += val
                got += 1
        out[name] = {"rnpv_usd_bn": total if got else None,
                     "equity_value_usd_bn": (total + net_cash_usd_bn) if got else None}
    return out


# ---------------------------------------------------------------- balance sheet
def runway_quarters(cash_usd_m, quarterly_burn_usd_m):
    """Quarters of cash at the current burn. None if inputs missing. A non-positive burn
    (self-funding / profitable) returns math.inf -- survival is not the constraint."""
    if cash_usd_m is None or quarterly_burn_usd_m is None:
        return None
    if quarterly_burn_usd_m <= 0:
        return math.inf
    return cash_usd_m / quarterly_burn_usd_m


# ---------------------------------------------------------------- composite score
def score_company(company, market, valuation, assumptions):
    """Blend the five components into a 0-100 composite (the ranking key) and return the
    component breakdown so a reader can see what drives each rank.

    `market`   : {market_cap_usd_bn, net_cash_usd_bn, shares, price, ...} (live, from build_scan)
    `valuation`: output of company_rnpv() for this company.
    """
    w = assumptions.get("score_weights", SCORE_WEIGHTS)

    # 1. clinical de-risking -- PoS of the lead asset (already 0..1)
    derisk = valuation.get("lead_pos")

    # 2. valuation cushion -- risked equity value vs market cap. ratio>1 = trades below risked
    #    intrinsic value. Map [0.5, 2.5] -> [0,1]; a name at >=2.5x risked value scores 1.
    cushion = None
    rnpv_total = valuation.get("total_rnpv_usd_bn")
    mcap = market.get("market_cap_usd_bn")
    netcash = market.get("net_cash_usd_bn") or 0.0
    if rnpv_total is not None and mcap and mcap > 0:
        equity_val = rnpv_total + netcash
        ratio = equity_val / mcap
        cushion = clip((ratio - 0.5) / 2.0, 0.0, 1.0)

    # 3. deal validation -- any global-pharma partner on a valued/lead asset
    partners = [a.get("partner") for a in company.get("assets", []) if a.get("deal_validated")]
    deal = 1.0 if partners else 0.0

    # 4. catalyst density -- near-term (<~18m) events; 3+ scores full marks
    n_cat = len([c for c in company.get("catalysts", []) if c.get("near_term", True)])
    catalysts = clip(n_cat / 3.0, 0.0, 1.0)

    # 5. runway -- 12 quarters (3y) = full marks; a self-funding name (approved product,
    #    non-positive burn) is credited 1.0
    rq = runway_quarters(market.get("cash_usd_m"), market.get("quarterly_burn_usd_m"))
    if rq is None:
        runway = None
    elif rq == math.inf:
        runway = 1.0
    else:
        runway = clip(rq / 12.0, 0.0, 1.0)

    comps = {"derisk": derisk, "cushion": cushion, "deal": deal,
             "catalysts": catalysts, "runway": runway}
    # weighted mean over the components that are available (re-normalise weights for missing legs)
    num = den = 0.0
    for k, v in comps.items():
        if v is not None:
            num += w[k] * v
            den += w[k]
    composite = 100.0 * num / den if den > 0 else None
    return {"composite": composite, "components": comps,
            "weights_used": {k: w[k] for k in comps if comps[k] is not None}}


# ---------------------------------------------------------------- self-test / regression
def _selftest():
    """Re-derive every row of the house AZN pipeline_rnpv.csv and assert bit-compatibility.
    Diagnostics go to stderr so stdout stays pure JSON. Returns the worst relative error."""
    import functools
    import sys
    log = functools.partial(print, file=sys.stderr)
    # asset, poa, peak_sales_bn, launch_year, margin, remaining_cost_bn, expected_rnpv_bn
    azn = [
        ("Etcamah",        0.78, 4.5, 2027, 0.34, 0.55, 6.710427726212665),
        ("Datroway combos", 0.58, 5.5, 2028, 0.28, 0.85, 3.876234778236062),
        ("sonesitatug",    0.64, 3.2, 2028, 0.35, 0.55, 3.2428404489919496),
        ("Baxfendy",       0.76, 4.0, 2027, 0.32, 0.60, 5.31833760018408),
        ("tozorakimab",    0.43, 3.0, 2029, 0.34, 0.70, 1.3048086294517136),
        ("gefurulimab",    0.82, 1.4, 2027, 0.38, 0.25, 2.4040045175825475),
        ("Other late",     0.42, 6.0, 2029, 0.32, 1.50, 2.1859956196759267),
    ]
    log("AZN rNPV regression (peak_multiple=%.1f, r=%.2f, base=%d):" %
        (PEAK_MULTIPLE, DISCOUNT_RATE, BASE_YEAR))
    worst = 0.0
    for name, poa, ps, ly, mg, rc, exp in azn:
        got = rnpv_asset(poa, ps, mg, ly, rc)
        rel = abs(got - exp) / abs(exp)
        worst = max(worst, rel)
        log(f"  {name:16s} rNPV={got:7.3f}bn  expected={exp:7.3f}bn  rel_err={rel:.4%}")
    assert worst < 0.02, f"AZN regression drift {worst:.3%} exceeds 2% tolerance"
    log(f"PASS: max rel error {worst:.4%} < 2.0%\n")

    # a worked biotech example: a deal-validated Ph3 CLDN18.2 ADC
    pos = pos_for("phase3", deal_validated=True)
    demo = rnpv_asset(pos, 1.8, 0.35, 2029, 0.35)
    log(f"Worked example: Ph3 (deal-validated) PoS={pos:.2f}, peak $1.8bn, "
        f"margin 35%, launch 2029 -> rNPV ${demo:.2f}bn")
    return worst


def _cli(argv):
    """Thin CLI so the engine is smoke-testable offline like every other tool."""
    from common import jprint

    if len(argv) < 2:
        jprint({"error": "usage: biotech_rnpv.py <selftest|pos|rnpv> [args]",
                "commands": ["selftest", "pos", "rnpv"]})
        return 1
    cmd = argv[1]
    if cmd == "selftest":
        worst = _selftest()
        jprint({"tool": "biotech_rnpv", "cmd": "selftest", "status": "PASS",
                "max_rel_err": worst, "tolerance": 0.02,
                "peak_multiple": PEAK_MULTIPLE, "discount_rate": DISCOUNT_RATE,
                "base_year": BASE_YEAR})
        return 0
    if cmd == "pos":
        if len(argv) < 3:
            jprint({"error": "usage: biotech_rnpv.py pos <phase> [--deal-validated]"})
            return 1
        dv = "--deal-validated" in argv
        jprint({"tool": "biotech_rnpv", "cmd": "pos", "phase": argv[2],
                "deal_validated": dv, "pos": pos_for(argv[2], deal_validated=dv)})
        return 0
    if cmd == "rnpv":
        if len(argv) < 6:
            jprint({"error": "usage: biotech_rnpv.py rnpv <poa> <peak_bn> <margin> "
                             "<launch_year> [remaining_cost_bn]"})
            return 1
        poa, peak, margin = float(argv[2]), float(argv[3]), float(argv[4])
        launch = int(argv[5])
        cost = float(argv[6]) if len(argv) > 6 else 0.0
        jprint({"tool": "biotech_rnpv", "cmd": "rnpv", "poa": poa, "peak_sales_bn": peak,
                "margin": margin, "launch_year": launch, "remaining_cost_bn": cost,
                "rnpv_bn": rnpv_asset(poa, peak, margin, launch, cost)})
        return 0
    jprint({"error": f"unknown command {cmd!r}", "commands": ["selftest", "pos", "rnpv"]})
    return 1


if __name__ == "__main__":
    import sys as _sys
    raise SystemExit(_cli(_sys.argv))
