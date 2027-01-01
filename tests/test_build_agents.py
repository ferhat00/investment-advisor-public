"""Tests for scripts/build_agents.py: frontmatter checks, the round-1 / round-2 split, and the
generated round-2 subagents. Offline; reads the persona sources and the generated files.

  python tests/test_build_agents.py
"""
import glob
import os
import re
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import build_agents as ba  # noqa: E402
from vocab import NON_VOTING, REDTEAM_SEATS  # noqa: E402

FAILS = 0
# Inputs a round-1 voting seat may not open (book, house view, draft, book-level pack files);
# same list as the blind-round check in tests/smoke_cli.py.
BOOK_INPUT_RE = re.compile(r"portfolio_context|size_book|HOUSE_VIEW|DRAFT_CONSENSUS|risk_cocrash|"
                           r"systemic_tail|cluster_stress|book_pca|opt\.json|(?<!valuation_)scenario\.json|--book")


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {detail}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def persona(extra="", body="# Identity\n\nx\n"):
    return ("---\nname: demo\ndiscipline: Demo\nactivation: always\nmodel: sonnet\n"
            f"tools: Read\n{extra}---\n\n{body}")


def raises(text):
    try:
        ba.parse_persona(text, "demo.md")
    except ValueError as e:
        return str(e)
    return ""


def test_roster_seats_match_personas():
    whens = ba.roster_when()
    names = {ba.parse_persona(ba.read_text(p), p)[0]["name"] for p in ba.sources()
             if not os.path.relpath(p, ROOT).replace(os.sep, "/").startswith("agents/round2/")}
    check("config/roster.json seats == the persona set", set(whens) == names,
          f"missing {sorted(names - set(whens))}, extra {sorted(set(whens) - names)}")
    out = ba.build()
    check("value's description says force-include only (matrix), not 'any equity'",
          "Use when: force-include only" in out["value.md"].split("\n---\n", 1)[0])


def test_frontmatter():
    check("valid persona parses", not raises(persona()))
    check("unknown key rejected (Claude Code would ignore it silently)",
          "unknown frontmatter key" in raises(persona("efort: high\n")))
    check("unknown model alias rejected", "model" in raises(persona().replace("model: sonnet", "model: gpt")))
    check("unknown effort level rejected", "effort" in raises(persona("effort: extreme\n")))
    check("maxTurns must be a positive integer", "maxTurns" in raises(persona("maxTurns: lots\n")))
    check("round2 needs round2_discipline", "round2_discipline" in raises(persona("round2: demo-r2\n")))
    fm, body = ba.parse_persona(persona("effort: high\nmaxTurns: 40\n"), "demo.md")
    out = ba.render(fm, "<!-- include: seat-rules -->\n<!-- include: verdict-contract -->\n", "demo.md",
                    ba.load_includes())
    head = out.split("\n---\n", 1)[0]
    check("effort and maxTurns pass through to the generated frontmatter",
          "\neffort: high" in head and "\nmaxTurns: 40" in head, head)
    whens = ba.roster_when()
    names = set()
    for p in ba.sources():
        rel = os.path.relpath(p, ROOT).replace(os.sep, "/")
        fm, _ = ba.parse_persona(ba.read_text(p), rel)
        if not rel.startswith("agents/round2/"):
            names.add(fm["name"])
            check(f"{rel}: description 'Use when' comes from config/roster.json",
                  fm["name"] in whens and "activation" not in fm)
        if fm["model"] not in ba.MODELS:
            check(f"model alias valid in {os.path.relpath(p, ROOT)}", False, fm["model"])
            break
    else:
        check("every persona names a valid model alias", True)


def test_select_round():
    s = "A. <!-- round-1 -->One.<!-- /round-1 --> <!-- round-2 -->Two.<!-- /round-2 --> B."
    check("round 1 keeps its block, drops the other, one space left",
          ba.select_round(s, 1, "t") == "A. One. B.", ba.select_round(s, 1, "t"))
    check("round 2 keeps its block", ba.select_round(s, 2, "t") == "A. Two. B.", ba.select_round(s, 2, "t"))
    s2 = "decay<!-- round-2 -->, or argue X<!-- /round-2 -->."
    check("dropped clause before punctuation leaves no gap", ba.select_round(s2, 1, "t") == "decay.")
    s3 = "para 1\n\n<!-- round-2 -->para 2\n<!-- /round-2 -->\npara 3\n"
    check("dropped paragraph leaves one blank line", ba.select_round(s3, 1, "t") == "para 1\n\npara 3\n",
          repr(ba.select_round(s3, 1, "t")))
    check("body without markers is unchanged", ba.select_round("a  b \n\n\n", 1, "t") == "a  b \n\n\n")
    try:
        ba.select_round("x <!-- round-2 -->open", 1, "t")
        check("unbalanced marker rejected", False)
    except ValueError:
        check("unbalanced marker rejected", True)


