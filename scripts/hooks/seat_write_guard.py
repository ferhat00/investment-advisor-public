"""PreToolUse hook: a committee seat writes only its own report (and scratch), nothing else.

Wired in .claude/settings.json for Write / Edit / MultiEdit / NotebookEdit. Claude Code sends the
hook input as JSON on stdin; inside a subagent it carries `agent_type` (the frontmatter name). The
main session (no agent_type) and non-committee subagents (Explore, web-fetch, general-purpose,
which also writes the single-shot baseline.json) are not this hook's business.

For a committee seat (a name with a generated file in .claude/agents/) a write is allowed to:
  * theses/<run>/reports/<seat>.md, where <seat> is the agent type;
  * a round-2 red-team stem: theses/<run>/reports/redteam-*.md, <seat>-r2.md, cro-postdraft.md
    (the red-team bull is spawned from several agent types, so any seat may write a redteam-* file);
  * theses/<run>/scratch/** (one-off analysis, per the run-folder contract);
  * the system temp directory (session scratchpads).
A performance-desk agent (perf-*, not a seat) may write only portfolio_data/reviews/<date>/<agent>.md
and temp files. Anything else (the digest, HOUSE_VIEW.md, another seat's report, decisions/, tools/, config/, ...)
is blocked:

  exit 0  -> the write may proceed
  exit 2  -> BLOCKED; stderr is shown to the seat as the reason

A seat that cannot be judged (unreadable input, no path) is blocked: this is a safety hook. Writes
made through Bash are outside its reach; the run-folder lint and contract check still apply.
"""
import json
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
AGENTS = os.path.normpath(os.path.join(HERE, "..", "..", ".claude", "agents"))
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
REPORT_RE = re.compile(r"(?:^|/)theses/[^/]+/reports/([^/]+)\.md$")
REVIEW_RE = re.compile(r"(?:^|/)portfolio_data/reviews/\d{4}-\d{2}-\d{2}/([^/]+)\.md$")
SCRATCH_RE = re.compile(r"(?:^|/)theses/[^/]+/scratch/")
TEMP_ROOTS = tuple(os.path.realpath(p) for p in
                   {tempfile.gettempdir(), "/tmp", "/private/tmp", "/var/folders", "/private/var/folders"})


def committee(agents_dir=AGENTS):
    try:
        # perf-*: the performance desk's agents, which are not committee seats
        return {f[:-3] for f in os.listdir(agents_dir) if f.endswith(".md") and not f.startswith("perf-")}
    except OSError:
        return set()


def allowed_stems(seat):
    return {seat, f"{seat}-r2", "cro-postdraft"}


def decide(payload, seats):
    """-> (blocked: bool, reason: str). Pure apart from path normalisation."""
    tool = payload.get("tool_name")
    seat = payload.get("agent_type")
    perf = isinstance(seat, str) and seat.startswith("perf-")
    if tool not in WRITE_TOOLS or not seat or not (perf or seat in seats):
        return False, "not a committee seat's write"
    inp = payload.get("tool_input") or {}
    path = inp.get("file_path") or inp.get("notebook_path")
    if not path:
        return True, "no target path in the tool input"
    cwd = payload.get("cwd") or os.getcwd()
    full = os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path))
    real = os.path.realpath(full)
    if real.startswith(tuple(r + os.sep for r in TEMP_ROOTS)):
        return False, "temp scratch"
    posix = full.replace(os.sep, "/")
    if perf:
        m = REVIEW_RE.search(posix)
        if m and m.group(1) == seat:
            return False, "own review"
        return True, f"`{seat}` may write only portfolio_data/reviews/<date>/{seat}.md, not `{path}`"
    if SCRATCH_RE.search(posix):
        return False, "run scratch/"
    m = REPORT_RE.search(posix)
    if m:
        stem = m.group(1)
        if stem in allowed_stems(seat) or stem.startswith("redteam-"):
            return False, "own report"
        return True, (f"`{seat}` may write only reports/{seat}.md (or its round-2 red-team file), "
                      f"not reports/{stem}.md: each seat writes its own report")
    return True, (f"`{seat}` may write only its own report under theses/<run>/reports/ or files under "
                  f"theses/<run>/scratch/; `{path}` is outside both")


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        print("seat_write_guard: unreadable hook input; blocking the write", file=sys.stderr)
        return 2
    blocked, reason = decide(payload if isinstance(payload, dict) else {}, committee())
    if blocked:
        print(f"BLOCKED by the seat write rule: {reason}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
