"""PostToolUse hook: keep a copy of each account response from the broker, so figures are never retyped.

Wired in .claude/settings.json for the five read-only account tools in TOOLS. Claude Code sends
{"tool_name", "tool_input", "tool_response", ...} as JSON on stdin; the hook writes
.claude/state/broker_inbox/<UTC stamp>-<tool>-<hash>.json (git-ignored, readable by the user only):

  {"tool", "input", "captured_utc", "response"}

`tools/portfolio_perf.py run` reads those files, adds what is new to portfolio_data/ and moves them
to broker_inbox/done/. Files in done/ older than 30 days are deleted here. The hook only reads a
response that has already arrived: it never calls the broker and never changes or blocks a call.
Fails open: a problem goes to stderr, and `portfolio_perf.py run` falls back to the session transcript.
Standard library only.
"""
import datetime
import glob
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
TOOLS = {"get_account_trades", "get_pa_performance_all_periods", "get_account_positions", "get_account_balances",
         "get_account_summary"}
KEEP_DONE_DAYS = 30


def inbox_for(cwd, root=ROOT):
    """The inbox of the checkout the session works in. A session in a worktree runs the main
    checkout's hooks, so this script's own location does not say which checkout that is."""
    if os.environ.get("BROKER_INBOX"):      # tests
        return os.environ["BROKER_INBOX"]
    d = os.path.abspath(cwd) if cwd else root
    while not os.path.isfile(os.path.join(d, "config", "ibkr_allowlist.json")):
        if os.path.dirname(d) == d:
            d = root
            break
        d = os.path.dirname(d)
    return os.path.join(d, ".claude", "state", "broker_inbox")


def capture(payload, inbox=None, now=None):
    """Write one capture file. -> its path, or None when the call is not one to keep."""
    name = payload.get("tool_name")
    if not isinstance(name, str) or not name.startswith("mcp__"):
        return None
    tool, resp = name.rsplit("__", 1)[-1], payload.get("tool_response")
    if tool not in TOOLS or not resp or (isinstance(resp, dict) and (resp.get("isError") or resp.get("is_error"))):
        return None
    inbox = inbox or inbox_for(payload.get("cwd"))
    now = now or datetime.datetime.now(datetime.timezone.utc)
    body = json.dumps({"tool": tool, "input": payload.get("tool_input") or {},
                       "captured_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "response": resp})
    os.makedirs(inbox, mode=0o700, exist_ok=True)
    path = os.path.join(inbox, f"{now:%Y%m%dT%H%M%S}-{tool}-{hashlib.sha256(body.encode()).hexdigest()[:8]}.json")
    tmp = path + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(tmp, path)
    for old in glob.glob(os.path.join(inbox, "done", "*.json")):
        if os.path.getmtime(old) < time.time() - KEEP_DONE_DAYS * 86400:
            os.remove(old)
    return path


if __name__ == "__main__":
    try:
        data = json.load(sys.stdin)
        capture(data if isinstance(data, dict) else {})
    except Exception as e:  # fail open: a capture problem must not disturb the session
        print(f"broker_capture: {type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(0)