def test_round2_agents():
    gen = os.path.join(ROOT, ".claude", "agents")
    r2 = ba.round2_agents()
    check("round-2 variants declared for redteam-bear / redteam-tail / quant-researcher-r2 / cro-postdraft",
          r2 == {"redteam-bear": "forensic-bear", "redteam-tail": "tail-risk",
                 "quant-researcher-r2": "quant-researcher", "cro-postdraft": "cro"}, str(r2))
    missing = [s for s in REDTEAM_SEATS if not os.path.isfile(os.path.join(gen, s + ".md"))]
    check("a generated subagent exists for every round-2 report stem", not missing, str(missing))
    for stem, seat in r2.items():
        txt = open(os.path.join(gen, stem + ".md"), encoding="utf-8").read()
        ok = (txt.startswith(f"---\nname: {stem}\n") and f"round-2 `{stem}` pass" in txt
              and f'"seat": "{stem}"' in txt and "<!-- round-" not in txt)
        check(f"{stem}: own name, round-2 preamble, no markers left", ok)
    tail = open(os.path.join(gen, "redteam-tail.md"), encoding="utf-8").read()
    check("redteam-tail carries the book legs (portfolio_context, --book)",
          "portfolio_context.json" in tail and "--book" in tail)
    bear = open(os.path.join(gen, "redteam-bear.md"), encoding="utf-8").read()
    check("redteam-bear carries the pre-mortem and the red-team brief", "pre-mortem" in bear and "red-team-bear brief" in bear)


def test_round1_isolation():
    """A round-1 voting seat's own persona text (shared includes aside) names no book-level input:
    the book reaches it only when a portfolio-action spawn prompt names it."""
    bad = []
    for p in ba.sources():
        rel = os.path.relpath(p, ROOT)
        fm, body = ba.parse_persona(ba.read_text(p), rel)
        if fm["name"] in NON_VOTING or fm.get("category") == "round-2":
            continue
        for n, ln in enumerate(ba.select_round(body, 1, rel).splitlines(), 1):
            if BOOK_INPUT_RE.search(ln):
                bad.append(f"{rel}:{n}")
    check("round-1 voting personas name no book-level input", not bad, " ".join(bad[:6]))
    for seat in ("forensic-bear", "tail-risk", "quant-researcher"):
        txt = open(os.path.join(ROOT, ".claude", "agents", seat + ".md"), encoding="utf-8").read()
        own = txt.split("-->\n", 1)[1].split("### Seat rules", 1)[0]  # body only: the description is for the CIO
        hits = re.findall(r"round[ -]?2|redteam|replicat\w* (?:of|pass)|DRAFT_CONSENSUS", own, re.I)
        check(f"{seat}: round-1 agent has no round-2 instructions", not hits, str(hits[:4]))
    n_src = len([p for p in glob.glob(os.path.join(ROOT, "agents", "*", "*.md"))
                 if not p.endswith("_TEMPLATE.md")])
    n_gen = len(ba.generated())     # perf-*.md are not committee seats
    check(".claude/agents = persona sources + round-2 variants", n_gen == n_src + len(ba.round2_agents()),
          f"gen={n_gen} src={n_src} r2={len(ba.round2_agents())}")


def test_kilo_agents():
    out = ba.build()
    kilo = ba.build_kilo(out)
    check("every seat, round-2 passes included, has a current .kilo/agents file",
          set(kilo) == set(out) and not ba.check(kilo, ba.KILO_DIR), str(ba.check(kilo, ba.KILO_DIR)[:3]))
    check("Kilo and Claude Code seats share one body",
          all(kilo[n].split("\n---\n", 1)[1] == out[n].split("\n---\n", 1)[1] for n in out))
    head = kilo["fundamental.md"].split("\n---\n", 1)[0]
    check("Kilo seat is a subagent on the session's model", "\nmode: subagent\n" in head and "\nmodel:" not in head)
    check("Kilo seat denies by default (no broker tools), before any allow",
          head.index('  "*": deny') < head.index("allow"))
    check("Kilo seat cannot read .env", '    "*.env": deny' in head and '    "*.env.*": deny' in head)
    check("Kilo seat writes only its own report and scratch", [x.strip() for x in head.split("  edit:\n")[1].split("\n")[:3]]
          == ['"*": deny', '"theses/*/reports/fundamental.md": allow', '"theses/*/scratch/*": allow'], head)
    check("a persona without web tools gets none in Kilo", "web" not in kilo["cro.md"].split("permission:")[1].split("---")[0])
    try:
        ba.render_kilo(out["cro.md"].replace("tools: Read", "tools: Telnet, Read"), "demo.md")
        check("an unmapped tool is an error", False)
    except ValueError as e:
        check("an unmapped tool is an error", "Telnet" in str(e))


if __name__ == "__main__":
    test_frontmatter()
    test_roster_seats_match_personas()
    test_select_round()
    test_round2_agents()
    test_round1_isolation()
    test_kilo_agents()
    print(f"{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)
