"""Run trace: what each subagent of a committee run did and cost, read from Claude Code's own
transcripts (or, for a Kilo Code run, from Kilo's local database: see `harvest_kilo`). This replaces the token and wall-time numbers that run logs used to type in by hand.

  python run_trace.py harvest <agent-transcript.jsonl> [--root R]
  python run_trace.py backfill [--since YYYY-MM-DD] [--projects DIR] [--filter TEXT] [--root R]
                               [--run RUN_ID] [--dry-run]
  python run_trace.py kilo <run_dir> [--db PATH]
  python run_trace.py summary <run_dir> [--write] [--projects DIR]

Source. Claude Code keeps each subagent's transcript at
  ${CLAUDE_CONFIG_DIR:-~/.claude}/projects/<project>/<session>/subagents/agent-<id>.jsonl
with a sibling agent-<id>.meta.json ({agentType, description, model, finished, ...}). Transcripts
are deleted after `cleanupPeriodDays` (default 30), so `backfill` should run soon after a run.
One API request is logged as several assistant lines (one per content block) that repeat the same
`usage`, so requests are de-duplicated by `requestId`. The format is not documented: every field is
read defensively and unparseable lines are counted, never fatal.

Mapping. A subagent belongs to the run named in its spawn prompt (`Run folder: ...theses/<run>`,
else the first `theses/<run>` path). Its seat is the `REPORT_PATH:` stem, else a "report stem"
phrase, else the reports/<stem>.md it is told to write, else its agent type. A `general-purpose`
subagent whose prompt carries a `REPORT_PATH:` line is a seat too: that is the fallback when the
host has no project agent types, and its row keeps `agent_type: general-purpose`. Subagents with
no run path (web-fetch, Explore) are `helper` rows, attached to a run only by
`backfill`/`summary` when their session served exactly one run.

<run>/trace.jsonl holds one JSON object per subagent, keyed by agent_id (a re-harvest replaces the
row): {v, run, agent_id, session, transcript, agent_type, seat, round, role, description, model,
tier, requested_model, effort, start, end, wall_s, requests, tokens: {input, cache_write,
cache_read, output, processed, context}, web_search, web_fetch, tools: {name: n}, tool_errors,
files_read, urls, searches, finished, malformed_lines, source}.
  tokens.context   = the final request's prompt + output: the figure the Agent tool reports, and
                     what run logs recorded by hand until now;
  tokens.processed = every request summed, cache reads included (what the run actually consumed).
No message text is stored. Paths are repo-relative and the home directory is written as "~".

`summary --write` merges a `trace` block into run_manifest.json (seats, helpers, by_tier, tokens,
cio = main-session usage when that session served this run only, wall_min, web counts, tool errors).
`tools/run_cost.py --from-trace` fills the `cost` block from it. Observation only: nothing here
touches a broker, a decision or a report.
"""
import argparse
import datetime
import glob
import json
import os
import re
import sqlite3
import urllib.parse
from collections import Counter
from contextlib import closing

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
HOME = os.path.expanduser("~")


def default_projects():
    """Claude Code's projects folder: $CLAUDE_CONFIG_DIR/projects when set, else ~/.claude/projects."""
    return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude"), "projects")


PROJECTS = default_projects()
KILO_DB = os.path.join(HOME, ".local", "share", "kilo", "kilo.db")
KILO = "kilo-db"           # `source` of rows read from Kilo's database
TRACE = "trace.jsonl"
GATE_DIR = ".gate"         # stop-gate records, one per subagent (scripts/hooks/seat_stop_lint.py)
V = 1
MAX_LIST = 200

_RUN = r"(\d{4}-\d{2}-\d{2}-[A-Za-z0-9._^=&-]+)"
RUN_FOLDER_RE = re.compile(r"Run folder:[^\n]*?theses/" + _RUN, re.I)
RUN_RE = re.compile(r"theses/" + _RUN)
ABS_RUN_RE = re.compile(r"(/[^\s`'\"()]+?)/theses/" + _RUN)
REPORT_PATH_RE = re.compile(r"REPORT_PATH:\s*\S*?reports/([A-Za-z0-9_-]+)\.md")
STEM_RE = re.compile(r"report stem(?: and seat)?[^A-Za-z0-9`\n]{0,6}`?([a-z0-9][a-z0-9-]*)", re.I)
WRITE_RE = re.compile(r"\b(?:write|save|report)\b[^\n]{0,80}?reports/([A-Za-z0-9_-]+)\.md", re.I)
ROUND2_STEMS = ("redteam-",)


