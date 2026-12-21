"""Deep-profile extras from DATA, not from a per-run script: charts, tunable notebook, PDF.

Fifteen runs each carried their own `_build_deep.py` (and six a `_val_deep.py`): the same
matplotlib charts, the same notebook and PDF calls, with the levels, scenarios and paragraphs
typed into the code. ORCHESTRATOR.md says a script shape that appears twice is promoted into
tools/. This is that promotion: everything that differed between those scripts is now a small
JSON file in the run folder, `deep_spec.json`, and nothing bespoke is left to copy.

  python deep_report.py <run_dir> --init          write a deep_spec.json template to fill in
  python deep_report.py <run_dir> [--spec FILE] [--no-pdf] [--no-notebook]

deep_spec.json:
  {"ticker": "ENR.DE", "title": "ENR (Siemens Energy)", "date": "2026-11-11", "dec_id": "DEC-...",
   "spot": 130.14, "currency": "EUR", "hurdle": 0.12,
   "summary": "WAIT-FOR: 0% at EUR130.14 ...",
   "scenarios": [{"name": "bull", "p": 0.25, "target": 175, "note": "..."}, ...],      # p sums to 1
   "levels": [{"label": "T1 <=122", "price": 122, "kind": "entry"}, ...],              # entry|stop|ref
   "anchors": {"three-stage DCF": [135, 170], "peer multiple": [120, 150]},            # football field
   "tables": [{"title": "Hard call ladder", "rows": [["Rung", "Price"], ["T1", "<=122"]]}],
   "sections": [{"heading": "Angle 1", "text": "..."}]}

Outputs (under the run folder): charts/price_levels.png, charts/scenarios.png,
charts/football_field.png, <ID>_model.ipynb (every assumption in the first code cell),
charts/<ID>_thesis.pdf. Prices come from the run's own prices.csv when present (offline and
reproducible), else common.yf_history. Charts are matplotlib, so nothing needs a browser or a CDN.
"""
import argparse
import json
import os
import re

from common import jprint, main_guard
from sotp_report import build_notebook, build_pdf, football_field_rows

KIND_COLOR = {"entry": "#2e7d32", "stop": "#c62828", "ref": "#6b7280"}
INK, ACCENT = "#14171C", "#1f4e79"

TEMPLATE = {
    "ticker": "<YAHOO SYMBOL>", "title": "<Name (TICKER)>", "date": "<YYYY-MM-DD>", "dec_id": None,
    "spot": 0.0, "currency": "<CCY>", "hurdle": 0.12, "summary": "<the hard call, one paragraph>",
    "scenarios": [{"name": "bull", "p": 0.25, "target": 0.0, "note": ""},
                  {"name": "base", "p": 0.50, "target": 0.0, "note": ""},
                  {"name": "bear", "p": 0.25, "target": 0.0, "note": ""}],
    "levels": [{"label": "<T1 <= x>", "price": 0.0, "kind": "entry"}, {"label": "<stop>", "price": 0.0, "kind": "stop"}],
    "anchors": {"<method>": [0.0, 0.0]},
    "tables": [{"title": "<Hard call ladder>", "rows": [["Rung", "Price", "Size", "Condition"]]}],
    "sections": [{"heading": "<Angle 1>", "text": "<paragraph>"}],
}


def validate_spec(spec):
    """-> list of error strings."""
    errs = []
    for k in ("ticker", "title", "spot", "currency", "scenarios"):
        if spec.get(k) in (None, "", []):
            errs.append(f"missing {k}")
    if any(isinstance(v, str) and v.startswith("<") for v in (spec.get("ticker"), spec.get("title"), spec.get("currency"))):
        errs.append("template placeholders are still in place")
    spot = spec.get("spot")
    if not isinstance(spot, (int, float)) or isinstance(spot, bool) or spot <= 0:
        errs.append("spot must be a positive number")
    sc = spec.get("scenarios") or []
    if sc:
        if any(not isinstance(s.get("p"), (int, float)) or not isinstance(s.get("target"), (int, float)) or not s.get("name")
               for s in sc):
            errs.append("every scenario needs name, p and target")
        else:
            tot = sum(s["p"] for s in sc)
            if abs(tot - 1.0) > 0.01:
                errs.append(f"scenario probabilities sum to {tot:.3f}, not 1")
            if any(s["target"] <= 0 for s in sc):
                errs.append("scenario targets must be positive")
    for lv in spec.get("levels") or []:
        if not isinstance(lv.get("price"), (int, float)) or lv.get("kind", "ref") not in KIND_COLOR:
            errs.append(f"level {lv.get('label')!r}: needs a numeric price and kind in entry|stop|ref")
    for name, band in (spec.get("anchors") or {}).items():
        if not (isinstance(band, (list, tuple)) and len(band) == 2 and all(isinstance(x, (int, float)) for x in band)
                and band[0] <= band[1]):
            errs.append(f"anchor {name!r} must be [low, high]")
    return errs


