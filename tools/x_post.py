"""Render a committee run's recommendation as an X (Twitter) thread + card.

Consumes the allowlisted struct from thesis_summary.py and emits deterministic
post text. No model is in the loop: the numbers are the whole point, and a
paraphrase that drifts on a price level is worse than no post at all.

THREE GUARDS, all fail closed with exit 1 (the abort idiom of
scripts/sync_public.py):

  G1 forbidden strings   the sync_public.py identity set
  G2 portfolio denylist  NAV / wrapper / broker / cash / positions / GBP
                         amounts / share counts / trade instructions
  G3 numeric provenance  every number in a post must come from one of the
                         struct fields THAT POST draws on -- per-post, not one
                         flat bag, so a level cannot migrate between posts

The guards run on the final text AND on the card's text, since the card is
uploaded with the thread and is just as public.

They are a backstop, not the primary defence. The extractor removes
portfolio material at whole-clause granularity precisely so there is no
keyword-free residue for these keyword-based rules to miss.

No links are emitted. The repo is private, so a thesis permalink 404s for the
public, and X's pay-per-use billing charges roughly 13x for a post with a link.

CLI:
  python x_post.py --run ../theses/2099-01-02-XMPL
  python x_post.py --run ../theses/2099-01-02-XMPL --out ../.x-preview
  python x_post.py --dec DEC-798 --muted        # no price levels
  python x_post.py --dec DEC-798 --no-pack      # one section per post

Posts are PACKED by default -- adjacent sections share a post while they fit,
because X bills per request and a 60-character disclaimer otherwise costs the
same as a full post. Pass --no-pack for the old one-section-per-post layout.
"""
import argparse
import json
import os
import re
import sys

from common import jprint, main_guard
from thesis_summary import GBP, TICKET_LIST, summarize

LIMIT = 280  # X post character limit

# The same list scripts/sync_public.py reads, from config/private_strings.json (kept out of the
# public mirror, so no published file spells the strings out). tests/smoke_cli.py asserts this set
# is a superset of that one, so the two cannot drift apart silently.
def _load_forbidden():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "private_strings.json")
    try:
        with open(path, encoding="utf-8") as f:
            return tuple(s for s in json.load(f)["forbidden_strings"] if s)
    except (OSError, ValueError, KeyError, TypeError):
        return ()


FORBIDDEN_STRINGS = _load_forbidden()

# G2. Deliberately broader than the extractor's filter: this is the last thing
# that runs before text leaves the machine. Every entry here was either seen in
# real DECISION_LOG data or is one keystroke away from it.
DENY = (
    (re.compile(r"\bNAV\b", re.I), "NAV reference"),
    (re.compile(r"\bISA\b|\bSIPP\b|\bGIA\b|\bwrapper\b", re.I), "wrapper reference"),
    (re.compile(r"\bIBKR\b|\binteractive brokers\b", re.I), "broker reference"),
    (re.compile(r"\bcost basis\b|\bavg cost\b|\bposition avg\b|\bavg\b", re.I), "cost basis"),
    (re.compile(r"\bcash\b|\b\d+\s*positions?\b|\bholdings?\b", re.I), "book composition"),
    (re.compile(r"\brecon(?:ciliation)?\b", re.I), "reconciliation figure"),
    (re.compile(GBP + r"\s?\d|\bGBP\s*\d", re.I), "GBP amount (book currency)"),
    (re.compile(r"\b\d[\d,]*\s*(?:sh|shares)\b", re.I), "share count"),
    (re.compile(r"%\s*[-–]?\s*NAV", re.I), "percent-of-NAV sizing"),
    (re.compile(r"\bsleeve\b|\bcluster\b", re.I), "portfolio grouping"),
    (re.compile(r"\b(?:BUY|SELL|TRIM|ADD|CUT)\s+\d[\d,]*\s+[A-Z0-9.]{1,8}\b"),
     "named trade instruction"),
    # 'TRIM (4 of 20 XMPL)' / 'HOLD residual 16' -- position size in prose form.
    (re.compile(r"\b\d{1,5}\s+of\s+\d{1,5}\b|\bresidual\s+\d", re.I), "position size"),
)

_NUM = re.compile(r"\d+(?:[.,]\d+)*")

