"""Build a static, offline HTML browser for theses/ (private use -- keeps full text).

Output (default build/thesis_browser/, gitignored):
  index.html            the app (copy of tools/thesis_browser_template.html)
  data/index.js         window.TB_INDEX = [...]  one small row per run
  data/runs/<run>.js    TB_RUN("<folder>", {...}) per-run content, loaded lazily
Charts are referenced by relative path into theses/, never copied. Per-run data
ships as <script> files so it works over file:// (fetch is blocked there).

DEC entries come from tools/decision_scoring.parse_log (legacy DECISION_LOG.md
plus decisions/*.md); a run maps to every entry whose Link contains its folder
name. Excluded: prices.csv, sources/, scratch/, notebooks, PDFs, caches, raw
broker pulls.

CLI:
  python tools/thesis_browser.py build [--out build/thesis_browser] [--open]
"""
import argparse
import datetime
import glob
import json
import os
import re
import shutil
import statistics
import urllib.parse

from common import jprint, main_guard
from decision_scoring import DEC_ID_RE, _HEADER, _parse_lines, parse_log, parse_ref_price
from thesis_summary import (first_sentence, normalise_stance, parse_run_log,
                            parse_thesis, run_key, scan_labeled)
from verdicts import _row, extract_verdict

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "thesis_browser_template.html")
JSON_CAP = 200_000
TEXT_CAP = 4_000_000

KEY_JSON = re.compile(r"^(run_manifest|verdicts|data_pack|valuation_.+|risk_size|size_book|technicals|regime)\.json$")
EXCLUDE_NAMES = {"prices.csv", "ibkr_raw.json", "ibkr_orders.json", "trade_history.json",
                 "portfolio_context_norm.json"}
EXCLUDE_PATTERNS = (re.compile(r"\.(ipynb|pdf|pkl)$", re.I), re.compile(r"^_e.*\.txt$"),
                    re.compile(r"_err\.txt$"), re.compile(r"^mcp-.*\.txt$"))
IMG_EXT = {".png", ".jpg", ".jpeg", ".svg"}


def _excluded(name):
    return name in EXCLUDE_NAMES or any(p.search(name) for p in EXCLUDE_PATTERNS)


def _read(path, cap=TEXT_CAP):
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    if len(text) > cap:
        text = text[:cap] + f"\n\n[... truncated at {cap} characters by thesis_browser]"
    return text


def _pretty_json(path):
    raw = _read(path, cap=50_000_000)
    try:
        text = json.dumps(json.loads(raw), indent=2, ensure_ascii=False)
    except ValueError:
        text = raw
    if len(text) > JSON_CAP:
        text = text[:JSON_CAP] + f"\n[... truncated at {JSON_CAP} characters by thesis_browser]"
    return text


def _js_dumps(obj):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def safe_name(folder):
    return re.sub(r"[^A-Za-z0-9._-]", "_", folder)


# --- classification --------------------------------------------------------
def ticker_of(run_id):
    t = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", run_id)
    t = re.sub(r"-(?:[A-Za-z]*[a-z][A-Za-z0-9]*|v?\d+)$", "", t)
    return t or run_id


def kind_of(run_id):
    if "PORTFOLIO" in run_id.upper():
        return "portfolio"
    if re.search(r"SCAN|(^|-)AI(-|$)", run_id) or "," in run_id or "+" in run_id or "_" in run_id:
        return "theme"
    return "single-equity"