def expected_value(spec):
    """{ev, ev_vs_spot_pct, hurdle_price, rows} from the scenario tree."""
    spot = spec["spot"]
    rows = [{"name": s["name"], "p": s["p"], "target": s["target"],
             "return_pct": 100.0 * (s["target"] / spot - 1.0), "note": s.get("note", "")} for s in spec["scenarios"]]
    ev = sum(s["p"] * s["target"] for s in spec["scenarios"])
    hurdle = spec.get("hurdle")
    return {"ev": ev, "ev_vs_spot_pct": 100.0 * (ev / spot - 1.0),
            "hurdle_price": ev / (1.0 + hurdle) if hurdle is not None else None, "rows": rows}


def load_prices(run_dir, ticker, fetch=None):
    """Close series: the run's prices.csv when it exists, else `fetch(ticker)` (yf_history)."""
    import pandas as pd
    p = os.path.join(run_dir, "prices.csv")
    if os.path.isfile(p):
        df = pd.read_csv(p, index_col=0)
        df.index = pd.to_datetime(df.index, utc=True, errors="coerce").tz_localize(None)
        col = "Close" if "Close" in df.columns else df.columns[0]
        return df[col].dropna().tail(504), "prices.csv"
    if fetch is None:
        from common import yf_history
        fetch = lambda t: yf_history(t, period="2y")["Close"]
    return fetch(ticker).dropna(), "yf_history"


def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    return plt


def _save(plt, fig, path):
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path


def chart_price_levels(spec, closes, path):
    plt = _plt()
    fig, ax = plt.subplots(figsize=(9, 4.2))
    ax.plot(closes.index, closes.values, color=ACCENT, lw=1.5, label=f"{spec['ticker']} close ({spec['currency']})")
    for lv in spec.get("levels") or []:
        col = KIND_COLOR[lv.get("kind", "ref")]
        ax.axhline(lv["price"], color=col, lw=1, ls="--")
        ax.annotate(lv["label"], (closes.index[0], lv["price"]), xytext=(4, 3), textcoords="offset points",
                    fontsize=8, color=col)
    ax.set_title(f"{spec['title']}: price and decision levels")
    ax.legend(loc="upper left", fontsize=8, frameon=False)
    ax.grid(alpha=0.25)
    return _save(plt, fig, path)


def chart_scenarios(spec, ev, path):
    plt = _plt()
    fig, ax = plt.subplots(figsize=(9, 3.6))
    rows = ev["rows"]
    cols = ["#2e7d32" if r["target"] >= spec["spot"] else "#c62828" for r in rows]
    ax.bar([f"{r['name']}\np={r['p']:.0%}" for r in rows], [r["target"] for r in rows], color=cols, width=0.55)
    for i, r in enumerate(rows):
        ax.annotate(f"{r['target']:g} ({r['return_pct']:+.0f}%)", (i, r["target"]), ha="center", va="bottom", fontsize=9)
    ax.axhline(spec["spot"], color=INK, lw=1, label=f"spot {spec['spot']:g}")
    ax.axhline(ev["ev"], color=ACCENT, lw=1, ls="--", label=f"probability-weighted {ev['ev']:.1f} ({ev['ev_vs_spot_pct']:+.1f}%)")
    ax.set_ylabel(spec["currency"])
    ax.set_title("Scenario tree")
    ax.legend(fontsize=8, frameon=False)
    return _save(plt, fig, path)


