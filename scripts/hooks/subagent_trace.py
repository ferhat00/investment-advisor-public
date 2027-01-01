"""SubagentStop hook: record the subagent that just finished in its run's trace.jsonl.

Wired in .claude/settings.json for every subagent. Claude Code sends the hook input as JSON on stdin
({"agent_type", "agent_id", "agent_transcript_path", "cwd", ...}); this hook hands the transcript to
tools/run_trace.harvest, which finds the run folder named in the spawn prompt and upserts one row.
A subagent with no run folder (Explore, web-fetch) is ignored.

Observation only: it never blocks and never fails a run. It always exits 0; a problem is written to
stderr and the end-of-run `run_trace.py summary` / `run_cost.py --from-trace` re-reads the
transcripts anyway. Standard library only, so any Python 3 on PATH can run it.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.normpath(os.path.join(HERE, "..", "..", "tools"))


def main(stdin_text):
    data = json.loads(stdin_text or "{}")
    path = data.get("agent_transcript_path")
    if not path or not os.path.isfile(path):
        return {"status": "no-transcript"}
    sys.path.insert(0, TOOLS)
    import run_trace
    return run_trace.harvest(path, root=None, source="hook")


if __name__ == "__main__":
    try:
        main(sys.stdin.read())
    except Exception as e:  # never block a run over bookkeeping
        print(f"subagent_trace: {type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(0)