def _main_checkout(root):
    """A worktree under <repo>/.claude/worktrees/<name> -> <repo>; anything else unchanged."""
    marker = os.sep + os.path.join(".claude", "worktrees") + os.sep
    return root.split(marker)[0] if marker in root else root


def scrub(s):
    """Never write the home directory, plain or as Claude Code encodes it in folder names:
    '/Users/x/...' -> '~/...', '-Users-x-Documents-...' -> '~-Documents-...'."""
    if not isinstance(s, str) or not HOME or HOME == "/":
        return s
    for needle in (HOME, HOME.replace(os.sep, "-")):
        s = s.replace(needle, "~")
    return s


def clean_run_id(run):
    return run.rstrip(".,;:") if run else run


def tier_of(model):
    m = (model or "").lower()
    for t in ("opus", "sonnet", "haiku", "fable"):
        if t in m:
            return t
    return m or None


def read_jsonl(path):
    """-> (rows, malformed_count). Blank lines are skipped; a line that is not a JSON object counts."""
    rows, bad = [], 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if isinstance(obj, dict):
                rows.append(obj)
            else:
                bad += 1
    return rows, bad


def read_meta(transcript):
    p = transcript[: -len(".jsonl")] + ".meta.json" if transcript.endswith(".jsonl") else transcript + ".meta.json"
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def first_prompt(rows):
    for r in rows:
        if r.get("type") != "user":
            continue
        c = (r.get("message") or {}).get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            texts = [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"]
            if texts:
                return "\n".join(texts)
    return ""


def find_run(prompt):
    m = RUN_FOLDER_RE.search(prompt or "") or RUN_RE.search(prompt or "")
    return clean_run_id(m.group(1)) if m else None


def prompt_root(prompt, run):
    """The absolute checkout the prompt names for `run` (a worktree, usually), if any."""
    for m in ABS_RUN_RE.finditer(prompt or ""):
        if clean_run_id(m.group(2)) == run:
            return m.group(1)
    return None


def find_seat(prompt, agent_type):
    for rx in (REPORT_PATH_RE, STEM_RE, WRITE_RE):
        m = rx.search(prompt or "")
        if m:
            return m.group(1).lower()
    return agent_type


def find_round(seat, description, prompt):
    """'1' | '2' | 'overlay' | 'quarantine' | 'baseline' | None. The short spawn description is
    trusted first; the prompt only for round/overlay/baseline (round-1 prompts mention the digest's
    QUARANTINED list, so 'quarantine' is read from the description alone)."""
    if seat and (seat.startswith(ROUND2_STEMS) or seat.endswith("-r2") or seat == "cro-postdraft"):
        return "2"
    checks = [("2", r"\bround[\s:-]*(?:2|two)\b"), ("quarantine", r"quarantine"),
              ("overlay", r"\boverlay\b"), ("baseline", r"\b(?:baseline|single-shot)\b"),
              ("1", r"\bround[\s:-]*(?:1|one)\b")]
    for label, rx in checks:
        if re.search(rx, description or "", re.I):
            return label
    head = (prompt or "")[:800]
    for label, rx in (checks[0], checks[4], checks[2], ("baseline", r"\bsingle-shot\b")):
        if re.search(rx, head, re.I):
            return label
    return None


def committee_agents(root=ROOT):
    """Names of the generated committee subagents (.claude/agents/*.md); None if the folder is absent."""
    d = os.path.join(root, ".claude", "agents")
    if not os.path.isdir(d):
        return None
    return {f[:-3] for f in os.listdir(d) if f.endswith(".md") and not f.startswith("perf-")}   # perf-*: not seats


def _rel(path, cwd):
    if not isinstance(path, str):
        return None
    if cwd and path.startswith(cwd.rstrip("/") + "/"):
        return path[len(cwd.rstrip("/")) + 1:]
    return scrub(path)


def _ts(s):
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _usage_total(u):
    return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                            "cache_read_input_tokens", "output_tokens"))


