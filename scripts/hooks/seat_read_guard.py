"""PreToolUse hook: round-1 isolation by construction. A round-1 voting seat reads the digest and the
name-level pack, never the house view, the book, the draft, other seats' reports, past decisions or
another run's folder.

Wired in .claude/settings.json for Read / Grep / Bash. Claude Code sends the hook input as JSON on
stdin; inside a subagent it carries `agent_type` and `agent_id`. The hook applies only to round-1
voting agent types: the generated committee agents (.claude/agents/) minus the overlays in
config/roster.json (cro, wrapper-tax, trade-historian: they are given the book and the house view)
and minus the round-2 agents (redteam-*, *-r2, cro-postdraft). A voting agent type spawned with a
"Round 2" prompt is left alone. The main session and non-committee subagents are not its business.

Denied to a round-1 voting seat:
  * restricted files by name: HOUSE_VIEW.md, DRAFT_CONSENSUS.md, THESIS.md, DECISION_LOG.md,
    LESSONS.md and the round-1 exclusions of tools/spawn.py (book files, prior_context.json,
    baseline.json, verdicts.json, trade and broker files). On a portfolio-action run the book files
    are the question and stay readable;
  * reports/<other>.md (its own report is fine), anything under decisions/;
  * the performance desk's data (portfolio_data/, build/portfolio/, the broker inbox);
  * another run's folder under theses/ (past committee views), when its own run is known from the
    spawn prompt;
  * a Grep over a folder that holds restricted files (the run folder, reports/, theses/, the repo
    root) unless a glob or type keeps the search off them (e.g. glob "*.py", or name the pack file);
  * Bash text naming any of the above, or a recursive grep over theses/ or the repo. Best effort:
    a shell glob such as `cat *.json` is not caught; the run lint stays the backstop.

  exit 0 -> the call may proceed
  exit 2 -> BLOCKED; stderr is shown to the seat as the reason

Fails closed: unreadable input or an internal error blocks the call. Standard library only.
"""
import fnmatch
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
AGENTS = os.path.join(ROOT, ".claude", "agents")
ROSTER = os.path.join(ROOT, "config", "roster.json")

# tools/spawn.py BOOK_FILES and NEVER_ROUND1 (minus the two manifests, which are metadata);
# tests/test_gates.py keeps the lists in step.
BOOK_FILES = ("portfolio_context.json", "size_book.json", "risk_cocrash.json", "systemic_tail.json",
              "cluster_stress.json", "opt.json", "scenario.json", "book_pca.json")
NEVER_ROUND1 = BOOK_FILES + ("prior_context.json", "decision.json", "baseline.json", "edge_triage.json", "verdicts.json", "portfolio_context_norm.json",
                             "ibkr_raw.json", "ibkr_orders.json", "trade_history.json")
RESTRICTED_MD = ("EDGE_TRIAGE.md", "HOUSE_VIEW.md", "DRAFT_CONSENSUS.md", "THESIS.md", "DECISION_LOG.md", "LESSONS.md")
RESTRICTED_PREFIX = ("trade_stats", "risk_cocrash", "holdings_review-", "fill_tags-", "book_attribution")
BOOK_PREFIX = ("risk_cocrash",)
RUN_ID = r"\d{4}-\d{2}-\d{2}-[A-Za-z0-9._^=&-]+"
RUN_IN_PATH = re.compile(r"(?:^|/)theses/(" + RUN_ID + r")(?=/|$)")
REPORT_IN_PATH = re.compile(r"(?:^|/)theses/" + RUN_ID + r"/reports/([A-Za-z0-9_-]+)\.md$")
DECISIONS_IN_PATH = re.compile(r"(?:^|/)decisions(?:/|$)")
PERF_IN_PATH = re.compile(r"(?:^|[/\s'\"=])(?:portfolio_data|build/portfolio|\.claude/state/broker_inbox)(?=[/\s'\"]|$)")
PROMPT_RUN = re.compile(r"theses/(" + RUN_ID + r")")
ROUND2_PROMPT = re.compile(r"\bRound[\s-]*2\b|\"round\":\s*2", re.I)
RECURSIVE_SEARCH = re.compile(r"(?:^|[\s;|&(])(?:rg|ag|grep\s+(?:-[A-Za-z]+\s+)*-[A-Za-z]*[rR][A-Za-z]*)\b")
WIDE_TARGET = re.compile(r"(?:^|\s)(?:\.|\./|\S*theses/?|" + re.escape(ROOT) + r"/?)(?=\s|$|[;|&)])")


