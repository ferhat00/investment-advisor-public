"""Offline tests for the Stance levels the daily digest watches (decision_review.digest).

Intent: the digest's "possible fills" list read only '<=' levels of single-ticker WAIT-FOR entries, while the
review sweep already read ranges, 'below X', several tickers and any stance from the same sentences. The digest
now reads what the sweep reads.
Entries are invented in the sentence forms the decision log uses; closes are Yahoo's, read 2026-12-31.
Run: python tests/test_digest_levels.py
"""
import datetime
import os
import shutil
import sys
import tempfile

import pandas as pd

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import decision_review as dr  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL':4s}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def closes(**by_day):
    """{'d1104': 95.27} -> Series: the month and day of 2026 each close was read on."""
    return pd.Series(list(by_day.values()), dtype=float,
                     index=pd.to_datetime([f"2026-{k[1:3]}-{k[3:]}" for k in by_day]))


CLOSES = {
    "KO": closes(d1104=95.27, d1105=95.2, d1106=95.14, d1113=98.7, d1120=96.45, d1127=96.86, d1204=95.72, d1211=94.18,
                 d1214=93.43, d1215=93.33, d1218=93.38, d1231=93.43),
    "GIS": closes(d1030=34.29, d1102=34.75, d1210=31.91, d1211=31.54, d1214=31.42, d1215=30.68, d1231=30.07),
    "CAG": closes(d1104=15.1, d1105=15.51, d1111=14.83, d1112=14.55, d1211=13.68, d1214=13.42, d1231=13.34),
    "BAS.DE": closes(d1104=54.3, d1105=56.09, d1117=52.24, d1118=51.19, d1119=50.68, d1120=49.36, d1230=50.84),
    "HSY": closes(d1117=173.71, d1118=175.94, d1119=174.05, d1125=182.57, d1217=168.82, d1224=174.74, d1228=180.25,
                  d1231=175.54),
    "MMM": closes(d1118=181.05, d1119=178.47, d1120=177.99, d1204=192.04, d1218=185.43, d1221=185.23, d1231=186.73),
    "CLX": closes(d1218=109.17, d1221=104.45, d1229=104.24, d1230=102.74, d1231=101.56),
    "0005.HK": closes(d1105=141.1, d1120=129.2, d1230=123.2),
}
ENTRIES = (   # id, ticker line, Stance, Review-by
    ("DEC-20261104-090001", "KO", "HOLD, no add at 95; trim into >=104 or on weekly close <94.5; add only <=93.5 "
                                  "(the rest <=88) once cash is freed", "2026-11-24"),
    ("DEC-20261102-090002", "GIS", "WATCH; no position until the promotion rate is <28.5% twice running, or price <=$31 "
                                   "(value case)", "2027-02-02"),
    ("DEC-20261105-090003", "CAG", "WAIT-FOR price 14-14.7 (0.4% NAV) then 13-13.5 (+0.6%), at most 1% NAV before results, "
                                   "stop close <11.5; no short", "2027-02-05"),
    ("DEC-20261105-090004", "BAS.DE,VOW3.DE,ALV.DE", "WAIT-FOR BAS.DE <=EUR52 (0.8% NAV first, max 1.6% at <=49.5 or a "
     "confirmed dividend); Volkswagen WAIT-FOR its 18-Nov figures; AVOID Allianz", "2026-11-25"),
    ("DEC-20261119-090005", "HSY", "EXIT to 0% NAV; no add; WAIT-FOR re-entry ≤$140-150 post-2026-12-16 or reclaim "
                                   "177.5-185; ≤0.8% at most", "2027-02-19"),
    ("DEC-20261119-090006", "MMM", "WAIT-FOR 0% NAV at $178.47; no buy before results; after the 2026-12-21 print, if "
     "margins and orders both rise: first part <=0.8% NAV in one order <=$181, paid for by a sale", "2027-02-22"),
    ("DEC-20261219-090007", "CLX", "AVOID 0% NAV, no buy order; the 2 Nov WAIT-FOR at or below 104.50 USD "
                                   "is not carried forward", "2027-03-19"),
    ("DEC-20261105-090008", "0005.HK, HSBC", "WAIT-FOR <=HK$127 (1 lot) or post-19-Nov <=HK$131 if the buyback is "
     "<=USD3bn and deposits grow >=4%; cap 0.8%; stop weekly close <HK$110; the HK line before the ADS", "2027-02-05"),
)


def write_log(ddir):
    os.makedirs(ddir)
    for dec_id, tickers, stance, review_by in ENTRIES:
        d = dec_id[4:12]
        with open(os.path.join(ddir, dec_id + ".md"), "w", encoding="utf-8") as f:
            f.write(f"### {dec_id} — {d[:4]}-{d[4:6]}-{d[6:]} — {tickers} (thesis)\n- Ticker(s): {tickers}\n"
                    f"- Stance: {stance}\n- Review-by: {review_by}\n- Outcome: open\n")