def usage_of(rows):
    """De-duplicated per-request usage -> (tokens dict, requests, models Counter, web_search, web_fetch)."""
    req = {}
    for i, r in enumerate(rows):
        if r.get("type") != "assistant":
            continue
        msg = r.get("message") or {}
        u = msg.get("usage")
        if not isinstance(u, dict):
            continue
        key = r.get("requestId") or msg.get("id") or f"line{i}"
        req[key] = (u, msg.get("model"))  # later lines of one request repeat the usage
    tok = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    models, ws, wf, last = Counter(), 0, 0, None
    for u, model in req.values():
        tok["input"] += int(u.get("input_tokens") or 0)
        tok["cache_write"] += int(u.get("cache_creation_input_tokens") or 0)
        tok["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
        tok["output"] += int(u.get("output_tokens") or 0)
        stu = u.get("server_tool_use") or {}
        ws += int(stu.get("web_search_requests") or 0)
        wf += int(stu.get("web_fetch_requests") or 0)
        if model and not str(model).startswith("<"):
            models[model] += 1
        last = u
    tok["processed"] = tok["input"] + tok["cache_write"] + tok["cache_read"] + tok["output"]
    tok["context"] = _usage_total(last) if last else 0
    return tok, len(req), models, ws, wf


def parse_agent(rows, meta, malformed=0, transcript=None, source="harvest"):
    """Pure: transcript rows + meta -> one trace row (run may be None for helpers)."""
    prompt = first_prompt(rows)
    agent_type = meta.get("agentType")
    description = meta.get("description")
    run = find_run(prompt)
    committee = committee_agents()
    baseline = re.search(r"baseline|single-shot", description or "", re.I)
    # Where the host has no project agent types, a seat runs as general-purpose with the seat's
    # prompt verbatim; the REPORT_PATH line still identifies its seat. Keep its real agent type.
    fallback_seat = agent_type == "general-purpose" and REPORT_PATH_RE.search(prompt or "")
    if run and committee is not None and agent_type not in committee \
            and not baseline and not fallback_seat:
        run = None  # a helper (Explore, web-fetch, ...) that merely mentions a run path
    seat = find_seat(prompt, agent_type) if run else None
    cwd = next((r.get("cwd") for r in rows if r.get("cwd")), None)
    tok, nreq, models, ws, wf = usage_of(rows)
    rnd = find_round(seat, description, prompt) if run else None
    if rnd == "baseline":
        seat = "baseline"
    tools, seen_blocks = Counter(), set()
    files, urls, searches = [], [], []
    errors = 0
    effort = None
    for r in rows:
        t = r.get("type")
        content = (r.get("message") or {}).get("content")
        if t == "assistant":
            effort = r.get("effort") or effort
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict) or b.get("type") != "tool_use":
                    continue
                bid = b.get("id") or id(b)
                if bid in seen_blocks:
                    continue
                seen_blocks.add(bid)
                name, inp = b.get("name") or "?", b.get("input") or {}
                tools[name] += 1
                if name == "Read" and inp.get("file_path"):
                    p = _rel(inp["file_path"], cwd)
                    if p and p not in files:
                        files.append(p)
                elif name == "WebFetch" and inp.get("url"):
                    if inp["url"] not in urls:
                        urls.append(inp["url"])
                elif name == "WebSearch" and inp.get("query"):
                    if inp["query"] not in searches:
                        searches.append(inp["query"])
        elif t == "user" and isinstance(content, list):
            errors += sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_result"
                          and b.get("is_error"))
    stamps = [x for x in (_ts(r.get("timestamp")) for r in rows if r.get("timestamp")) if x]
    start, end = (min(stamps), max(stamps)) if stamps else (None, None)
    model = models.most_common(1)[0][0] if models else None
    agent_id = next((r.get("agentId") for r in rows if r.get("agentId")), None)
    if not agent_id and transcript:
        agent_id = os.path.basename(transcript)[len("agent-"):].split(".")[0]
    tr = None
    if transcript:
        parts = os.path.normpath(transcript).split(os.sep)
        tr = "/".join(parts[-3:]) if len(parts) >= 3 else os.path.basename(transcript)  # no project dir: it encodes the home path
    return {
        "v": V, "run": run, "agent_id": agent_id,
        "session": next((r.get("sessionId") for r in rows if r.get("sessionId")), None),
        "transcript": tr, "agent_type": agent_type, "seat": seat,
        "round": rnd,
        "role": "seat" if run else "helper",
        "description": scrub(description), "model": model, "tier": tier_of(model or meta.get("model")),
        "requested_model": meta.get("model"), "effort": effort,
        "start": start.isoformat().replace("+00:00", "Z") if start else None,
        "end": end.isoformat().replace("+00:00", "Z") if end else None,
        "wall_s": round((end - start).total_seconds(), 1) if start else None,
        "requests": nreq, "tokens": tok, "web_search": ws + tools.get("WebSearch", 0),
        "web_fetch": wf + tools.get("WebFetch", 0),
        "tools": dict(sorted(tools.items())), "tool_errors": errors,
        "files_read": files[:MAX_LIST], "urls": [scrub(u) for u in urls[:MAX_LIST]],
        "searches": searches[:MAX_LIST], "finished": meta.get("finished"),
        "malformed_lines": malformed, "source": source,
        "_root_hint": prompt_root(prompt, run) if run else None, "_cwd": cwd,
    }


