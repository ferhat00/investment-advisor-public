"""Offline tests for tools/run_trace.py (per-subagent run trace from Claude Code transcripts),
scripts/hooks/subagent_trace.py (its SubagentStop hook) and run_cost.py --from-trace.
Synthetic transcripts only: no ~/.claude access, no network.

  python tests/test_run_trace.py
"""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import models  # noqa: E402
import run_cost as rc  # noqa: E402
import run_trace as rt  # noqa: E402

FAILS = 0


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {detail}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def usage(inp, cw, cr, out, ws=0):
    return {"input_tokens": inp, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
            "output_tokens": out, "server_tool_use": {"web_search_requests": ws, "web_fetch_requests": 0}}


def transcript(prompt, cwd, session="sess-1", agent="a1", t0="2026-12-01T10:00:00.000Z",
               t1="2026-12-01T10:05:30.000Z"):
    """A subagent transcript shaped like Claude Code's: request r2 is logged as three lines that
    repeat one usage (thinking + two tool_use blocks)."""
    base = {"agentId": agent, "sessionId": session, "cwd": cwd, "isSidechain": True}
    u1, u2 = usage(2, 8000, 4000, 200), usage(1, 500, 12000, 400, ws=1)
    return [
        dict(base, type="user", timestamp=t0, message={"role": "user", "content": prompt}),
        dict(base, type="assistant", requestId="r1", timestamp="2026-12-01T10:00:05.000Z",
             effort="high", message={"model": "claude-opus-5-5", "usage": u1, "content": [
                 {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": f"{cwd}/theses/R/SHARED_DIGEST.md"}}]}),
        dict(base, type="user", timestamp="2026-12-01T10:00:06.000Z", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "nope"}]}),
        dict(base, type="assistant", requestId="r2", timestamp="2026-12-01T10:01:00.000Z",
             message={"model": "claude-opus-5-5", "usage": u2, "content": [{"type": "thinking", "thinking": "secret"}]}),
        dict(base, type="assistant", requestId="r2", timestamp="2026-12-01T10:01:00.100Z",
             message={"model": "claude-opus-5-5", "usage": u2, "content": [
                 {"type": "tool_use", "id": "t2", "name": "WebFetch", "input": {"url": "https://www.sec.gov/x"}}]}),
        dict(base, type="assistant", requestId="r2", timestamp="2026-12-01T10:01:00.200Z",
             message={"model": "claude-opus-5-5", "usage": u2, "content": [
                 {"type": "tool_use", "id": "t3", "name": "WebSearch", "input": {"query": "acme 10-Q"}}]}),
        dict(base, type="api-request", timestamp="2026-12-01T10:01:01.000Z", params={"system": "huge"}),
        dict(base, type="user", timestamp=t1, message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t2", "content": "ok"}]}),
    ]


def write_transcript(projects, session, agent, rows, meta, extra_lines=()):
    d = os.path.join(projects, "-tmp-Investment-Advisor", session, "subagents")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"agent-{agent}.jsonl")
    with open(p, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
        for line in extra_lines:
            fh.write(line + "\n")
    with open(p[:-len(".jsonl")] + ".meta.json", "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    return p


def test_pure_helpers():
    check("run id: 'Run folder:' wins over a prior-run path",
          rt.find_run("Prior: theses/2099-11-24-KO/THESIS.md. Run folder: /x/theses/2099-12-08-KO.") == "2099-12-08-KO")
    check("run id: trailing sentence dot stripped, exchange dot kept",
          rt.find_run("see theses/2026-11-19-PEP. Then") == "2026-11-19-PEP"
          and rt.find_run("Run folder: theses/2099-12-08-TSCO.L ") == "2099-12-08-TSCO.L")
    check("seat: REPORT_PATH beats everything",
          rt.find_seat("Write reports/fundamental.md\nREPORT_PATH: theses/R/reports/redteam-bull.md", "buy-side") == "redteam-bull")
    check("seat: 'report stem' phrase", rt.find_seat("Report stem and seat: redteam-tail. Run", "tail-risk") == "redteam-tail")
    check("seat: falls back to agent type", rt.find_seat("Read reports/*.md", "cro") == "cro")
    check("round: red-team stem is round 2", rt.find_round("redteam-tail", "Tail pass", "") == "2")
    check("round: digest's QUARANTINED list in the prompt is not a quarantine pass",
          rt.find_round("fundamental", "Round 1: fundamental", "Read SHARED_DIGEST.md (note its QUARANTINED list)") == "1")
    check("round: quarantine read from the description",
          rt.find_round("quant-researcher", "Quant quarantine, round 1", "") == "quarantine")
    check("round: overlay", rt.find_round("cro", "Overlay: cro", "") == "overlay")
    check("tier from model id", rt.tier_of("claude-opus-5-5") == "opus" and rt.tier_of("claude-haiku-5-5") == "haiku")
    check("scrub: home directory never written", "~" in rt.scrub(os.path.join(rt.HOME, "x")) and rt.HOME not in rt.scrub(os.path.join(rt.HOME, "x")))
    enc = "/private/tmp/c/" + rt.HOME.replace(os.sep, "-") + "-Documents-x/tool-results/b.txt"
    check("scrub: the encoded home in Claude Code folder names is removed too",
          rt.HOME.replace(os.sep, "-") not in rt.scrub(enc), rt.scrub(enc))


def kilo_db(path, sessions):
    """A database shaped like Kilo's: (id, parent, title, prompt, model, end, t0 ms) per session."""
    con = sqlite3.connect(path)
    con.executescript("""create table session (id text, parent_id text, title text, directory text, agent text, time_created int);
        create table message (id text, session_id text, time_created int, data text);
        create table part (id text, message_id text, session_id text, time_created int, data text);""")
    for sid, parent, title, prompt, model, ok, t0 in sessions:
        con.execute("insert into session values (?,?,?,?,?,?)", (sid, parent, title, "/repo", "general", t0))
        tok = {"input": 100, "output": 20, "reasoning": 5, "cache": {"read": 1000, "write": 0}}
        msgs = [{"role": "user"},
                {"role": "assistant", "modelID": model, "providerID": "openrouter", "tokens": tok, "finish": "tool-calls"},
                dict({"role": "assistant", "modelID": model, "providerID": "openrouter"},
                     **({"finish": "stop", "tokens": tok} if ok else {"error": {"name": "MessageAbortedError"}}))]
        for i, m in enumerate(msgs):
            con.execute("insert into message values (?,?,?,?)", (f"{sid}m{i}", sid, t0 + i * 1000, json.dumps(m)))
        for i, p in enumerate([{"type": "text", "text": prompt},
                               {"type": "tool", "tool": "read", "state": {"status": "completed", "input": {
                                   "filePath": "/repo/theses/R/SHARED_DIGEST.md"}, "output": "secret"}},
                               {"type": "text", "text": "secret"}]):
            con.execute("insert into part values (?,?,?,?,?)", (f"{sid}p{i}", f"{sid}m{i}", sid, t0 + i * 1000, json.dumps(p)))
    con.commit()
    con.close()


def test_kilo():
    tmp = tempfile.mkdtemp()
    try:
        name = "2026-12-21-ACME"
        run, db = os.path.join(tmp, "theses", name), os.path.join(tmp, "kilo.db")
        os.makedirs(run)

        def prompt(seat, rnd=1, r=name):
            return (f"You are the `{seat}` seat.\nRound {rnd}, seat `{seat}`.\nRun folder: theses/{r}\n"
                    f"REPORT_PATH: theses/{r}/reports/{seat}.md")
        ds = "deepseek/deepseek-v4.1-flash-1214"
        kilo_db(db, [
            ("cio", None, "ACME deep dive", f"theses/{name}", ds, True, 1000),
            ("f1", "cio", "Round-1 fundamental seat", prompt("fundamental"), "old/aborted", False, 2000),
            ("f2", "cio", "Round-1 fundamental seat", prompt("fundamental"), ds, True, 60000),
            ("f3", "cio", "Round-1 fundamental seat", prompt("fundamental"), "late/aborted", False, 90000),
            ("c1", "cio", "Round-1 credit seat", prompt("credit"), ds, False, 3000),
            ("r2", "cio", "Round-2 quant-researcher", prompt("quant-researcher-r2", 2), ds, True, 99000),
            ("b", "cio", "Baseline ACME single-shot", f"Read only theses/{name}/SHARED_DIGEST.md", ds, True, 1500),
            ("h", "cio", "Find files", f"Look in theses/{name}", ds, True, 1600),
            ("o", "cio", "Round-1 cro", prompt("cro", r="2026-12-21-OTHER") + f" not theses/{name}", ds, True, 1700)])
        res = rt.harvest_kilo(run, db)
        rows = {r["agent_id"]: r for r in rt.load_trace(run)}
        check("kilo: seats and baseline recorded; CIO, helper and another run's seat left out",
              res["status"] == "ok" and set(rows) == {"f1", "f2", "f3", "c1", "r2", "b"}, f"{res} {set(rows)}")
        m = rt.seat_models(run)
        check("kilo: a respawned seat counts its finished session, not an earlier or later aborted one",
              m["fundamental"] == (ds, rt.KILO), str(m))
        check("kilo: a seat only ever cut off still reports its model", m["credit"] == (ds, rt.KILO))
        check("kilo: baseline and round-2 stems mapped", m["baseline"][0] == ds and m["quant-researcher-r2"][0] == ds
              and rows["r2"]["round"] == "2" and rows["b"]["round"] == "baseline")
        t = rows["f2"]["tokens"]
        check("kilo: tokens summed, context = last request", t["processed"] == 2 * 1125 and t["context"] == 1125, str(t))
        check("kilo: aborted run is unfinished", rows["f1"]["finished"] is False and rows["f2"]["finished"] is True)
        check("kilo: no message text stored", "secret" not in open(os.path.join(run, rt.TRACE)).read())
        rt.harvest_kilo(run, db)
        check("kilo: harvesting again does not duplicate rows", len(rt.load_trace(run)) == 6)
        check("kilo: no database is a status, not an error", rt.harvest_kilo(run, db + "x")["status"] == "no-kilo-db")
        bad = os.path.join(tmp, "bad.db")
        open(bad, "w").write("not a database, long enough to be read as a header by sqlite" * 20)
        check("kilo: an unreadable database is a status, not an error",
              rt.harvest_kilo(run, bad)["status"] == "kilo-db-unreadable")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_parse_and_upsert():
    tmp = tempfile.mkdtemp()
    try:
        repo = os.path.join(tmp, "repo")
        run = os.path.join(repo, "theses", "2026-12-01-ACME")
        os.makedirs(os.path.join(run, "reports"))
        json.dump({"schema": 2, "run_id": "ACME"}, open(os.path.join(run, "run_manifest.json"), "w"))
        projects = os.path.join(tmp, "projects")
        prompt = f"Round 1. Run folder: {run}. REPORT_PATH: theses/2026-12-01-ACME/reports/fundamental.md"
        p = write_transcript(projects, "sess-1", "a1", transcript(prompt, repo),
                             {"agentType": "fundamental", "description": "Round 1: fundamental", "model": "opus",
                              "finished": True}, extra_lines=["{not json", "[1, 2]"])
        row = rt.parse_transcript(p, source="test")
        t = row["tokens"]
        check("requests de-duplicated by requestId (2, not 4)", row["requests"] == 2, str(row["requests"]))
        check("processed = all requests summed once",
              t["processed"] == (2 + 8000 + 4000 + 200) + (1 + 500 + 12000 + 400), str(t))
        check("context = the final request's prompt + output", t["context"] == 1 + 500 + 12000 + 400, str(t))
        check("seat, round, tier, run mapped", row["seat"] == "fundamental" and row["round"] == "1"
              and row["tier"] == "opus" and row["run"] == "2026-12-01-ACME" and row["role"] == "seat", str(row))
        check("tool calls counted once per block", row["tools"] == {"Read": 1, "WebFetch": 1, "WebSearch": 1}, str(row["tools"]))
        check("web counts include client tools", row["web_search"] == 2 and row["web_fetch"] == 1, f"{row['web_search']} {row['web_fetch']}")
        check("tool errors counted", row["tool_errors"] == 1)
        check("file paths repo-relative", row["files_read"] == ["theses/R/SHARED_DIGEST.md"], str(row["files_read"]))
        check("wall time from first to last line", row["wall_s"] == 330.0, str(row["wall_s"]))
        check("malformed lines counted, not fatal", row["malformed_lines"] == 2)
        public = json.dumps(rt._public(row))
        check("no message text or private keys stored", "secret" not in public and "huge" not in public
              and "_root_hint" not in public)

        res = rt.harvest(p, root=repo, source="test")
        check("harvest writes the run's trace.jsonl", res["status"] == "ok"
              and os.path.isfile(os.path.join(run, rt.TRACE)), str(res))
        rt.harvest(p, root=repo, source="test")
        check("re-harvest replaces the row (keyed by agent_id)", len(rt.load_trace(run)) == 1)

        # a helper (web-fetch) in the same session, and an Explore agent that only mentions the run
        helper = transcript("Fetch https://example.com/q3 and return verbatim.", repo, agent="h1",
                            t0="2026-12-01T10:02:00.000Z")
        write_transcript(projects, "sess-1", "h1", helper,
                         {"agentType": "web-fetch", "description": "Fetch Q3 release", "model": "haiku"})
        explore = transcript(f"Survey run outputs such as {run}/run_manifest.json", repo, agent="x1")
        write_transcript(projects, "sess-1", "x1", explore,
                         {"agentType": "Explore", "description": "Survey runs", "model": "haiku"})
        out = rt.backfill(projects, filt="Investment-Advisor", root=repo)
        rows = rt.load_trace(run)
        roles = sorted((r["agent_type"], r["role"]) for r in rows)
        check("backfill: helper of a single-run session attached; non-committee mention is not a seat",
              out["runs"].get("2026-12-01-ACME") == 3 and ("web-fetch", "helper") in roles
              and ("Explore", "helper") in roles and ("fundamental", "seat") in roles, f"{out} {roles}")
        man = json.load(open(os.path.join(run, "run_manifest.json")))
        tr = man.get("trace") or {}
        check("backfill writes the manifest trace block", tr.get("seat_runs") == 1 and tr.get("helpers") == 2
              and tr.get("by_tier") == {"opus": 1}, str(tr))

        old = sys.argv
        sys.argv = ["run_cost.py", run, "--from-trace", "--seats", "9"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc.main()
        finally:
            sys.argv = old
        c = json.loads(buf.getvalue())["cost"]
        check("run_cost --from-trace fills tokens/models; explicit flag wins",
              c["seats"] == 9 and c["seats_source"] == "--seats" and c["source"] == "trace"
              and c["models"] == {"opus": 1} and c["subagent_tokens"] == tr["subagent_context_tokens"]
              and c["subagent_tokens_processed"] == tr["subagent_tokens"]["processed"], str(c))

        # the hook: a missing transcript, then a real one; always exit 0
        hook = os.path.join(ROOT, "scripts", "hooks", "subagent_trace.py")
        r = subprocess.run([sys.executable, hook], input=json.dumps({"agent_transcript_path": "/nope.jsonl"}),
                           capture_output=True, text=True)
        check("hook: missing transcript exits 0", r.returncode == 0, r.stderr)
        r = subprocess.run([sys.executable, hook], input="not json", capture_output=True, text=True)
        check("hook: unreadable input exits 0 (observation never blocks)", r.returncode == 0)
        os.remove(os.path.join(run, rt.TRACE))
        r = subprocess.run([sys.executable, hook], input=json.dumps({"agent_transcript_path": p, "cwd": repo}),
                           capture_output=True, text=True)
        check("hook: harvests into the run named in the prompt", r.returncode == 0
              and len(rt.load_trace(run)) == 1, r.stderr)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_general_purpose_seat_and_config_dir():
    tmp = tempfile.mkdtemp()
    old_cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    try:
        repo = os.path.join(tmp, "repo")
        name = "2026-12-02-ACME"
        run = os.path.join(repo, "theses", name)
        os.makedirs(os.path.join(run, "reports"))
        man = {"platform": "claude", "preset": "tiered", "model": "claude-opus-5-5",
               "models_choice": {"baseline": "haiku"},
               "roster": {"voting": ["fundamental"], "overlays": [], "redteam": [],
                          "models": {"fundamental": "sonnet"},
                          "runtime_models": {"fundamental": "sonnet"}}}
        with open(os.path.join(run, "run_manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(man, fh)
        cfg_dir = os.path.join(tmp, "claude-config")
        projects = os.path.join(cfg_dir, "projects")
        prompt = (f"Round 1, seat `fundamental`.\nRun folder: theses/{name}\n"
                  f"REPORT_PATH: theses/{name}/reports/fundamental.md")
        p = write_transcript(projects, "sess-gp", "g1", transcript(prompt, repo, agent="g1"),
                             {"agentType": "general-purpose", "description": "Round 1: fundamental",
                              "model": "opus", "finished": True})
        row = rt.parse_transcript(p, source="test")
        check("general-purpose agent with a REPORT_PATH line is a seat",
              row["role"] == "seat" and row["seat"] == "fundamental" and row["round"] == "1", str(row))
        check("general-purpose seat keeps its real agent type",
              row["agent_type"] == "general-purpose", str(row["agent_type"]))
        helper_prompt = f"Read theses/{name}/SHARED_DIGEST.md and summarise it."
        hp = write_transcript(projects, "sess-gp", "g2", transcript(helper_prompt, repo, agent="g2"),
                              {"agentType": "general-purpose", "description": "Explore the run",
                               "model": "haiku", "finished": True})
        hrow = rt.parse_transcript(hp, source="test")
        check("general-purpose helper with no REPORT_PATH stays a helper",
              hrow["role"] == "helper" and hrow["run"] is None and hrow["seat"] is None, str(hrow))
        os.environ["CLAUDE_CONFIG_DIR"] = cfg_dir
        check("transcripts defaults to CLAUDE_CONFIG_DIR/projects",
              rt.transcripts(filt="Investment-Advisor") == sorted([p, hp]))
        res = rt.backfill(filt="Investment-Advisor", root=repo)
        rows = {r["agent_id"]: r for r in rt.load_trace(run)}
        check("backfill records the general-purpose seat from CLAUDE_CONFIG_DIR",
              res["runs"].get(name) == 2 and rows["g1"]["role"] == "seat"
              and rows["g1"]["agent_type"] == "general-purpose"
              and rows["g2"]["role"] == "helper", f"{res} {rows}")
        m = models.run_models(run)
        check("models.json shows the model the general-purpose seat ran on",
              m["round1"]["voting"]["fundamental"]["used"] == "claude-opus-5-5"
              and m["round1"]["voting"]["fundamental"]["used_source"] == "claude-trace", str(m))
    finally:
        if old_cfg is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = old_cfg
        shutil.rmtree(tmp, ignore_errors=True)


def test_settings_wiring():
    with open(os.path.join(ROOT, ".claude", "settings.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    stops = json.dumps(cfg.get("hooks", {}).get("SubagentStop", []))
    check("SubagentStop runs scripts/hooks/subagent_trace.py", "subagent_trace.py" in stops)
    check("the trace hook does not fail closed", '"onFailure": "block"' not in stops)


if __name__ == "__main__":
    test_pure_helpers()
    test_parse_and_upsert()
    test_kilo()
    test_general_purpose_seat_and_config_dir()
    test_settings_wiring()
    print(f"{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)