# --- decisions -------------------------------------------------------------
def load_decisions(log_path, decisions_dir=None):
    """(entries, texts). texts[id] = list of full entry texts, in entry order for that id."""
    log_path = log_path or os.path.join(ROOT, "DECISION_LOG.md")
    ddir = decisions_dir or os.path.join(os.path.dirname(os.path.abspath(log_path)), "decisions")
    warnings = []
    if os.path.isfile(log_path):
        entries = parse_log(log_path)
    else:
        warnings.append(f"decision log not found: {log_path}")
        new = []
        if os.path.isdir(ddir):
            for fn in sorted(os.listdir(ddir)):
                if fn.endswith(".md"):
                    with open(os.path.join(ddir, fn), encoding="utf-8") as fh:
                        new.extend(_parse_lines(fh.read().splitlines()))
        new.sort(key=lambda e: e["id"], reverse=True)
        entries = new
    texts = {}
    if os.path.isdir(ddir):
        for fn in sorted(os.listdir(ddir)):
            if fn.endswith(".md"):
                try:
                    body = _read(os.path.join(ddir, fn))
                except OSError:
                    continue
                for m in re.finditer(r"^###\s+(" + DEC_ID_RE + r")\s", body, re.M):
                    texts.setdefault(m.group(1), []).append(body)
                    break
    if os.path.isfile(log_path):
        cur, buf = None, []
        legacy = {}
        for ln in _read(log_path, cap=50_000_000).splitlines():
            m = _HEADER.match(ln)
            if m:
                if cur:
                    legacy.setdefault(cur, []).append("\n".join(buf))
                cur, buf = m.group(1), [ln]
            elif cur:
                if ln.startswith("## "):
                    legacy.setdefault(cur, []).append("\n".join(buf))
                    cur, buf = None, []
                else:
                    buf.append(ln)
        if cur:
            legacy.setdefault(cur, []).append("\n".join(buf))
        for k, v in legacy.items():
            texts.setdefault(k, [])
            if not texts[k]:
                texts[k] = v
            else:
                texts[k] = texts[k] + v
    return entries, texts, warnings


def decs_for(folder, entries, texts):
    """Every entry whose Link names this folder as a whole path segment (so
    2026-11-16-AMD does not also claim 2026-11-16-AMDX)."""
    out, used = [], {}
    seg = re.compile(r"(?:^|[/\\\s`])" + re.escape(folder) + r"(?:[/\\\s`]|$)")
    for e in entries:
        if seg.search(e.get("link_raw") or ""):
            eid = e.get("id")
            pool = texts.get(eid) or []
            i = used.get(eid, 0)
            used[eid] = i + 1
            text = pool[i] if i < len(pool) else pool[0] if pool else None
            out.append((e, text))
    return out


def dec_row(e):
    return {"id": e.get("id"), "date": e.get("date"), "stance": e.get("stance_raw"),
            "ref_price": e.get("ref_price_raw"), "review_by": e.get("review_by"),
            "title": e.get("title")}


def dec_fallback_text(e):
    parts = [f"### {e.get('id')} — {e.get('date')} — {e.get('title')}"]
    for k, lab in (("tickers", "Ticker(s)"), ("ref_price_raw", "Ref-price"), ("stance_raw", "Stance"),
                   ("review_by", "Review-by"), ("outcome_raw", "Outcome"), ("link_raw", "Link")):
        if e.get(k):
            parts.append(f"- {lab}: {e[k]}")
    return "\n".join(parts)


# --- seats -----------------------------------------------------------------
def norm_seat(r):
    fr = r.get("fair_value_range") or {}
    fv = r.get("fair_value")
    if fv is None and isinstance(fr, dict):
        fv = fr.get("p50")
    lo = r.get("fair_value_lo", fr.get("p25") if isinstance(fr, dict) else None)
    hi = r.get("fair_value_hi", fr.get("p75") if isinstance(fr, dict) else None)
    return {"seat": r.get("seat"), "round": r.get("round"), "stance": r.get("stance"),
            "conviction": r.get("conviction"), "p_thesis": r.get("p_thesis"),
            "currency": r.get("currency"), "fair_value": fv, "fair_value_lo": lo,
            "fair_value_hi": hi, "fv_method": r.get("fv_method"),
            "overlay": r.get("overlay") if not isinstance(r.get("overlay"), dict)
            else (r["overlay"] or {}).get("adjustment"),
            "expression": r.get("expression"),
            "summary": " ".join(str(r.get("summary") or "").split())}


def load_seats(run_dir, report_files):
    vpath = os.path.join(run_dir, "verdicts.json")
    if os.path.isfile(vpath):
        try:
            with open(vpath, encoding="utf-8") as fh:
                rows = json.load(fh).get("rows")
            if isinstance(rows, list) and rows:
                return [norm_seat(r) for r in rows if isinstance(r, dict)]
        except (OSError, ValueError, AttributeError):
            pass
    seats = []
    for rel, text in sorted(report_files.items()):
        obj, _err = extract_verdict(text)
        if obj:
            seats.append(norm_seat(_row(os.path.splitext(os.path.basename(rel))[0], obj)))
    return seats


