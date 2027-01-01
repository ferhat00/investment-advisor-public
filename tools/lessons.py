#!/usr/bin/env python3
"""Lessons lifecycle: ids, states, failure routing, retrieval counts and garbage collection.

decisions/LESSONS.md stays append-only (tools/decision_review.py close --lesson writes it). Each
line gets a stable id, `L-` + 8 hex of sha1("<DEC id>|<lesson text>"). Its state lives in a second
append-only file, decisions/LESSON_EVENTS.md, one line per event:

    - <YYYY-MM-DD> | promote | L-xxxxxxxx | <reason>
    - <YYYY-MM-DD> | retire  | L-xxxxxxxx | <reason>
    - <YYYY-MM-DD> | merge   | L-xxxxxxxx | into L-yyyyyyyy: <reason>

A lesson with no event is a `candidate`; `promote` ranks it first within its tier in prior context;
`retire` and `merge` take it out of prior context (a merged lesson points at the one it joined).
Failure modes and their routes (tool fix / lesson / persona edit / policy rule / record only) are in
config/failure_modes.json. Retrieval counts come from theses/*/prior_context.json, which records the
lesson ids each run was given.

CLI:
  python tools/lessons.py list [--dir decisions] [--theses theses]
  python tools/lessons.py gc [--asof YYYY-MM-DD] [--stale-days 365] [--similar 0.85]   # proposals only
  python tools/lessons.py event <L-id> promote|retire|merge [--into L-id] --reason "..."
  python tools/lessons.py route <failure-mode>
"""
import argparse
import collections
import datetime
import difflib
import glob
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVENTS_FILE = "LESSON_EVENTS.md"
EVENT_KINDS = ("promote", "retire", "merge")
_EVENTS_HEAD = """# Lesson events (append-only)

The lifecycle of the lines in LESSONS.md, which itself is never edited. Written by
`python3 tools/lessons.py event <L-id> promote|retire|merge [--into L-id] --reason "..."`.
A lesson with no event is a candidate. Never edit or delete a line; add a new event instead.

Format: `- <date> | <promote|retire|merge> | <lesson id> | <reason>` (merge: `into <L-id>: <reason>`)

"""
_ID = re.compile(r"^L-[0-9a-f]{8}$")


def lesson_id(dec_id, text):
    return "L-" + hashlib.sha1(f"{dec_id}|{text}".encode("utf-8")).hexdigest()[:8]


def load(ddir):
    """LESSONS.md rows (oldest first) with `lesson_id` added."""
    import decision_review as dr
    rows = dr.load_lessons(ddir)
    for r in rows:
        r["lesson_id"] = lesson_id(r["id"], r["lesson"])
    return rows


def load_events(ddir):
    path = os.path.join(ddir, EVENTS_FILE)
    out = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                parts = [x.strip() for x in ln.rstrip("\n").split("|")]
                if ln.startswith("- ") and len(parts) >= 4 and parts[1] in EVENT_KINDS:
                    out.append({"date": parts[0][2:].strip(), "event": parts[1], "lesson_id": parts[2],
                                "detail": " | ".join(parts[3:])})
    return out


def states(ddir):
    """{lesson_id: {"state": candidate|promoted|retired|merged, "into": id|None, "since": date|None}}.
    Events apply in file order; a later event replaces an earlier one."""
    st = {r["lesson_id"]: {"state": "candidate", "into": None, "since": None} for r in load(ddir)}
    for ev in load_events(ddir):
        if ev["lesson_id"] not in st:
            continue
        s = {"promote": "promoted", "retire": "retired", "merge": "merged"}[ev["event"]]
        m = re.match(r"into\s+(L-[0-9a-f]{8})", ev["detail"])
        st[ev["lesson_id"]] = {"state": s, "into": m.group(1) if m else None, "since": ev["date"]}
    return st


def append_event(ddir, lid, kind, reason, into=None, date=None):
    """Append one event line. Raises ValueError on an unknown id, kind or a merge without a target."""
    known = {r["lesson_id"] for r in load(ddir)}
    if kind not in EVENT_KINDS:
        raise ValueError(f"event must be one of {', '.join(EVENT_KINDS)}")
    if lid not in known:
        raise ValueError(f"{lid}: no such lesson in {os.path.join(ddir, 'LESSONS.md')}")
    text = " ".join(str(reason or "").replace("|", "/").split())
    if not text:
        raise ValueError("--reason is required")
    if kind == "merge":
        if not into or into not in known or into == lid:
            raise ValueError("merge needs --into <another existing L-id>")
        text = f"into {into}: {text}"
    path = os.path.join(ddir, EVENTS_FILE)
    line = f"- {date or datetime.date.today().isoformat()} | {kind} | {lid} | {text}"
    new = not os.path.isfile(path)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        if new:
            fh.write(_EVENTS_HEAD)
        fh.write(line + "\n")
    return line


def _failure_modes():
    with open(os.path.join(ROOT, "config", "failure_modes.json"), encoding="utf-8") as fh:
        return json.load(fh)