def parse_transcript(path, source="harvest"):
    rows, bad = read_jsonl(path)
    return parse_agent(rows, read_meta(path), bad, transcript=path, source=source)


def _public(row):
    return {k: v for k, v in row.items() if not k.startswith("_")}


def run_dir_for(row, root=None, strict=False):
    """First existing theses/<run> among: explicit root, the prompt's checkout, the subagent cwd, this
    repo. strict=True looks in `root` only (backfill must not write into another session's checkout)."""
    if not row.get("run"):
        return None
    bases = (root,) if strict else (root, row.get("_root_hint"), row.get("_cwd"), ROOT)
    for base in bases:
        if base:
            d = os.path.join(base, "theses", row["run"])
            if os.path.isdir(d):
                return d
    return None


def load_trace(run_dir):
    p = os.path.join(run_dir, TRACE)
    if not os.path.isfile(p):
        return []
    rows, _ = read_jsonl(p)
    return rows


class _Lock:
    """Advisory lock on <run_dir>/.trace.lock where fcntl exists (parallel SubagentStop hooks)."""

    def __init__(self, run_dir):
        self.path = os.path.join(run_dir, ".trace.lock")
        self.fh = None

    def __enter__(self):
        try:
            import fcntl
            self.fh = open(self.path, "w")
            fcntl.flock(self.fh, fcntl.LOCK_EX)
        except (ImportError, OSError):
            self.fh = None
        return self

    def __exit__(self, *exc):
        if self.fh:
            self.fh.close()
            try:
                os.remove(self.path)
            except OSError:
                pass


