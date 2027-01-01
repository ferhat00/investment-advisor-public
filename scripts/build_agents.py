"""Generate the project subagents of Claude Code (.claude/agents/<name>.md) and Kilo Code
(.kilo/agents/<name>.md) from the personas.

Source of truth: agents/{analysts,traders,investors,internal}/<name>.md plus the two shared
includes at the agents/ root (_SEAT_RULES.md, _VERDICT_CONTRACT.md). Each persona carries the
markers `<!-- include: seat-rules -->` and `<!-- include: verdict-contract -->`; this script
expands them inline and writes one generated subagent file per persona.

Generated file = YAML frontmatter (name, description, tools, model, plus `effort` / `maxTurns`
when the source sets them), then a `<!-- GENERATED ... -->` line, then the persona body with both
markers expanded. Output is deterministic: UTF-8, LF newlines, no timestamps.

Source frontmatter keys are checked against SOURCE_KEYS: an unknown key is an error, because
Claude Code silently ignores frontmatter it does not know (a misspelt `effort` would do nothing).
`model` must be a known alias and `effort` a known level.

Round split. Text inside `<!-- round-2 -->...<!-- /round-2 -->` is round-2-only and text inside
`<!-- round-1 -->...<!-- /round-1 -->` round-1-only (inline or whole paragraphs). A persona's own
subagent gets the round-1 text, so a round-1 seat never reads its round-2 instructions or the names
of the files it may only open in round 2. A persona with `round2: <stem>` (and
`round2_discipline`, optional `round2_model`) also generates `.claude/agents/<stem>.md`: the same
persona with the round-2 text, a round-2 preamble, and its own name, so the CIO spawns round 2 as a
different subagent type and hooks can tell the rounds apart (ROUND2 below lists the stems).

Kilo Code does not read .claude/agents/, so each file is also written for it: the same body under
Kilo frontmatter (`mode: subagent`, a `permission` block, no `model`, so the seat runs on the
session's model). KILO_TOOLS maps the persona's `tools`; everything else (broker and other MCP
tools, nested tasks) is denied, .env files stay unreadable, shell commands ask, and a seat may write
only its own report and scratch/, the rule scripts/hooks/seat_write_guard.py applies in Claude Code.

Usage:
  python scripts/build_agents.py           write/refresh .claude/agents/*.md and .kilo/agents/*.md
  python scripts/build_agents.py --check   exit 1 listing any generated file that is
                                           missing, stale or orphaned (no source persona)

stdlib only (no PyYAML): the persona frontmatter is flat `key: value` lines.
"""
import argparse
import glob
import os
import re
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
AGENTS = os.path.join(ROOT, "agents")
OUT_DIR = os.path.join(ROOT, ".claude", "agents")
KILO_DIR = os.path.join(ROOT, ".kilo", "agents")
# Claude Code tool -> Kilo permission lines. Kilo applies the last matching rule, so "*" comes first.
KILO_TOOLS = {
    "Read": ['read:', '  "*": allow', '  "*.env": deny', '  "*.env.*": deny', '  "*.env.example": allow'],
    "Grep": ["grep: allow"],
    "Glob": ["glob: allow"],
    "Bash": ["bash: ask"],
    "Write": ['edit:', '  "*": deny', '  "theses/*/reports/{stem}.md": allow', '  "theses/*/scratch/*": allow'],
    "WebSearch": ["websearch: allow"],
    "WebFetch": ["webfetch: allow"],
}
INCLUDES = {"seat-rules": "_SEAT_RULES.md", "verdict-contract": "_VERDICT_CONTRACT.md"}
MARKER_RE = re.compile(r"^<!-- include: ([a-z-]+) -->[ \t]*$", re.MULTILINE)
REQUIRED = ("name", "discipline", "model", "tools")   # + activation on agents/round2/ sources (no roster seat)
SOURCE_KEYS = {"name", "category", "discipline", "horizon", "activation", "weight", "model", "tools",
               "effort", "maxTurns", "round2", "round2_discipline", "round2_model"}
PASSTHROUGH = ("effort", "maxTurns")  # documented Claude Code subagent keys copied to the output
MODELS = {"sonnet", "opus", "haiku", "fable", "inherit"}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
ROSTER = os.path.join(ROOT, "config", "roster.json")
ROUND_RE = re.compile(r"<!-- round-([12]) -->(.*?)<!-- /round-\1 -->", re.DOTALL)
ROUND2_PREAMBLE = """# Round-2 pass: `{stem}`

You are the `{seat}` seat running its **round-2 `{stem}` pass**, after round 1 and after the CIO
wrote `DRAFT_CONSENSUS.md`. Your spawn prompt names your inputs: `DRAFT_CONSENSUS.md`,
`HOUSE_VIEW.md`, the round-1 reports you are to read and, where your pass uses the book,
`portfolio_context.json` and the book-level pack files. Write `reports/{stem}.md` yourself, with
`"seat": "{stem}"` and `"round": 2` in the verdict block. The persona below is the `{seat}` seat's;
its round-1-only instructions have been removed and its round-2 instructions kept.

"""