def closes_fn(tk, start):
    return CLOSES[tk][CLOSES[tk].index >= pd.Timestamp(start)]


def test_possible_fills():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        write_log(ddir)
        d = dr.digest(ddir, "2026-12-31", closes_fn=closes_fn)
        hits = {}
        for r in d["fired_prose"]:
            hits.setdefault(r["tickers"], []).append((r["line"], r["first_date"]))
        check("a HOLD's trim and add levels are listed, the trim on its weekly close",
              hits.get("KO") == [("KO weekly-close < 94.5 USD", "2026-12-11"), ("KO close <= 93.5 USD", "2026-12-14")],
              str(hits.get("KO")))
        check("a WATCH level is listed", hits.get("GIS") == [("GIS close <= 31 USD", "2026-12-15")], str(hits.get("GIS")))
        check("price ranges are listed at their top",
              hits.get("CAG") == [("CAG close <= 14.7 USD", "2026-11-12"), ("CAG close <= 13.5 USD", "2026-12-14")],
              str(hits.get("CAG")))
        check("a multi-ticker entry's levels go to the ticker they follow",
              hits.get("BAS.DE,VOW3.DE,ALV.DE")
              == [("BAS.DE close <= 52 EUR", "2026-11-18"), ("BAS.DE close <= 49.5 EUR", "2026-11-20")],
              str(hits.get("BAS.DE,VOW3.DE,ALV.DE")))
        check("a range above the price at entry is reached from below, at its bottom",
              hits.get("HSY") == [("HSY close >= 177.5 USD | after: 2026-12-16", "2026-12-28")], str(hits.get("HSY")))
        check("a level gated 'after the 2026-12-21 print' ignores the closes before that date", "MMM" not in hits,
              str(hits.get("MMM")))
        shown = [r["tickers"] for k in ("fired_prose", "near", "unchecked") for r in d[k]]
        check("a level the sentence says is not carried forward is not watched", "CLX" not in shown, str(shown))
        check("a level not tied to one ticker is a data gap: neither guessed nor counted as a failed check",
              "0005.HK, HSBC" not in shown and d["unchecked"] == []
              and "DEC-20261105-090008: Stance level <=HK$127: not tied to one ticker" in d["gaps"], str(d["gaps"]))

        md = dr.render_digest_md(d)
        row = next((ln for ln in md.splitlines() if ln.startswith("| DEC-20261104-090001") and "weekly-close" in ln), "")
        check("the possible-fills table shows the stance, so a trim is not taken for a buy", "| HOLD |" in row, row)

        sheet = dr.render_lapsed_md(d, {"entries": [
            {"id": "DEC-20261104-090001", "status": "scored", "return_gbp_pct": 0.8, "excess_pct": 0.3, "right": True}]})
        step = {ln.split(" | ")[0][2:]: ln.split(" | ")[-1] for ln in sheet.splitlines() if ln.startswith("| DEC-")}
        check("lapsed worksheet: a graded HOLD with a level reached shows the fill to check and keeps its grade",
              step["DEC-20261104-090001"].startswith("check fill: KO weekly-close < 94.5 USD (first 2026-12-11)")
              and "; graded close-right" in step["DEC-20261104-090001"], str(step))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_near():
    tmp = tempfile.mkdtemp()
    try:
        ddir = os.path.join(tmp, "decisions")
        write_log(ddir)
        d = dr.digest(ddir, "2026-12-11", closes_fn=closes_fn)
        near = [(r["line"], r["distance_pct"]) for r in d["near"] if r["tickers"] == "KO"]
        # 94.18 / 93.5 - 1 = +0.7273%
        check("a HOLD's add level is listed as near before it is reached", near == [("KO close <= 93.5 USD", 0.7273)],
              str(near))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_side_before_the_first_close():
    """An entry read before its first close (logged at a weekend, or before that day's close): the side of a range
    comes from the last close known, 175.94 on 18 November, so 177.5-185 is a level above the price."""
    e = {"stance_raw": ENTRIES[4][2]}
    lines, _ = dr.stance_levels(e, ["HSY"])
    known = CLOSES["HSY"][:"2026-11-18"]
    placed = dr.place_levels(lines, lambda tk: known, datetime.date(2026, 11, 19))
    check("before the first close a range takes its side from the last close known",
          [(ln["op"], ln["level"]) for ln in placed] == [("<=", 140.0), (">=", 177.5)], str(placed))


if __name__ == "__main__":
    test_possible_fills()
    test_near()
    test_side_before_the_first_close()
    print(f"\n{len(FAILURES)} failure(s): {FAILURES}" if FAILURES else "\nall digest level tests passed")
    sys.exit(1 if FAILURES else 0)