def upsert(run_dir, new_rows):
    """Replace rows with the same agent_id, append the rest; write sorted by start time."""
    with _Lock(run_dir):
        rows = {r.get("agent_id"): r for r in load_trace(run_dir)}
        for r in new_rows:
            rows[r.get("agent_id")] = _public(r)
        out = sorted(rows.values(), key=lambda r: (r.get("start") or "", r.get("agent_id") or ""))
        tmp = os.path.join(run_dir, TRACE + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            for r in out:
                fh.write(json.dumps(r, sort_keys=True) + "\n")
        os.replace(tmp, os.path.join(run_dir, TRACE))
    return len(out)


def attach_gate(row, run_dir):
    """Copy the stop gate's record for this subagent (<run>/.gate/<agent_id>.json, written by
    scripts/hooks/seat_stop_lint.py) into the trace row. Returns the row (a new dict when it changed)."""
    p = os.path.join(run_dir, GATE_DIR, f"{row.get('agent_id')}.json")
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return row
    checks = d.get("checks") if isinstance(d, dict) else None
    if not isinstance(checks, list) or not checks:
        return row
    last = checks[-1] if isinstance(checks[-1], dict) else {}
    gate = {"blocks": int(d.get("blocks") or 0), "checks": len(checks), "final": d.get("final"),
            "errors": list(last.get("errors") or [])[:5], "isolation": list(last.get("isolation") or [])[:5]}
    return row if row.get("gate") == gate else dict(row, gate=gate)


def harvest(path, root=None, source="hook"):
    """One subagent transcript -> upsert into its run's trace.jsonl. -> {status, run, agent_id, run_dir}."""
    row = parse_transcript(path, source=source)
    if not row["run"]:
        return {"status": "no-run", "agent_id": row["agent_id"]}
    d = run_dir_for(row, root)
    if not d:
        return {"status": "run-folder-missing", "run": row["run"], "agent_id": row["agent_id"]}
    upsert(d, [attach_gate(row, d)])
    return {"status": "ok", "run": row["run"], "agent_id": row["agent_id"], "run_dir": scrub(d)}


def _ms(v):
    return datetime.datetime.fromtimestamp(v / 1000, datetime.timezone.utc) if v else None


def _loads(s):
    try:
        d = json.loads(s or "{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def parse_kilo(session, messages, parts):
    """Pure: one Kilo child session -> a trace row, or None when its prompt is not a seat's.
    session: (id, parent_id, title, directory, agent); messages / parts: their `data` objects in time
    order, each message with `_t` (ms). Same fields as parse_agent; no message text is kept."""
    sid, parent, title, cwd, agent = session
    prompt = next((p.get("text") or "" for p in parts if p.get("_role") == "user" and p.get("type") == "text"), "")
    run = find_run(prompt)
    baseline = find_round(None, title, "") == "baseline"
    if not run or not (baseline or REPORT_PATH_RE.search(prompt)):
        return None
    seat = "baseline" if baseline else find_seat(prompt, agent)
    replies = [m for m in messages if m.get("role") == "assistant"]
    tok, models = Counter(input=0, cache_write=0, cache_read=0, output=0), Counter()
    context = 0
    for m in replies:
        t = m.get("tokens") or {}
        cache = t.get("cache") or {}
        one = {"input": t.get("input"), "cache_write": cache.get("write"), "cache_read": cache.get("read"),
               "output": (t.get("output") or 0) + (t.get("reasoning") or 0)}
        one = {k: int(v or 0) for k, v in one.items()}
        tok.update(one)
        context = sum(one.values()) or context     # an aborted last request reports zeros
        if m.get("modelID"):
            models[(m.get("providerID"), m["modelID"])] += 1
    tools, errors, files, urls = Counter(), 0, [], []
    for p in parts:
        if p.get("type") != "tool":
            continue
        name, state = p.get("tool") or "?", p.get("state") or {}
        inp = state.get("input") or {}
        tools[name] += 1
        errors += state.get("status") == "error"
        if name == "read" and inp.get("filePath") and _rel(inp["filePath"], cwd) not in files:
            files.append(_rel(inp["filePath"], cwd))
        if name == "webfetch" and inp.get("url") and inp["url"] not in urls:
            urls.append(inp["url"])
    (provider, model), _ = models.most_common(1)[0] if models else ((None, None), 0)
    stamps = [m["_t"] for m in messages if m.get("_t")]
    start, end = (_ms(min(stamps)), _ms(max(stamps))) if stamps else (None, None)
    last = replies[-1] if replies else {}
    return {
        "v": V, "run": run, "agent_id": sid, "session": parent, "transcript": "kilo.db", "agent_type": agent,
        "seat": seat, "round": "baseline" if baseline else find_round(seat, title, prompt), "role": "seat",
        "description": scrub(title), "model": model, "provider": provider, "tier": tier_of(model),
        "requested_model": None, "effort": None,
        "start": start.isoformat().replace("+00:00", "Z") if start else None,
        "end": end.isoformat().replace("+00:00", "Z") if end else None,
        "wall_s": round((end - start).total_seconds(), 1) if start else None,
        "requests": len(replies),
        "tokens": dict(tok, processed=sum(tok.values()), context=context),
        "web_search": tools.get("websearch", 0), "web_fetch": tools.get("webfetch", 0),
        "tools": dict(sorted(tools.items())), "tool_errors": errors, "files_read": files[:MAX_LIST],
        "urls": [scrub(u) for u in urls[:MAX_LIST]], "searches": [],
        "finished": last.get("finish") == "stop" and not last.get("error"),
        "malformed_lines": 0, "source": KILO,
    }


def harvest_kilo(run_dir, db=None):
    """Rows for every Kilo subagent of this run -> its trace.jsonl. Opens the database read-only and
    never raises over it: Kilo may be absent (CI, another machine) or may have changed its schema."""
    db, run = db or KILO_DB, os.path.basename(os.path.normpath(run_dir))
    if not os.path.isfile(db):
        return {"status": "no-kilo-db", "run": run}
    rows = []
    try:
        with closing(sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=10)) as con:
            kids = con.execute(
                "select s.id, s.parent_id, s.title, s.directory, s.agent from session s where s.parent_id is not null "
                "and exists (select 1 from part p where p.session_id = s.id and instr(p.data, ?)) "
                "order by s.time_created", (f"theses/{run}",)).fetchall()
            for s in kids:
                msgs = {i: dict(_loads(d), _t=t) for i, t, d in con.execute(
                    "select id, time_created, data from message where session_id = ? order by time_created, id", s[:1])}
                parts = [dict(_loads(d), _role=(msgs.get(m) or {}).get("role")) for m, d in con.execute(
                    "select message_id, data from part where session_id = ? order by time_created, id", s[:1])]
                row = parse_kilo(s, list(msgs.values()), parts)
                if row and row["run"] == run:
                    rows.append(row)
    except sqlite3.Error as e:
        return {"status": "kilo-db-unreadable", "run": run, "error": str(e)}
    if rows:
        upsert(run_dir, rows)
    return {"status": "ok" if rows else "no-sessions", "run": run, "rows": len(rows)}


def seat_models(run_dir):
    """{seat: (model, source)} from trace.jsonl. A respawned seat counts its latest finished
    subagent, else its latest one (a seat can be cut off after its report was written)."""
    best = {}
    for r in load_trace(run_dir):
        if r.get("seat") and r.get("model"):
            key = (r.get("finished") is not False, r.get("start") or "")
            if r["seat"] not in best or key >= best[r["seat"]][0]:
                best[r["seat"]] = (key, r["model"], KILO if r.get("source") == KILO else "claude-trace")
    return {s: v[1:] for s, v in best.items()}


def _session_runs(rows):
    by = {}
    for r in rows:
        if r.get("run"):
            by.setdefault(r.get("session"), set()).add(r["run"])
    return by


HELPER_WINDOW_H = 12


def attach_helpers(rows):
    """Helpers (no run) whose session served exactly one run, and that started within
    HELPER_WINDOW_H hours of that run's seats, are attributed to that run."""
    runs = _session_runs(rows)
    win = {}
    for r in rows:
        t0, t1 = _ts(r.get("start")), _ts(r.get("end"))
        if r.get("run") and t0 and t1:
            lo, hi = win.get(r["run"], (t0, t1))
            win[r["run"]] = (min(lo, t0), max(hi, t1))
    pad = datetime.timedelta(hours=HELPER_WINDOW_H)
    out = []
    for r in rows:
        if not r.get("run"):
            s = runs.get(r.get("session")) or set()
            if len(s) != 1:
                continue
            run = next(iter(s))
            t = _ts(r.get("start"))
            lo, hi = win.get(run, (None, None))
            if not (t and lo and lo - pad <= t <= hi + pad):
                continue
            r = dict(r, run=run)
            r["_root_hint"] = next((x.get("_root_hint") for x in rows if x.get("run") == r["run"]
                                    and x.get("_root_hint")), None)
        out.append(r)
    return out


def transcripts(projects=None, filt=None, since=None):
    projects = default_projects() if projects is None else projects
    pat = os.path.join(projects, "*", "*", "subagents", "agent-*.jsonl")
    out = []
    for p in sorted(glob.glob(pat)):
        proj = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(p))))
        if filt and filt not in proj:
            continue
        if since:
            mt = datetime.datetime.fromtimestamp(os.path.getmtime(p), datetime.timezone.utc).date().isoformat()
            if mt < since:
                continue
        out.append(p)
    return out


