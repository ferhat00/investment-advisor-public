"""Builds the self-contained performance dashboard (one HTML file, no network, no server).

The page is tools/perf_dashboard_template.html with Plotly (from the installed package), the statistics
engine (tools/perf_engine.js) and, optionally, the CSVs and the Python-only statistics embedded. That one
goes to build/portfolio/ (git-ignored). With nothing embedded it is PAGE, which is committed: its "Load data"
button reads the CSVs from the portfolio_data folder the user picks. Rebuild PAGE after changing the template
or the engine: tools/py tools/portfolio_perf.py dashboard --empty

Library module; the command line is tools/portfolio_perf.py.
"""
import json
import os

import perf_store as ps

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(ps.ROOT, "build", "portfolio")
PAGE = os.path.join(ps.ROOT, "portfolio_data", "portfolio_dashboard.html")


def _script_json(obj):
    """JSON that is safe inside a <script> element."""
    s = json.dumps(obj, separators=(",", ":"), default=float, allow_nan=False)
    return s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _clean(o):
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if hasattr(o, "item"):
        o = o.item()
    return None if isinstance(o, float) and (o != o or o in (float("inf"), float("-inf"))) else o


def render(files=None, stats=None, plotly=None):
    if plotly is None:
        from plotly.offline import get_plotlyjs
        plotly = get_plotlyjs()
    with open(os.path.join(HERE, "perf_dashboard_template.html"), encoding="utf-8") as fh:
        page = fh.read()
    with open(os.path.join(HERE, "perf_engine.js"), encoding="utf-8") as fh:
        engine = fh.read()
    data = "null" if files is None else _script_json({"files": files, "stats": _clean(stats)})
    for mark, text in (("/*__PLOTLY__*/", plotly), ("/*__ENGINE__*/", engine), ("/*__DATA__*/", data)):
        if page.count(mark) != 1:
            raise ValueError(f"template marker {mark} must occur once")
        if mark != "/*__DATA__*/" and "</script" in text.lower():
            raise ValueError("embedded script contains a closing script tag")
        head, tail = page.split(mark)
        page = head + text + tail
    return page


def build(stats=None, data_dir=None, out=None, empty=False):
    files = None
    if not empty:
        files = {}
        for n in ps.SCHEMAS:
            p = ps.path_of(n, data_dir)
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as fh:
                    files[n] = fh.read()
    out = out or (PAGE if empty else os.path.join(OUT_DIR, "dashboard.html"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render(files, stats))
    return out