def fair_values(seats):
    vals = [s["fair_value"] for s in seats if _num(s.get("fair_value")) and s["fair_value"] > 0]
    out = {"fv_p50": None, "fv_lo": None, "fv_hi": None, "fv_currency": None}
    if not vals:
        return out
    out["fv_p50"] = round(statistics.median(vals), 4)
    lo = [s["fair_value_lo"] for s in seats if _num(s.get("fair_value_lo"))]
    hi = [s["fair_value_hi"] for s in seats if _num(s.get("fair_value_hi"))]
    out["fv_lo"] = round(statistics.median(lo), 4) if lo else round(min(vals), 4)
    out["fv_hi"] = round(statistics.median(hi), 4) if hi else round(max(vals), 4)
    ccys = {s["currency"] for s in seats if s.get("currency") and _num(s.get("fair_value"))}
    out["fv_currency"] = ccys.pop() if len(ccys) == 1 else None
    return out


_CONV = re.compile(r"(\d{1,2}(?:\.\d)?)\s*/\s*10")


def _conviction(*cands):
    """First 'N/10' token among the candidates; the free-text cell can run to a
    paragraph ('6/10 on the plan (when a small gated entry) 3/10 ...')."""
    for c in cands:
        m = _CONV.search(c or "")
        if m:
            return m.group(1) + "/10"
    return None


def _horizon(text):
    """parse_thesis can pick a column header ('Benchmark') out of a wide
    decision-card table; a real horizon carries a number or a time word."""
    if text and re.search(r"\d|month|year|week|day|long|short|medium", text, re.I):
        return first_sentence(text, 60)
    return None


# --- one run ---------------------------------------------------------------
def build_run(run_dir, out_dir, entries, texts):
    folder = os.path.basename(run_dir)
    run_id, date = run_key(run_dir)
    files, jsons, other = {}, {}, []
    for name in sorted(os.listdir(run_dir)):
        p = os.path.join(run_dir, name)
        if name.startswith(".") or os.path.isdir(p) or _excluded(name):
            continue
        if name.lower().endswith(".md"):
            files[name] = _read(p)
        elif KEY_JSON.match(name):
            jsons[os.path.splitext(name)[0]] = _pretty_json(p)
        else:
            other.append({"name": name, "size": os.path.getsize(p)})
    rdir = os.path.join(run_dir, "reports")
    reports = {}
    if os.path.isdir(rdir):
        for name in sorted(os.listdir(rdir)):
            if name.lower().endswith(".md"):
                reports["reports/" + name] = _read(os.path.join(rdir, name))
    files.update(reports)

    seats = load_seats(run_dir, reports)

    charts, chart_links = [], []
    cdir = os.path.join(run_dir, "charts")
    if os.path.isdir(cdir):
        for name in sorted(os.listdir(cdir)):
            if os.path.splitext(name)[1].lower() in IMG_EXT:
                rel = os.path.relpath(os.path.join(cdir, name), out_dir).replace(os.sep, "/")
                charts.append(urllib.parse.quote(rel, safe="/"))
    for name in sorted(os.listdir(run_dir)):
        if name.endswith("_charts.html"):
            rel = os.path.relpath(os.path.join(run_dir, name), out_dir).replace(os.sep, "/")
            chart_links.append({"name": name, "url": urllib.parse.quote(rel, safe="/")})

    dec_pairs = decs_for(folder, entries, texts)
    decs = [{"id": e.get("id"), "text": t or dec_fallback_text(e)} for e, t in dec_pairs]
    dec_rows = [dec_row(e) for e, _ in dec_pairs]

    thesis = parse_thesis(os.path.join(run_dir, "THESIS.md"))
    rlog = parse_run_log(os.path.join(run_dir, "run_log.md"))
    scan = scan_labeled(run_dir)
    manifest = {}
    mp = os.path.join(run_dir, "run_manifest.json")
    if os.path.isfile(mp):
        try:
            with open(mp, encoding="utf-8") as fh:
                manifest = json.load(fh) or {}
        except (OSError, ValueError):
            manifest = {}

    hard_call = thesis.get("hard_call") or rlog.get("hard_call")
    newest = dec_pairs[0][0] if dec_pairs else {}
    stance = normalise_stance(hard_call) or normalise_stance(newest.get("stance_raw"))
    if not hard_call and newest.get("stance_raw"):
        hard_call = first_sentence(newest["stance_raw"], 300)
    ref_val, ref_units = parse_ref_price(newest.get("ref_price_raw")) if newest else (None, None)
    fv = fair_values(seats)
    mtime = 0
    for cand in ("THESIS.md", "run_log.md"):
        cp = os.path.join(run_dir, cand)
        if os.path.isfile(cp):
            mtime = int(os.path.getmtime(cp))
            break
    row = {
        "folder": folder, "date": date, "id": run_id, "ticker": ticker_of(run_id),
        "kind": kind_of(run_id), "hard_call": hard_call, "stance": stance,
        "conviction": _conviction(thesis.get("conviction"), hard_call, scan.get("conviction")),
        "horizon": (_horizon(rlog.get("horizon")) or _horizon(thesis.get("horizon"))
                    or _horizon(scan.get("horizon"))),
        "entry": thesis.get("entry"), "invalidation": thesis.get("invalidation"),
        **fv, "n_seats": len(seats) or rlog.get("seats") or 0,
        "decs": dec_rows, "ref_price": ref_val, "ref_price_raw": newest.get("ref_price_raw"),
        "ref_ccy": ref_units, "review_by": newest.get("review_by"),
        "files": sorted(list(files) + [k + ".json" for k in jsons]),
        "request_type": manifest.get("request_type"), "profile": manifest.get("profile"),
        "mode": manifest.get("mode"), "mtime": mtime,
    }
    shown = {k + ".json" for k in jsons}
    other = [o for o in other if o["name"] not in shown]
    # inlined JSON is not repeated in other_files; remaining *.json are listed by name+size only
    payload = {"files": files, "json": jsons, "other_files": other, "seats": seats,
               "charts": charts, "chart_links": chart_links, "decs": decs}
    path = os.path.join(out_dir, "data", "runs", safe_name(folder) + ".js")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"TB_RUN({_js_dumps(folder)}, {_js_dumps(payload)});\n")
    row["data"] = safe_name(folder) + ".js"
    return row