def committee(agents_dir=AGENTS):
    try:
        # perf-*: the performance desk's agents, which are not committee seats
        return {f[:-3] for f in os.listdir(agents_dir) if f.endswith(".md") and not f.startswith("perf-")}
    except OSError:
        return set()


def overlays(path=ROSTER):
    try:
        with open(path, encoding="utf-8") as fh:
            return set(json.load(fh).get("overlays") or [])
    except (OSError, ValueError, AttributeError):
        return {"cro", "wrapper-tax", "trade-historian"}


def is_round2_type(name):
    return name.startswith("redteam-") or name.endswith("-r2") or name == "cro-postdraft"


def voting_types(seats, overlay_names):
    return {s for s in seats if s not in overlay_names and not is_round2_type(s)}


def subagent_prompt(payload, max_lines=40):
    """The subagent's spawn prompt, from <session>/subagents/agent-<id>.jsonl next to the main
    transcript. '' when it cannot be found."""
    tp, aid = payload.get("transcript_path") or "", payload.get("agent_id") or ""
    if not (tp.endswith(".jsonl") and aid):
        return ""
    path = os.path.join(tp[:-len(".jsonl")], "subagents", f"agent-{aid}.jsonl")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= max_lines:
                    break
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") != "user":
                    continue
                c = (row.get("message") or {}).get("content")
                if isinstance(c, str):
                    return c
                if isinstance(c, list):
                    return "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    except OSError:
        pass
    return ""


def _request_type(run_dir):
    try:
        with open(os.path.join(run_dir, "run_manifest.json"), encoding="utf-8") as fh:
            m = json.load(fh)
        return m.get("request_type") or ((m.get("roster") or {}).get("plan") or {}).get("request_type")
    except (OSError, ValueError, AttributeError):
        return None


class Ctx:
    """What the guard knows about the calling seat."""

    def __init__(self, seat, own_run=None, cwd=None, book_ok=False):
        self.seat, self.own_run, self.cwd, self.book_ok = seat, own_run, cwd or ROOT, book_ok


def restricted_name(name, book_ok):
    if book_ok and (name in BOOK_FILES or name.startswith(BOOK_PREFIX)):
        return None
    if name in NEVER_ROUND1 or name in RESTRICTED_MD or name.startswith(RESTRICTED_PREFIX):
        return name
    return None


def _abs(path, cwd):
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path)).replace(os.sep, "/")


def file_problem(path, ctx):
    """Why a round-1 seat may not read this file, or None."""
    p = _abs(path, ctx.cwd)
    name = p.rsplit("/", 1)[-1]
    if restricted_name(name, ctx.book_ok):
        return f"`{name}` is not a round-1 input"
    m = REPORT_IN_PATH.search(p)
    if m and m.group(1) != ctx.seat:
        return f"reports/{m.group(1)}.md is another seat's report"
    if DECISIONS_IN_PATH.search(p) and not RUN_IN_PATH.search(p):
        return "decisions/ holds past committee decisions"
    if PERF_IN_PATH.search(p):
        return "the performance desk's files hold the book and its trades"
    m = RUN_IN_PATH.search(p)
    if m and ctx.own_run and m.group(1) != ctx.own_run:
        return f"theses/{m.group(1)} is another run's folder"
    return None


def _wide_dir(p, ctx):
    """True when a directory search from p would reach restricted files."""
    if p.endswith("/theses") or os.path.isdir(p + "/theses") or os.path.isdir(p + "/decisions"):
        return True     # a checkout root, or theses/ itself: every run and every decision is below
    if PERF_IN_PATH.search(p) or (DECISIONS_IN_PATH.search(p) and not RUN_IN_PATH.search(p)):
        return True
    m = RUN_IN_PATH.search(p)
    if m:
        rest = p[m.end():].strip("/")
        return rest in ("", "reports")
    return False


def _braces(glob):
    m = re.search(r"\{([^{}]*)\}", glob)
    if not m:
        return [glob]
    return [x for alt in m.group(1).split(",") for x in _braces(glob[:m.start()] + alt + glob[m.end():])]


_PROBE = RESTRICTED_MD + NEVER_ROUND1 + ("trade_stats.json", "other-seat.md", "DEC-20260101-000000.md")
_TYPE_EXT = {"md": ".md", "markdown": ".md", "json": ".json", "jsonl": ".json"}