def read_text(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read().replace("\r\n", "\n")


def parse_persona(text, rel):
    """Split a persona into (frontmatter dict, body). Flat `key: value` frontmatter only."""
    if not text.startswith("---\n"):
        raise ValueError(f"{rel}: no frontmatter")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise ValueError(f"{rel}: unterminated frontmatter")
    fm = {}
    for line in text[4:end].split("\n"):
        if not line.strip():
            continue
        key, sep, val = line.partition(":")
        if not sep:
            raise ValueError(f"{rel}: bad frontmatter line {line!r}")
        fm[key.strip()] = val.strip()
    missing = [k for k in REQUIRED if not fm.get(k)]
    if missing:
        raise ValueError(f"{rel}: frontmatter missing {missing}")
    unknown = sorted(set(fm) - SOURCE_KEYS)
    if unknown:
        raise ValueError(f"{rel}: unknown frontmatter key(s) {unknown} (allowed: {sorted(SOURCE_KEYS)})")
    for key in ("model", "round2_model"):
        if key in fm and fm[key] not in MODELS:
            raise ValueError(f"{rel}: {key} {fm[key]!r} is not one of {sorted(MODELS)}")
    if "effort" in fm and fm["effort"] not in EFFORTS:
        raise ValueError(f"{rel}: effort {fm['effort']!r} is not one of {sorted(EFFORTS)}")
    if "maxTurns" in fm and not (fm["maxTurns"].isdigit() and int(fm["maxTurns"]) > 0):
        raise ValueError(f"{rel}: maxTurns must be a positive integer")
    if "round2" in fm and not fm.get("round2_discipline"):
        raise ValueError(f"{rel}: round2 needs round2_discipline")
    return fm, text[end + 5:].lstrip("\n")


def select_round(body, keep, rel):
    """Keep the round-`keep` blocks' text and drop the other round's blocks. Where a block is
    dropped between two spaces, or before punctuation or a line end, one space goes with it; a
    dropped paragraph leaves no extra blank line. A body without markers is returned unchanged."""
    if "<!-- round-" not in body and "<!-- /round-" not in body:
        return body
    out, pos, dropped = [], 0, False
    for m in ROUND_RE.finditer(body):
        out.append(body[pos:m.start()])
        if m.group(1) == str(keep):
            out.append(m.group(2))
        else:
            dropped = True
            nxt = body[m.end():m.end() + 1]
            if out[-1].endswith(" ") and (nxt in ("", " ", "\n") or nxt in ".,;:)"):
                out[-1] = out[-1][:-1]
        pos = m.end()
    out.append(body[pos:])
    text = "".join(out)
    if "<!-- round-" in text or "<!-- /round-" in text:
        raise ValueError(f"{rel}: unbalanced round marker")
    return re.sub(r"\n{3,}", "\n\n", text) if dropped else text


def load_includes():
    out = {}
    for key, fname in INCLUDES.items():
        txt = read_text(os.path.join(AGENTS, fname)).strip("\n")
        lines = txt.split("\n")
        if lines and lines[0].startswith("<!--") and lines[0].rstrip().endswith("-->"):
            lines = lines[1:]  # drop the include's own doc comment
        out[key] = "\n".join(lines).strip("\n")
    return out


def expand(body, includes, rel):
    seen = set()

    def sub(m):
        key = m.group(1)
        if key not in includes:
            raise ValueError(f"{rel}: unknown include marker {key!r}")
        seen.add(key)
        return includes[key]

    out = MARKER_RE.sub(sub, body)
    missing = sorted(set(INCLUDES) - seen)
    if missing:
        raise ValueError(f"{rel}: missing include marker(s) {missing}")
    if "<!-- include:" in out:
        raise ValueError(f"{rel}: malformed include marker left unexpanded")
    return out


def yaml_str(s):
    s = " ".join(s.split())
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def roster_when():
    """{seat: 'Use when' text} from config/roster.json `seats` (the activation matrix's one source)."""
    import json
    with open(ROSTER, encoding="utf-8") as fh:
        return json.load(fh)["seats"]


def render(fm, body, rel, includes, round_=1, when=None):
    if round_ == 1:
        name, model = fm["name"], fm["model"]
        desc = f"{fm['discipline'].rstrip('. ')}. Use when: {when or fm['activation']}"
        text = select_round(expand(body, includes, rel), 1, rel)
    else:
        name, model = fm["round2"], fm.get("round2_model") or fm["model"]
        desc = (f"{fm['round2_discipline'].rstrip('. ')}. Use when: round 2 only, spawned by the CIO "
                f"in step 4 after DRAFT_CONSENSUS.md exists (round-2 pass of `{fm['name']}`)")
        text = ROUND2_PREAMBLE.format(stem=name, seat=fm["name"]) + select_round(expand(body, includes, rel), 2, rel)
    head = ["---", f"name: {name}", f"description: {yaml_str(desc)}",
            f"tools: {fm['tools']}", f"model: {model}"]
    head += [f"{k}: {fm[k]}" for k in PASSTHROUGH if k in fm]
    head += ["---", ""]
    gen = (f"<!-- GENERATED by scripts/build_agents.py from {rel} "
           "— edit the source, not this file -->")
    return "\n".join(head) + gen + "\n\n" + text.rstrip("\n") + "\n"


def render_kilo(text, rel):
    """The Kilo Code version of a generated Claude Code subagent: same body, Kilo frontmatter."""
    head, body = text[4:].split("\n---\n", 1)
    fm = dict(line.split(": ", 1) for line in head.split("\n"))
    out = ["---", f"description: {fm['description']}", "mode: subagent", "permission:", '  "*": deny']
    for tool in (t.strip() for t in fm["tools"].split(",")):
        if tool not in KILO_TOOLS:
            raise ValueError(f"{rel}: no Kilo permission for tool {tool!r} (add it to KILO_TOOLS)")
        out += ["  " + line.format(stem=fm["name"]) for line in KILO_TOOLS[tool]]
    return "\n".join(out + ["---", ""]) + body


def build_kilo(expected):
    return {name: render_kilo(text, name) for name, text in expected.items()}


def sources():
    out = []
    for p in sorted(glob.glob(os.path.join(AGENTS, "*", "*.md"))):
        if os.path.basename(p) == "_TEMPLATE.md":
            continue
        out.append(p)
    return out


def build():
    """{generated filename: expected text} for every source persona."""
    includes = load_includes()
    whens = roster_when()
    out = {}
    for p in sources():
        rel = os.path.relpath(p, ROOT).replace(os.sep, "/")
        fm, body = parse_persona(read_text(p), rel)
        stem = os.path.splitext(os.path.basename(p))[0]
        if fm["name"] != stem:
            raise ValueError(f"{rel}: frontmatter name {fm['name']!r} != filename {stem!r}")
        if stem + ".md" in out:
            raise ValueError(f"{rel}: duplicate persona name {stem!r}")
        if rel.startswith("agents/round2/"):
            if not fm.get("activation"):
                raise ValueError(f"{rel}: a round-2-only source needs an `activation` line")
        elif stem not in whens:
            raise ValueError(f"{rel}: no `seats` entry for {stem!r} in config/roster.json (its 'Use when' text)")
        elif fm.get("activation"):
            raise ValueError(f"{rel}: drop `activation`; a seat's 'Use when' text lives in config/roster.json `seats`")
        out[stem + ".md"] = render(fm, body, rel, includes, when=whens.get(stem))
        if fm.get("round2"):
            r2 = fm["round2"] + ".md"
            if r2 in out:
                raise ValueError(f"{rel}: duplicate round-2 agent name {fm['round2']!r}")
            out[r2] = render(fm, body, rel, includes, round_=2)
    return out


def round2_agents():
    """{round-2 stem: source seat} from the persona frontmatter."""
    out = {}
    for p in sources():
        rel = os.path.relpath(p, ROOT).replace(os.sep, "/")
        fm, _ = parse_persona(read_text(p), rel)
        if fm.get("round2"):
            out[fm["round2"]] = fm["name"]
    return out


def generated(out_dir=OUT_DIR):
    """Committee agent files on disk. perf-*.md are the performance desk's agents: written by hand,
    not seats, and not this script's business."""
    return {os.path.basename(p) for p in glob.glob(os.path.join(out_dir, "*.md"))
            if not os.path.basename(p).startswith("perf-")}


def check(expected, out_dir=OUT_DIR):
    problems = []
    existing = generated(out_dir)
    label = os.path.relpath(out_dir, ROOT).replace(os.sep, "/")
    for name, text in sorted(expected.items()):
        path = os.path.join(out_dir, name)
        if name not in existing:
            problems.append(f"missing: {label}/{name}")
            continue
        with open(path, "rb") as fh:
            if fh.read().replace(b"\r\n", b"\n") != text.encode("utf-8"):
                problems.append(f"stale: {label}/{name}")
    for name in sorted(existing - set(expected)):
        problems.append(f"orphaned (no source persona): {label}/{name}")
    return problems


def main():
    ap = argparse.ArgumentParser(description="Generate .claude/agents/*.md and .kilo/agents/*.md from agents/**/*.md")
    ap.add_argument("--check", action="store_true",
                    help="verify generated files are current; exit 1 listing any that are not")
    a = ap.parse_args()
    try:
        expected = build()
        kilo = build_kilo(expected)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    if a.check:
        problems = check(expected) + check(kilo, KILO_DIR)
        if problems:
            print("generated subagents out of date -- run: python scripts/build_agents.py",
                  file=sys.stderr)
            for p in problems:
                print("  " + p, file=sys.stderr)
            return 1
        print(f"ok: {len(expected)} generated subagents are current")
        return 0
    for out_dir, files in ((OUT_DIR, expected), (KILO_DIR, kilo)):
        label = os.path.relpath(out_dir, ROOT).replace(os.sep, "/")
        os.makedirs(out_dir, exist_ok=True)
        for name, text in files.items():
            with open(os.path.join(out_dir, name), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
        for name in sorted(generated(out_dir) - set(files)):  # never deleted automatically; --check reports them
            print(f"note: orphaned (no source persona), left in place: {label}/{name}")
        print(f"wrote {len(files)} subagents to {label}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