# --- build -----------------------------------------------------------------
def build(out_dir=None, theses_dir=None, log_path=None):
    out_dir = os.path.abspath(out_dir or os.path.join(ROOT, "build", "thesis_browser"))
    theses_dir = os.path.abspath(theses_dir or os.path.join(ROOT, "theses"))
    runs_out = os.path.join(out_dir, "data", "runs")
    os.makedirs(runs_out, exist_ok=True)
    for stale in glob.glob(os.path.join(runs_out, "*.js")):
        os.remove(stale)
    entries, texts, warnings = load_decisions(log_path)
    rows = []
    if not os.path.isdir(theses_dir):
        warnings.append(f"theses dir not found: {theses_dir}")
        names = []
    else:
        names = sorted(n for n in os.listdir(theses_dir)
                       if not n.startswith((".", "_")) and os.path.isdir(os.path.join(theses_dir, n)))
    for name in names:
        try:
            rows.append(build_run(os.path.join(theses_dir, name), out_dir, entries, texts))
        except Exception as e:  # one bad run must not sink the build
            warnings.append(f"{name}: {type(e).__name__}: {e}")
    rows.sort(key=lambda r: (r["date"] or "", r["folder"]), reverse=True)
    with open(os.path.join(out_dir, "data", "index.js"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("window.TB_INDEX = " + _js_dumps(rows) + ";\n")
    built = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with open(os.path.join(out_dir, "data", "meta.js"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("window.TB_META = " + _js_dumps({"built": built}) + ";\n")
    shutil.copyfile(TEMPLATE, os.path.join(out_dir, "index.html"))
    total = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(out_dir) for f in fs)
    return {"runs": len(rows), "runs_with_dec": sum(1 for r in rows if r["decs"]),
            "warnings": warnings, "out": out_dir, "total_bytes": total}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build the static browser")
    b.add_argument("--out", default=None)
    b.add_argument("--theses", default=None)
    b.add_argument("--decisions-log", default=None)
    b.add_argument("--open", action="store_true", help="open index.html in the default browser")
    args = ap.parse_args()
    summary = build(args.out, args.theses, args.decisions_log)
    jprint(summary)
    if args.open:
        import webbrowser
        webbrowser.open("file:///" + os.path.join(summary["out"], "index.html").replace(os.sep, "/"))


if __name__ == "__main__":
    main_guard(main)