def grep_problem(inp, ctx):
    target = _abs(inp.get("path") or ctx.cwd, ctx.cwd)
    if os.path.isfile(target):
        return file_problem(target, ctx)
    if not _wide_dir(target, ctx):
        return None
    probes = [n for n in _PROBE if restricted_name(n, ctx.book_ok) or n.endswith(".md")]
    glob, typ = inp.get("glob"), inp.get("type")
    if glob:
        pats = _braces(glob)
        hit = [n for n in probes for g in pats
               if fnmatch.fnmatch(n, g) or fnmatch.fnmatch("theses/run/" + n, g) or fnmatch.fnmatch("x/" + n, g)]
        return (f"the glob `{glob}` would search {hit[0]} and other restricted files; name the pack file "
                f"or narrow the glob") if hit else None
    if typ:
        ext = _TYPE_EXT.get(str(typ).lower())
        return (f"a type={typ} search here would read restricted files; name the pack file instead"
                if ext and any(n.endswith(ext) for n in probes) else None)
    return ("a search over this folder would read the house view, other seats' reports or past runs; "
            "name the pack file, or pass a glob such as \"*.py\"")


def bash_problem(cmd, ctx):
    for name in set(NEVER_ROUND1 + RESTRICTED_MD):
        if not restricted_name(name, ctx.book_ok):
            continue
        if re.search(r"(?<![\w.-])" + re.escape(name), cmd):
            return f"the command names `{name}`, which is not a round-1 input"
    for word in ("HOUSE_VIEW", "DRAFT_CONSENSUS", "DECISION_LOG", "trade_stats"):
        if word in cmd:
            return f"the command names {word}, which is not a round-1 input"
    if re.search(r"(?:^|[\s'\"=/])decisions/", cmd):
        return "decisions/ holds past committee decisions"
    if PERF_IN_PATH.search(cmd):
        return "the performance desk's files hold the book and its trades"
    for m in re.finditer(r"reports/([A-Za-z0-9_-]+)\.md", cmd):
        if m.group(1) != ctx.seat:
            return f"reports/{m.group(1)}.md is another seat's report"
    if ctx.own_run:
        for m in re.finditer(r"theses/(" + RUN_ID + r")", cmd):
            if m.group(1).rstrip(".") != ctx.own_run:
                return f"theses/{m.group(1)} is another run's folder"
    if RECURSIVE_SEARCH.search(cmd) and WIDE_TARGET.search(cmd):
        return "a recursive search over theses/ or the repository would read restricted files; name the pack file"
    return None


def decide(payload, seats, overlay_names=None, prompt=None):
    """-> (blocked: bool, reason: str)."""
    seat = payload.get("agent_type")
    if not seat or seat not in voting_types(seats, overlays() if overlay_names is None else overlay_names):
        return False, "not a round-1 voting seat"
    prompt = subagent_prompt(payload) if prompt is None else prompt
    if ROUND2_PROMPT.search(prompt[:400]):
        return False, "round-2 pass"
    m = PROMPT_RUN.search(prompt)
    own = m.group(1).rstrip(".") if m else None
    book_ok = False
    if own:
        for base in (payload.get("cwd"), ROOT):
            d = os.path.join(base or ROOT, "theses", own)
            if os.path.isdir(d):
                book_ok = _request_type(d) == "portfolio-action"
                break
    ctx = Ctx(seat, own, payload.get("cwd"), book_ok)
    tool, inp = payload.get("tool_name"), payload.get("tool_input") or {}
    if tool == "Read":
        path = inp.get("file_path")
        why = file_problem(path, ctx) if path else None
    elif tool == "Grep":
        why = grep_problem(inp, ctx)
    elif tool == "Bash":
        why = bash_problem(str(inp.get("command") or ""), ctx)
    else:
        why = None
    return (True, why) if why else (False, "allowed")


def main():
    try:
        payload = json.load(sys.stdin)
        blocked, reason = decide(payload if isinstance(payload, dict) else {}, committee())
    except Exception as e:  # a safety hook fails closed
        print(f"BLOCKED by the round-1 isolation rule: the guard could not judge this call ({type(e).__name__}).",
              file=sys.stderr)
        return 2
    if blocked:
        print(f"BLOCKED by the round-1 isolation rule: {reason}. A round-1 seat works from SHARED_DIGEST.md and "
              f"the pack files its prompt lists; do not look for another route to this content.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