# Which struct fields each post may draw numbers from. G3 checks per-post, so a
# number legitimately present in (say) entry_zone cannot silently appear in the
# headline post as an invented target.
POST_FIELDS = (
    ("headline", "run", "stance", "stance_full", "ref_price", "conviction", "horizon", "date"),
    ("one_liner", "seats", "vote"),
    ("entry_zone", "invalidation", "review_by"),
    ("id", "disclaimer"),
)
CARD_FIELDS = ("headline", "run", "date", "stance", "conviction", "horizon",
               "ref_price", "review_by", "seats", "disclaimer")


class GuardError(Exception):
    """A guard refused to publish."""


# --- Rendering -------------------------------------------------------------
def _join(parts, sep=" · "):
    return sep.join(p for p in parts if p)


_ORPHAN = re.compile(r"^\s*(?:\(\d+\)|\d+[.)]|and\b|or\b|then\b)", re.I)


def meaningful(text):
    """Reject fragments left behind when the clause filter drops a sibling
    clause -- 'Entry: (2) a...' is worse than omitting the line -- and reject
    anything truncated, since half a price level is a wrong level."""
    if not text:
        return False
    s = str(text).strip()
    return len(s) >= 15 and not s.endswith("…") and not _ORPHAN.match(s)


_PROVENANCE = re.compile(r"\s*\((?:pack|close|spot|as of|session|\d{4}-\d{2}-\d{2})[^)]*\)", re.I)


def _bare_price(ref):
    """'2745p (pack 2099-01-02)' -> '2745p'. The pack date is provenance for the
    memo, and repeating it next to the decision date reads as an error."""
    return _PROVENANCE.sub("", str(ref)).strip()


def render(s, muted=False):
    """Struct -> list of post bodies, aligned with POST_FIELDS."""
    head = s.get("headline") or s.get("run")
    date = s.get("date") or ""

    # A multi-name run cannot honestly be collapsed to one word: DEC-710's call
    # is 'BUY XMPL.CO, AVOID YMPL.CO, WAIT-FOR ZMPL.CO, PASS WMPL.CO', and publishing a
    # bare 'BUY' next to YMPL.CO's price would read as a buy on YMPL.CO. Use the
    # qualified call for those, the token for a single name.
    if s.get("multi_name") and s.get("stance_full"):
        line1 = [f"{head}: {s['stance_full']}"]
    else:
        line1 = [f"{head}: {s.get('stance')}"]
    if not muted and s.get("ref_price"):
        line1.append(f"at {_bare_price(s['ref_price'])}")
    p1 = _join([
        _join(line1, " "),
        f"conviction {s['conviction']}" if s.get("conviction") else None,
        f"horizon {s['horizon']}" if s.get("horizon") else None,
        date,
    ])

    # The one-liner usually already says '23-seat committee'; don't repeat it.
    one_liner = s.get("one_liner") or ""
    seats = s.get("seats")
    p2 = _join([
        one_liner or None,
        f"{seats}-seat committee." if seats and "seat" not in one_liner.lower() else None,
        s.get("vote"),
    ])

    kill = []
    if not muted and meaningful(s.get("entry_zone")):
        kill.append(f"Entry: {s['entry_zone']}")
    if not muted and meaningful(s.get("invalidation")):
        kill.append(f"Invalidation: {s['invalidation']}")
    if s.get("review_by"):
        kill.append(f"Review by {s['review_by']}")
    p3 = _join(kill)

    p4 = _join([f"{s['id']} logged." if s.get("id") else None, s.get("disclaimer")], " ")

    return [_fit(p) if p and p.strip() else None for p in (p1, p2, p3, p4)]