def backfill(projects=None, filt=None, since=None, root=None, only_run=None, dry_run=False):
    projects = default_projects() if projects is None else projects
    parsed = [parse_transcript(p, source="backfill") for p in transcripts(projects, filt, since)]
    rows = attach_helpers(parsed)
    by_dir, missing = {}, Counter()
    for r in rows:
        if only_run and r["run"] != only_run:
            continue
        d = run_dir_for(r, root or ROOT, strict=True)
        if not d:
            missing[r["run"]] += 1
            continue
        by_dir.setdefault(d, []).append(attach_gate(r, d))
    written = {}
    for d, rs in sorted(by_dir.items()):
        written[os.path.basename(d)] = len(rs) if dry_run else upsert(d, rs)
        if not dry_run:
            write_summary(d, projects)
    return {"transcripts": len(parsed), "runs": written, "run_folders_missing": dict(missing),
            "dry_run": dry_run}


def _session_file(session, projects=None):
    projects = default_projects() if projects is None else projects
    hits = glob.glob(os.path.join(projects, "*", f"{session}.jsonl")) if session else []
    return hits[0] if hits else None


def _runs_in_session(session, projects=None):
    projects = default_projects() if projects is None else projects
    runs = set()
    for p in glob.glob(os.path.join(projects, "*", session, "subagents", "agent-*.jsonl")):
        rows, _ = read_jsonl(p)
        run = find_run(first_prompt(rows))
        if run:
            runs.add(run)
    return runs