def route(mode):
    """{mode, class, route, action, meaning} for a failure mode (or a class name). Raises ValueError
    with the allowed list when the mode is unknown."""
    fm = _failure_modes()
    m = str(mode or "").strip().lower()
    cls = fm["modes"].get(m) or (m if m in fm["classes"] else None)
    if cls is None:
        raise ValueError(f"unknown failure mode {mode!r}; use one of {', '.join(sorted(fm['modes']))} "
                         f"(or a class: {', '.join(fm['classes'])}); add a new mode to config/failure_modes.json")
    return dict(fm["classes"][cls], mode=m, **{"class": cls})


def retrievals(theses):
    """Counter of lesson ids handed to runs (theses/*/prior_context.json `lessons[].lesson_id`)."""
    c = collections.Counter()
    for f in glob.glob(os.path.join(theses, "*", "prior_context.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        for r in d.get("lessons") or []:
            if not isinstance(r, dict):
                continue
            lid = r.get("lesson_id") or (lesson_id(r["id"], r["lesson"]) if r.get("id") and r.get("lesson") else None)
            if lid:     # runs before the lifecycle carry no lesson_id; (id, text) gives the same one
                c[lid] += 1
    return c


def listing(ddir, theses):
    st, used = states(ddir), retrievals(theses)
    out = []
    for r in load(ddir):
        s = st[r["lesson_id"]]
        cls = None
        try:
            cls = route(r["failure_mode"])["class"]
        except ValueError:
            pass
        out.append(dict(r, state=s["state"], into=s["into"], retrieved=used.get(r["lesson_id"], 0),
                        failure_class=cls))
    return out


def gc(ddir, theses, asof, stale_days=365, similar=0.85):
    """Proposals only, never applied: near-duplicate active lessons (difflib ratio >= `similar`;
    merge the newer into the older) and active lessons older than `stale_days` never retrieved.
    Each proposal carries the command that accepts it."""
    rows = [r for r in listing(ddir, theses) if r["state"] in ("candidate", "promoted")]
    asof_d = datetime.date.fromisoformat(asof)
    merges, merged = [], set()
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if b["lesson_id"] in merged or a["lesson_id"] == b["lesson_id"]:
                continue
            ratio = difflib.SequenceMatcher(None, a["lesson"].lower(), b["lesson"].lower()).ratio()
            if ratio >= similar:
                merged.add(b["lesson_id"])
                merges.append({"merge": b["lesson_id"], "into": a["lesson_id"], "similarity": round(ratio, 3),
                               "lesson": b["lesson"][:120],
                               "command": f"python tools/lessons.py event {b['lesson_id']} merge --into "
                                          f"{a['lesson_id']} --reason \"duplicate of {a['id']}\""})
    retire = []
    for r in rows:
        try:
            age = (asof_d - datetime.date.fromisoformat(r["date"])).days
        except ValueError:
            continue
        if age >= stale_days and r["retrieved"] == 0 and r["lesson_id"] not in merged and r["state"] != "promoted":
            retire.append({"retire": r["lesson_id"], "age_days": age, "lesson": r["lesson"][:120],
                           "command": f"python tools/lessons.py event {r['lesson_id']} retire --reason "
                                      f"\"never retrieved in {age} days\""})
    unknown = sorted({r["failure_mode"] for r in rows if r["failure_class"] is None})
    return {"asof": asof, "active": len(rows), "merge": merges, "retire": retire,
            "unknown_failure_modes": unknown}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", default=os.path.join(ROOT, "decisions"))
    common.add_argument("--theses", default=os.path.join(ROOT, "theses"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", parents=[common], help="every lesson with id, state, failure class, retrievals")
    p = sub.add_parser("gc", parents=[common], help="propose merges of duplicates and retirements (applies nothing)")
    p.add_argument("--asof", default=datetime.date.today().isoformat())
    p.add_argument("--stale-days", type=int, default=365)
    p.add_argument("--similar", type=float, default=0.85)
    p = sub.add_parser("event", parents=[common], help="append a promote / retire / merge event")
    p.add_argument("lesson_id")
    p.add_argument("kind", choices=EVENT_KINDS)
    p.add_argument("--into")
    p.add_argument("--reason", required=True)
    p = sub.add_parser("route", help="the fix a failure mode calls for")
    p.add_argument("mode")
    a = ap.parse_args()
    if a.cmd == "list":
        jprint(listing(a.dir, a.theses))
    elif a.cmd == "gc":
        jprint(gc(a.dir, a.theses, a.asof, a.stale_days, a.similar))
    elif a.cmd == "event":
        if not _ID.match(a.lesson_id):
            raise ValueError(f"{a.lesson_id!r} is not an L-xxxxxxxx lesson id (see `lessons.py list`)")
        jprint({"appended": append_event(a.dir, a.lesson_id, a.kind, a.reason, a.into)})
    else:
        jprint(route(a.mode))


if __name__ == "__main__":
    main_guard(main)