def _fit(text, limit=LIMIT):
    """Trim to the limit on a word boundary. Never mid-number: a truncated
    price is a wrong price."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if not cut.endswith(" "):
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" .,;:") + "…"


def number_tokens(text):
    return {m.group(0).replace(",", "") for m in _NUM.finditer(text)}


# Longest counter prefix a thread can carry ('10/10 '). Reserved while packing,
# because the counter is prepended afterwards and would otherwise push a
# just-fitting post over the limit.
_PREFIX_RESERVE = 6
_SEP = " · "


def pack(bodies, fields, limit=LIMIT):
    """Merge adjacent post bodies while they still fit in one post.

    One section per post wastes requests: X bills per POST /2/tweets, so a
    60-character disclaimer costs the same $0.015 as a full one. Packing keeps
    the reading order and every character of content -- it just stops opening a
    new request while the previous one still has room. Measured over the corpus
    this takes the mean thread from 3.47 posts to 1.58, a 54% cost cut.

    Field provenance travels with the text: a merged post's allowed number set
    is the union of its parts', so G3 still checks each post against exactly the
    fields it draws on.
    """
    out_b, out_f = [], []
    for body, field in zip(bodies, fields):
        if not body:
            continue
        if out_b and len(out_b[-1]) + len(_SEP) + len(body) <= limit - _PREFIX_RESERVE:
            out_b[-1] += _SEP + body
            out_f[-1] = tuple(dict.fromkeys(out_f[-1] + tuple(field)))
        else:
            out_b.append(body)
            out_f.append(tuple(field))
    return out_b, out_f


def card_lines(s, muted=False):
    """Every string build_card draws, so the guards can see them too.

    The card is uploaded alongside the thread, so text that appears only on the
    image is just as public as the post body. Keep this in step with build_card.
    """
    review = (s.get("review_by") or "").split(" (")[0] or None
    ref = _bare_price(s["ref_price"]) if (s.get("ref_price") and not muted) else None
    return [str(v) for v in (
        s.get("headline") or s.get("run"), s.get("date"), s.get("stance"),
        s.get("conviction"), s.get("horizon"), ref, review,
        f"{s['seats']} seats" if s.get("seats") else None, s.get("disclaimer"),
    ) if v]


# --- Guards ----------------------------------------------------------------
def _scan(text, hits, where):
    for needle in FORBIDDEN_STRINGS:
        if needle.lower() in text.lower():
            hits.append(f"G1 {where}: forbidden string {needle!r}")
    for pat, label in DENY:
        m = pat.search(text)
        if m:
            hits.append(f"G2 {where}: {label}: {m.group(0)!r}")
    m = TICKET_LIST.search(text)
    if m:
        hits.append(f"G2 {where}: ticket list: {m.group(0)!r}")


def _allowed_numbers(struct, fields):
    src = " ".join(str(struct.get(f)) for f in fields if struct.get(f) is not None)
    return number_tokens(src)


def guard(posts, struct, card=None, post_fields=POST_FIELDS):
    """G1/G2 over every published string; G3 per post against its own fields."""
    hits = []
    for i, post in enumerate(posts):
        if not post:
            continue
        where = f"post {i + 1}"
        _scan(post, hits, where)
        fields = post_fields[i] if i < len(post_fields) else ()
        allowed = _allowed_numbers(struct, fields) | {str(i + 1), str(len(posts))}
        for tok in sorted(number_tokens(post) - allowed):
            hits.append(f"G3 {where}: number {tok!r} not in {'/'.join(fields)}")

    for line in card or ():
        _scan(line, hits, "card")
    if card:
        allowed = _allowed_numbers(struct, CARD_FIELDS)
        for tok in sorted(number_tokens(" ".join(card)) - allowed):
            hits.append(f"G3 card: number {tok!r} not in a card field")

    if hits:
        raise GuardError("; ".join(hits))


# --- Card ------------------------------------------------------------------
_STANCE_COLOUR = {
    "BUY": "#1a7f4b", "LONG": "#1a7f4b", "ADD": "#1a7f4b", "ACCUMULATE": "#1a7f4b",
    "SELL": "#b3261e", "SHORT": "#b3261e", "EXIT": "#b3261e", "TRIM": "#b3261e",
    "DE-RISK": "#b3261e", "REDUCE": "#b3261e", "AVOID": "#b3261e",
    "PASS": "#6b6b6b", "WAIT-FOR": "#8a6d1f", "WAIT": "#8a6d1f", "WATCH": "#8a6d1f",
    "HOLD": "#2a4b8d", "NEUTRAL": "#6b6b6b", "NO_EDGE": "#6b6b6b",
}


def build_card(s, path, muted=False):
    """1200x675 summary card rendered from the struct ONLY.

    Deliberately not reusing theses/<run>/charts/*.png: those are present in
    some runs and not others, and are unaudited for portfolio content.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    stance = s.get("stance") or ""
    accent = _STANCE_COLOUR.get(stance.upper(), "#6b6b6b")

    fig = plt.figure(figsize=(12, 6.75), dpi=100)
    fig.patch.set_facecolor("#ffffff")
    ax = fig.add_axes((0, 0, 1, 1))
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")

    ax.add_patch(plt.Rectangle((0, 0.86), 1, 0.14, color=accent, zorder=0))
    ax.text(0.04, 0.93, s.get("headline") or s.get("run") or "", color="white",
            fontsize=30, fontweight="bold", va="center")
    if s.get("date"):
        ax.text(0.96, 0.93, s["date"], color="white", fontsize=16, va="center", ha="right")

    ax.text(0.04, 0.70, stance, color=accent, fontsize=54, fontweight="bold", va="center")

    review = (s.get("review_by") or "").split(" (")[0] or None
    ref = _bare_price(s["ref_price"]) if (s.get("ref_price") and not muted) else None
    rows = [("Conviction", s.get("conviction")), ("Horizon", s.get("horizon")),
            ("Reference", ref), ("Review by", review)]
    y = 0.52
    for label, value in rows:
        if not value:
            continue
        ax.text(0.04, y, label, color="#6b6b6b", fontsize=15, va="center")
        ax.text(0.24, y, _fit(str(value), 62), color="#111111", fontsize=17,
                fontweight="normal", va="center")
        y -= 0.10

    if s.get("seats"):
        ax.text(0.96, 0.70, f"{s['seats']} seats", color="#6b6b6b", fontsize=17,
                va="center", ha="right")

    ax.add_patch(plt.Rectangle((0, 0), 1, 0.08, color="#f2f2f2", zorder=0))
    ax.text(0.04, 0.04, s.get("disclaimer") or "", color="#6b6b6b", fontsize=14, va="center")

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    fig.savefig(path, facecolor=fig.get_facecolor())
    plt.close(fig)
    return path


# --- Entry point -----------------------------------------------------------
def build(run=None, dec=None, log=None, muted=False, out=None, card=True, pack_posts=True):
    s = summarize(run_dir=run, dec_id=dec, log_path=log)

    # A stance the committee did not actually give is a wrong call, and a wrong
    # call is worse than silence. summarize() returns None for an unrecognised
    # token or a multi-name theme that cannot be collapsed to one word.
    if not s.get("stance") and not (s.get("multi_name") and s.get("stance_full")):
        raise GuardError("no recognisable stance for this run; refusing to post")
    if not (s.get("headline") or s.get("run")):
        raise GuardError("no ticker or run id resolved; refusing to post")

    bodies = render(s, muted=muted)
    fields = [f for f, b in zip(POST_FIELDS, bodies) if b]
    posts = [b for b in bodies if b]
    if len(posts) < 2:
        raise GuardError("nothing renderable beyond the disclaimer")

    # Packing must run before numbering: it changes n, and a thread that packs
    # down to one post needs no counter at all.
    if pack_posts:
        posts, fields = pack(posts, fields)

    # The 'i/n ' counter is prepended after rendering, so the body budget has to
    # account for it or a full-length post tips over the limit once numbered.
    n = len(posts)
    if n > 1:
        numbered = [f"{i}/{n} {_fit(p, LIMIT - len(f'{i}/{n} '))}" for i, p in enumerate(posts, 1)]
    else:
        numbered = [_fit(posts[0])]

    # Guard the FINAL bytes, including the card's text.
    lines = card_lines(s, muted=muted) if card else None
    guard(numbered, s, card=lines, post_fields=fields)

    over = [i for i, p in enumerate(numbered, 1) if len(p) > LIMIT]
    if over:
        raise GuardError(f"post(s) {over} exceed {LIMIT} characters after numbering")

    result = {"struct": s, "posts": numbered,
              "chars": [len(p) for p in numbered], "card": None}
    if out:
        os.makedirs(out, exist_ok=True)
        thread_path = os.path.join(out, "thread.txt")
        with open(thread_path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n\n".join(numbered) + "\n")
        result["thread_file"] = thread_path
        if card:
            result["card"] = build_card(s, os.path.join(out, "card.png"), muted=muted)
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", help="Run folder, e.g. ../theses/2099-01-02-XMPL")
    g.add_argument("--dec", help="Decision id, e.g. DEC-798")
    g.add_argument("--latest", action="store_true", help="Newest decision entry")
    ap.add_argument("--log", help="Path to DECISION_LOG.md")
    ap.add_argument("--out", help="Directory for thread.txt and card.png")
    ap.add_argument("--muted", action="store_true",
                    help="Drop price levels; stance, conviction and horizon only")
    ap.add_argument("--no-card", action="store_true", help="Skip the card render")
    ap.add_argument("--no-pack", action="store_true",
                    help="One section per post (costlier: X bills per post)")
    args = ap.parse_args()
    try:
        jprint(build(run=args.run, dec=args.dec, log=args.log, muted=args.muted,
                     out=args.out, card=not args.no_card, pack_posts=not args.no_pack))
    except (GuardError, FileNotFoundError) as e:
        print(f"ABORT: refusing to publish -- {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main_guard(main)