def cio_usage(run, sessions, projects=None):
    """Main-session (CIO) usage, only when each session served this run alone."""
    projects = default_projects() if projects is None else projects
    out = {"sessions": len(sessions), "tokens": None, "wall_min": None}
    tok, ctx_peak, stamps = Counter(), 0, []
    for s in sorted(x for x in sessions if x):
        f = _session_file(s, projects)
        if not f:
            out["note"] = "main-session transcript not found (cleaned up?)"
            return out
        others = _runs_in_session(s, projects) - {run}
        if others:
            out["note"] = f"session also served {sorted(others)}; not apportioned"
            return out
        rows, _ = read_jsonl(f)
        t, _, _, _, _ = usage_of(rows)
        for k, v in t.items():
            if k != "context":
                tok[k] += v
        ctx_peak = max(ctx_peak, t["context"])
        stamps += [x for x in (_ts(r.get("timestamp")) for r in rows if r.get("timestamp")) if x]
    if stamps:
        out["wall_min"] = round((max(stamps) - min(stamps)).total_seconds() / 60, 1)
    out["tokens"] = dict(tok, context_final=ctx_peak)
    return out


def summarise(rows, cio=None):
    """Pure: trace rows -> the run_manifest `trace` block."""
    seats = [r for r in rows if r.get("role") == "seat"]
    helpers = [r for r in rows if r.get("role") != "seat"]
    tok = Counter()
    for r in rows:
        for k, v in (r.get("tokens") or {}).items():
            tok[k] += int(v or 0)
    by_tier = Counter(r.get("tier") or "?" for r in seats)
    starts = [x for x in (_ts(r.get("start")) for r in seats) if x]
    ends = [x for x in (_ts(r.get("end")) for r in seats) if x]
    by_round = Counter(r.get("round") or "?" for r in seats)
    block = {
        "seat_runs": len(seats),
        "distinct_seats": len({r.get("seat") for r in seats if r.get("seat") and r.get("round") != "baseline"}),
        "seat_runs_by_round": dict(sorted(by_round.items())),
        "helpers": len(helpers), "by_tier": dict(sorted(by_tier.items())),
        "subagent_tokens": dict(tok),
        "subagent_context_tokens": tok.get("context", 0),
        "subagent_span_min": round((max(ends) - min(starts)).total_seconds() / 60, 1) if starts and ends else None,
        "web_search": sum(int(r.get("web_search") or 0) for r in rows),
        "web_fetch": sum(int(r.get("web_fetch") or 0) for r in rows),
        "tool_errors": sum(int(r.get("tool_errors") or 0) for r in rows),
        "unfinished": sorted(r.get("seat") or r.get("agent_type") or "?" for r in rows if r.get("finished") is False),
        "gate_blocks": sum(int((r.get("gate") or {}).get("blocks") or 0) for r in rows),
        "gate_failed": sorted(r.get("seat") or "?" for r in rows
                              if (r.get("gate") or {}).get("final") not in (None, "ok")),
        "generated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if cio is not None:
        block["cio"] = cio
    return block


def write_summary(run_dir, projects=None, write=True):
    projects = default_projects() if projects is None else projects
    rows = load_trace(run_dir)
    synced = [attach_gate(r, run_dir) for r in rows]     # a stop gate may finish after the trace hook
    if write and any(a is not b for a, b in zip(synced, rows)):
        upsert(run_dir, synced)
    rows = synced
    run = os.path.basename(os.path.normpath(run_dir))
    cio = cio_usage(run, {r.get("session") for r in rows}, projects) if rows else None
    block = summarise(rows, cio)
    path = os.path.join(run_dir, "run_manifest.json")
    if write and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        manifest["trace"] = block
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
            fh.write("\n")
    return block


def main():
    from common import jprint, main_guard  # heavy imports only on the CLI path, not in the hook

    def _main():
        ap = argparse.ArgumentParser(description="Per-subagent run trace from Claude Code transcripts")
        sub = ap.add_subparsers(dest="cmd", required=True)
        h = sub.add_parser("harvest", help="record one subagent transcript in its run's trace.jsonl")
        h.add_argument("transcript")
        h.add_argument("--root", default=None)
        b = sub.add_parser("backfill", help="harvest every transcript still on disk")
        b.add_argument("--since", default=None, help="YYYY-MM-DD: only transcripts modified on/after")
        b.add_argument("--projects", default=None,
                       help="Claude Code projects folder (default: $CLAUDE_CONFIG_DIR/projects or ~/.claude/projects)")
        b.add_argument("--filter", default=os.path.basename(_main_checkout(ROOT)),
                       help="substring of the projects folder name (default: this repo's name)")
        b.add_argument("--root", default=ROOT, help="checkout whose theses/ receives the traces")
        b.add_argument("--run", default=None)
        b.add_argument("--dry-run", action="store_true")
        k = sub.add_parser("kilo", help="record a Kilo Code run's subagents from Kilo's local database")
        k.add_argument("run_dir")
        k.add_argument("--db", default=KILO_DB)
        s = sub.add_parser("summary", help="aggregate <run_dir>/trace.jsonl")
        s.add_argument("run_dir")
        s.add_argument("--write", action="store_true", help="merge the block into run_manifest.json")
        s.add_argument("--projects", default=None,
                       help="Claude Code projects folder (default: $CLAUDE_CONFIG_DIR/projects or ~/.claude/projects)")
        a = ap.parse_args()
        if a.cmd == "harvest":
            jprint(harvest(a.transcript, a.root, source="harvest"))
        elif a.cmd == "backfill":
            jprint(backfill(a.projects, a.filter, a.since, a.root, a.run, a.dry_run))
        elif a.cmd == "kilo":
            jprint(harvest_kilo(a.run_dir, a.db))
        else:
            if not os.path.isfile(os.path.join(a.run_dir, TRACE)):
                raise ValueError(f"no {TRACE} in {a.run_dir}: run `run_trace.py backfill --run <run>` first")
            jprint({"run_dir": a.run_dir, "written": a.write,
                    "trace": write_summary(a.run_dir, a.projects, write=a.write)})

    main_guard(_main)


if __name__ == "__main__":
    main()