def chart_football_field(spec, path):
    plt = _plt()
    rows = football_field_rows({k: tuple(v) for k, v in spec["anchors"].items()}, spec["spot"])
    fig, ax = plt.subplots(figsize=(9, 0.55 * len(rows) + 1.6))
    for i, r in enumerate(rows):
        ax.barh(i, r["hi"] - r["lo"], left=r["lo"], color=ACCENT, alpha=0.75, height=0.5)
        ax.annotate(f"{r['lo']:g} - {r['hi']:g}", (r["hi"], i), xytext=(5, 0), textcoords="offset points", va="center", fontsize=8)
    ax.axvline(spec["spot"], color=INK, lw=1.2, label=f"spot {spec['spot']:g}")
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels([r["label"] for r in rows], fontsize=9)
    ax.invert_yaxis()
    ax.set_xlabel(spec["currency"])
    ax.set_title("Valuation ranges by method (not averaged)")
    ax.legend(fontsize=8, frameon=False)
    return _save(plt, fig, path)


def notebook_sources(spec):
    """(params_src, model_src, cells): every assumption sits in the first code cell."""
    scen = ",\n".join(f"    {s['name']!r}: {{'p': {s['p']!r}, 'target': {s['target']!r}}}" for s in spec["scenarios"])
    levels = ",\n".join(f"    {lv['label']!r}: {lv['price']!r}" for lv in spec.get("levels") or [])
    params = (f"SPOT = {spec['spot']!r}          # {spec['currency']}\n"
              f"HURDLE = {spec.get('hurdle', 0.12)!r}        # required return over the horizon\n"
              f"SCENARIOS = {{\n{scen}\n}}\n"
              f"LEVELS = {{\n{levels}\n}}\n")
    model = ("total_p = sum(s['p'] for s in SCENARIOS.values())\n"
             "assert abs(total_p - 1.0) < 0.01, f'probabilities sum to {total_p:.3f}'\n"
             "ev = sum(s['p'] * s['target'] for s in SCENARIOS.values())\n"
             "var = sum(s['p'] * (s['target'] / SPOT - ev / SPOT) ** 2 for s in SCENARIOS.values())\n"
             "print(f'probability-weighted value {ev:.2f}  ({100 * (ev / SPOT - 1):+.1f}% vs spot)')\n"
             "print(f'price at which the hurdle is met: {ev / (1 + HURDLE):.2f}')\n"
             "print(f'scenario return volatility: {100 * var ** 0.5:.1f}%')\n")
    cells = [("markdown", "## 3. Each level against the tree"),
             ("code", "for name, px in [('spot', SPOT)] + list(LEVELS.items()):\n"
                      "    print(f'{name:<28} {px:>9.2f}   return to PW value {100 * (ev / px - 1):+6.1f}%')\n"),
             ("markdown", "## 4. Break-even bear probability\nHow likely must the bear case be before the expected "
                          "return falls to zero, holding the other scenarios' relative odds fixed?"),
             ("code", "names = list(SCENARIOS)\n"
                      "bear = min(names, key=lambda n: SCENARIOS[n]['target'])\n"
                      "rest = [n for n in names if n != bear]\n"
                      "w = sum(SCENARIOS[n]['p'] for n in rest)\n"
                      "up = sum(SCENARIOS[n]['p'] / w * SCENARIOS[n]['target'] for n in rest)\n"
                      "dn = SCENARIOS[bear]['target']\n"
                      "q = (up - SPOT) / (up - dn) if up != dn else float('nan')\n"
                      "print(f'bear probability at which EV = spot: {q:.0%} (assumed {SCENARIOS[bear][\"p\"]:.0%})')\n")]
    return params, model, cells


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build(run_dir, spec, pdf=True, notebook=True, fetch=None):
    errs = validate_spec(spec)
    if errs:
        raise ValueError("deep_spec.json: " + "; ".join(errs))
    charts_dir = os.path.join(run_dir, "charts")
    os.makedirs(charts_dir, exist_ok=True)
    rid = re.sub(r"[^A-Za-z0-9_-]", "_", spec["ticker"].split(".")[0])
    ev = expected_value(spec)
    written, gaps = [], []
    imgs = {}
    try:
        closes, src = load_prices(run_dir, spec["ticker"], fetch)
        imgs["price"] = chart_price_levels(spec, closes, os.path.join(charts_dir, "price_levels.png"))
    except Exception as e:   # a missing price series must not cost the scenario chart or the PDF
        src = None
        gaps.append(f"price chart skipped: {type(e).__name__}: {e}")
    imgs["scenarios"] = chart_scenarios(spec, ev, os.path.join(charts_dir, "scenarios.png"))
    if spec.get("anchors"):
        imgs["field"] = chart_football_field(spec, os.path.join(charts_dir, "football_field.png"))
    written += list(imgs.values())
    if notebook:
        params, model, cells = notebook_sources(spec)
        written.append(build_notebook(os.path.join(run_dir, f"{rid}_model.ipynb"),
                                      f"{spec['title']}: scenario model, {spec.get('date', '')}",
                                      "Tunable companion to THESIS.md. Edit the first code cell and re-run.",
                                      params, model, cells))
    if pdf:
        blocks = [("p", f"<b>{_esc(spec.get('summary', ''))}</b>")]
        tree = [["Scenario", "Probability", f"Target ({spec['currency']})", "Return", "Note"]] + [
            [_esc(r["name"]), f"{r['p']:.0%}", f"{r['target']:g}", f"{r['return_pct']:+.0f}%", _esc(r["note"])] for r in ev["rows"]]
        tree.append(["Probability-weighted", "", f"{ev['ev']:.1f}", f"{ev['ev_vs_spot_pct']:+.1f}%",
                     f"hurdle met at {ev['hurdle_price']:.1f}" if ev["hurdle_price"] else ""])
        blocks += [("h2", "Scenario tree"), ("table", tree), ("image", imgs["scenarios"])]
        if "price" in imgs:
            blocks += [("h2", "Price and decision levels"), ("image", imgs["price"])]
        if "field" in imgs:
            blocks += [("h2", "Valuation ranges"), ("image", imgs["field"])]
        for t in spec.get("tables") or []:
            if t.get("rows"):
                blocks += [("h2", _esc(t.get("title", ""))), ("table", [[_esc(c) for c in row] for row in t["rows"]])]
        for s in spec.get("sections") or []:
            blocks += [("h2", _esc(s.get("heading", ""))), ("p", _esc(s.get("text", "")))]
        blocks.append(("p", "<i>Decision support, not investment advice. The committee specifies orders; the user "
                            "places them. Nothing here was sent to a broker.</i>"))
        sub = " · ".join(x for x in ("Investment committee", spec.get("date"), spec.get("dec_id"), "deep profile") if x)
        written.append(build_pdf(os.path.join(charts_dir, f"{rid}_thesis.pdf"),
                                 f"{spec['title']}: Investment Thesis", sub, blocks))
    rel = lambda p: os.path.relpath(p, run_dir).replace(os.sep, "/")
    return {"run_dir": run_dir, "written": [rel(p) for p in written], "price_source": src,
            "ev": round(ev["ev"], 4), "ev_vs_spot_pct": round(ev["ev_vs_spot_pct"], 2),
            "hurdle_price": round(ev["hurdle_price"], 4) if ev["hurdle_price"] else None, "gaps": gaps or None}


def main():
    ap = argparse.ArgumentParser(description="Deep-profile charts, notebook and PDF from deep_spec.json")
    ap.add_argument("run_dir")
    ap.add_argument("--spec", default=None)
    ap.add_argument("--init", action="store_true", help="write a deep_spec.json template and stop")
    ap.add_argument("--no-pdf", action="store_true")
    ap.add_argument("--no-notebook", action="store_true")
    a = ap.parse_args()
    path = a.spec or os.path.join(a.run_dir, "deep_spec.json")
    if a.init:
        if os.path.exists(path):
            raise ValueError(f"{path} already exists")
        os.makedirs(a.run_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(TEMPLATE, fh, indent=2)
            fh.write("\n")
        jprint({"wrote": path, "next": "fill it in from THESIS.md, then run deep_report.py <run_dir>"})
        return
    if not os.path.isfile(path):
        raise FileNotFoundError(f"{path} not found: run `deep_report.py {a.run_dir} --init` first")
    with open(path, encoding="utf-8") as fh:
        spec = json.load(fh)
    jprint(build(a.run_dir, spec, pdf=not a.no_pdf, notebook=not a.no_notebook))


if __name__ == "__main__":
    main_guard(main)
