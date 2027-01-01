"""Content hash of the committee prompts, so a decision or run can say which prompts produced it.

prompt_sha(root=None) -> 12 hex chars: sha256 over ORCHESTRATOR.md, then every file under agents/
and the optional behaviour-bearing paths in EXTRA (scripts/build_agents.py, which shapes the
generated subagents; scripts/hooks/, which can deny a seat's tool call), sorted by forward-slash
relative path, each fed as
    relpath + NUL + content (CRLF normalised to LF) + NUL.
Pure Python, no git: it works in the public mirror and on a temp root in tests. Missing
ORCHESTRATOR.md or agents/ raises ValueError; a missing EXTRA path is skipped.

The hash covers the personas, including their `model:` tier aliases (sonnet | opus | haiku). The `Model`
machine line records the orchestrating model; the aliases resolve against the harness, so
`roster.models` in the run manifest records them per run.

Library only (listed in PURE_LIBS in tests/smoke_cli.py).
"""
import hashlib
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SHA_LEN = 12
EXTRA = ("scripts/build_agents.py", "scripts/hooks", "config/roster.json", "config/spawn_templates",
         "config/digest_spec.json")


def _walk(root, top):
    out = []
    for dp, dns, fns in os.walk(os.path.join(root, *top.split("/"))):
        dns[:] = [d for d in dns if d != "__pycache__"]
        for fn in fns:
            if not fn.endswith((".pyc", ".pyo")):
                out.append(os.path.relpath(os.path.join(dp, fn), root).replace(os.sep, "/"))
    return out


def _files(root):
    orch = os.path.join(root, "ORCHESTRATOR.md")
    adir = os.path.join(root, "agents")
    if not os.path.isfile(orch):
        raise ValueError(f"prompt_sha: {orch} not found")
    if not os.path.isdir(adir):
        raise ValueError(f"prompt_sha: {adir} not found")
    rels = _walk(root, "agents")
    for extra in EXTRA:
        path = os.path.join(root, *extra.split("/"))
        if os.path.isfile(path):
            rels.append(extra)
        elif os.path.isdir(path):
            rels += _walk(root, extra)
    return ["ORCHESTRATOR.md"] + sorted(rels)


def prompt_sha(root=None):
    """12-hex content hash of ORCHESTRATOR.md + agents/** + EXTRA under `root` (default: this repo)."""
    root = root or ROOT
    h = hashlib.sha256()
    for rel in _files(root):
        with open(os.path.join(root, *rel.split("/")), "rb") as fh:
            data = fh.read().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + data + b"\0")
    return h.hexdigest()[:SHA_LEN]

