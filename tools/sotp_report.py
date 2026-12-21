"""Reusable sum-of-the-parts scenario engine + deep-profile report scaffolding for miners.

Promoted from theses/2026-08-03-RIO/build_rio_report.py per ORCHESTRATOR.md step 6
("if the same script shape appears in a second run, promote it into tools/"). AAL-2026-08-11
is the second occurrence: both runs value a diversified miner as per-segment EBITDA x multiple,
reverse-solve the commodity price the market embeds, and ship a chart pack + tunable notebook
+ PDF. Everything specific to a company belongs in the caller's config; nothing here names one.

A caller supplies:
  * `scenarios` — {name: {"prob": float, ...any assumption keys...}}
  * `value_fn(**assumptions) -> float` — GBp (or any per-share unit) for one scenario

and gets scenario tables, probability-weighted fair value, a reverse-solve, 2-D sensitivity
grids, and the notebook/PDF writers.

Statistics are numpy-only, consistent with the rest of tools/.

CLI: python sotp_report.py selftest   ->  runs the self-check on a toy two-segment model
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import jprint, main_guard  # noqa: E402


# ---------------------------------------------------------------- run-folder IO
def load_run_json(rundir, name, default=None):
    """Read <rundir>/<name>.json from a committee run folder. Missing file -> `default`.

    Data packs live at the run ROOT by the ORCHESTRATOR run-folder contract, so callers pass
    the run directory, not a path into reports/ or charts/.
    """
    path = os.path.join(rundir, name if name.endswith(".json") else f"{name}.json")
    if not os.path.isfile(path):
        return {} if default is None else default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------- scenario engine
def evaluate(scenarios, value_fn, extra_fn=None):
    """Run every scenario through `value_fn`; return (rows, prob_weighted_value).

    `scenarios` values must carry a "prob" key; all other keys are passed to `value_fn` as
    keyword arguments. `extra_fn`, if given, receives the same kwargs and returns a dict of
    extra columns (segment values, EV, whatever the caller wants in the table).

    Probabilities are NOT renormalised — if they do not sum to 1.0 that is a modelling error
    the caller should see, so it is surfaced via prob_sum() instead of being hidden.
    """
    rows, pw = [], 0.0
    for name, spec in scenarios.items():
        assumptions = {k: v for k, v in spec.items() if k != "prob"}
        val = float(value_fn(**assumptions))
        row = {"scenario": name, "prob": spec["prob"], "value": val}
        if extra_fn is not None:
            row.update(extra_fn(**assumptions))
        rows.append(row)
        pw += spec["prob"] * val
    return rows, pw


def prob_sum(scenarios):
    return round(sum(s["prob"] for s in scenarios.values()), 10)


def solve_implied(value_fn, target, key, lo, hi, fixed=None, iters=80):
    """Bisect on a single assumption to find the value that makes `value_fn` equal `target`.

    This is the reverse-SOTP: "what commodity price does the current share price embed?".
    Requires `value_fn` monotonically increasing in `key` over [lo, hi] — true for a price
    assumption on a producer, which is the only case this is used for. Returns None if the
    target is not bracketed, rather than silently returning an endpoint.
    """
    fixed = dict(fixed or {})
    f = lambda x: float(value_fn(**{**fixed, key: x}))  # noqa: E731
    if not (f(lo) <= target <= f(hi)):
        return None
    for _ in range(iters):
        mid = (lo + hi) / 2.0
        lo, hi = (lo, mid) if f(mid) > target else (mid, hi)
    return (lo + hi) / 2.0


def sensitivity_grid(value_fn, x_key, x_values, y_key, y_values, fixed=None):
    """2-D sensitivity table. Returns {"x_key","x","y_key","y","z"} with z[j][i] = f(x_i, y_j)."""
    fixed = dict(fixed or {})
    z = [[float(value_fn(**{**fixed, x_key: x, y_key: y})) for x in x_values] for y in y_values]
    return {"x_key": x_key, "x": list(x_values), "y_key": y_key, "y": list(y_values), "z": z}


def football_field_rows(anchors, spot):
    """Normalise {label: (lo, hi)} valuation anchors into rows with upside vs spot."""
    out = []
    for label, (lo, hi) in anchors.items():
        mid = (lo + hi) / 2.0
        out.append({"label": label, "lo": lo, "hi": hi, "mid": mid,
                    "upside_lo_pct": 100.0 * (lo / spot - 1.0),
                    "upside_hi_pct": 100.0 * (hi / spot - 1.0),
                    "upside_mid_pct": 100.0 * (mid / spot - 1.0)})
    return out


# ---------------------------------------------------------------- notebook
def build_notebook(path, title, intro_md, params_src, model_src, cells=None):
    """Emit a tunable Jupyter notebook: params in cell 1, model in cell 2, then caller cells.

    The contract that makes these notebooks useful is that EVERY assumption a reader might
    argue with sits in `params_src` — the first code cell — so re-running after an edit
    re-prices the whole thesis. `cells` is a list of (kind, source) with kind in
    {"markdown", "code"}.

    Generated source must stay Python 3.10-compatible (the repo's CI floor): no PEP 701
    nested same-quote f-strings, which only parse on 3.12+.
    """
    import nbformat as nbf

    nb = nbf.v4.new_notebook()
    nb.cells = [nbf.v4.new_markdown_cell(f"# {title}\n\n{intro_md}"),
                nbf.v4.new_markdown_cell("## 1. Assumptions — edit these and re-run"),
                nbf.v4.new_code_cell(params_src),
                nbf.v4.new_markdown_cell("## 2. Model"),
                nbf.v4.new_code_cell(model_src)]
    for kind, src in (cells or []):
        nb.cells.append(nbf.v4.new_markdown_cell(src) if kind == "markdown" else nbf.v4.new_code_cell(src))
    nb.metadata["kernelspec"] = {"display_name": "Python 3", "language": "python", "name": "python3"}
    with open(path, "w", encoding="utf-8") as fh:
        nbf.write(nb, fh)
    return path


# ---------------------------------------------------------------- PDF
def build_pdf(path, title, subtitle, blocks, dark=False):
    """Render a thesis PDF from ordered blocks.

    `blocks` is a list of tuples:
        ("h1"|"h2", text) | ("p", text) | ("table", [[...rows...]]) | ("image", png_path)
        | ("spacer", points) | ("pagebreak", None)
    Markdown is NOT parsed — pass plain text; bold survives only as the reportlab <b> tag if
    the caller writes it. Kept deliberately dumb so the caller controls layout.
    """
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle)

    ink = colors.HexColor("#E6E9EF") if dark else colors.HexColor("#14171C")
    muted = colors.HexColor("#9AA4B2") if dark else colors.HexColor("#5A6472")
    rule = colors.HexColor("#2A3038") if dark else colors.HexColor("#D5DAE2")
    band = colors.HexColor("#1B1F26") if dark else colors.HexColor("#F2F5F9")

    ss = getSampleStyleSheet()
    st = {
        "h1": ParagraphStyle("h1", parent=ss["Heading1"], fontSize=17, leading=21, textColor=ink, spaceAfter=6),
        "h2": ParagraphStyle("h2", parent=ss["Heading2"], fontSize=12, leading=15, textColor=ink,
                             spaceBefore=10, spaceAfter=4),
        "p": ParagraphStyle("p", parent=ss["BodyText"], fontSize=8.6, leading=12.4, textColor=ink,
                            alignment=TA_LEFT, spaceAfter=4),
        "title": ParagraphStyle("t", parent=ss["Title"], fontSize=21, leading=25, textColor=ink, spaceAfter=2),
        "sub": ParagraphStyle("s", parent=ss["Normal"], fontSize=9.4, leading=12, textColor=muted, spaceAfter=10),
        "cell": ParagraphStyle("c", parent=ss["BodyText"], fontSize=7.5, leading=9.6, textColor=ink, spaceAfter=0),
    }

    doc = SimpleDocTemplate(path, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm, title=title)
    flow = [Paragraph(title, st["title"]), Paragraph(subtitle, st["sub"])]
    for kind, payload in blocks:
        if kind in ("h1", "h2", "p"):
            flow.append(Paragraph(payload, st[kind]))
        elif kind == "spacer":
            flow.append(Spacer(1, payload))
        elif kind == "pagebreak":
            flow.append(PageBreak())
        elif kind == "image" and os.path.isfile(payload):
            flow.append(Image(payload, width=doc.width, height=doc.width * 0.46))
            flow.append(Spacer(1, 5))
        elif kind == "table":
            data = [[Paragraph(str(c), st["cell"]) for c in row] for row in payload]
            t = Table(data, hAlign="LEFT", colWidths=[doc.width / len(payload[0])] * len(payload[0]))
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), band),
                ("GRID", (0, 0), (-1, -1), 0.35, rule),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ]))
            flow.extend([t, Spacer(1, 6)])
    doc.build(flow)
    return path


# ---------------------------------------------------------------- self-check
def _selftest():
    """Toy two-segment miner: checks the engine, the reverse-solve and the grid."""
    def value(price, mult, net_debt, shares):
        return (price * 100.0 * mult - net_debt) / shares

    scen = {"Bear": {"prob": .25, "price": 2.0, "mult": 5.0, "net_debt": 100.0, "shares": 10.0},
            "Base": {"prob": .50, "price": 3.0, "mult": 6.0, "net_debt": 100.0, "shares": 10.0},
            "Bull": {"prob": .25, "price": 4.0, "mult": 7.0, "net_debt": 100.0, "shares": 10.0}}
    rows, pw = evaluate(scen, value)
    implied = solve_implied(value, pw, "price", 0.1, 20.0,
                            fixed={"mult": 6.0, "net_debt": 100.0, "shares": 10.0})
    grid = sensitivity_grid(value, "price", [2.0, 3.0], "mult", [5.0, 6.0],
                            fixed={"net_debt": 100.0, "shares": 10.0})
    checks = {
        "prob_sums_to_1": prob_sum(scen) == 1.0,
        "n_rows": len(rows) == 3,
        "base_value": abs(rows[1]["value"] - 170.0) < 1e-9,
        "pw_between_bear_and_bull": rows[0]["value"] < pw < rows[2]["value"],
        "reverse_solve_recovers": implied is not None and abs(value(implied, 6.0, 100.0, 10.0) - pw) < 1e-6,
        "unbracketed_returns_none": solve_implied(value, 1e12, "price", 0.1, 20.0,
                                                  fixed={"mult": 6.0, "net_debt": 100.0, "shares": 10.0}) is None,
        "grid_shape": len(grid["z"]) == 2 and len(grid["z"][0]) == 2,
        "football_field": football_field_rows({"DCF": (90.0, 110.0)}, 100.0)[0]["upside_mid_pct"] == 0.0,
    }
    return {"checks": checks, "all_passed": all(checks.values()),
            "prob_weighted": round(pw, 4), "implied_price": round(implied, 6) if implied else None}


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        main_guard(lambda: jprint(_selftest()))
    else:
        jprint({"error": "usage: python sotp_report.py selftest",
                "note": "library module - import evaluate/solve_implied/sensitivity_grid/build_notebook/build_pdf"})
        sys.exit(2)
