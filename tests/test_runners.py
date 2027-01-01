"""Every workflow job runs on the self-hosted runner; only the public mirror, which has none, uses
GitHub's free runners. A job on a hosted label in the private repo is billed, or refused. Offline.

  python tests/test_runners.py
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RUNS_ON = ("${{ github.repository == 'ferhat00/investment-advisor-public' && 'ubuntu-latest'"
           " || 'self-hosted' }}")

FAILS = 0


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {detail}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def test_workflows():
    paths = sorted(glob.glob(os.path.join(ROOT, ".github", "workflows", "*.y*ml")))
    check("workflows are found", bool(paths))
    for path in paths:
        name = os.path.basename(path)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        labels = re.findall(r"(?m)^\s*runs-on:(.*)$", text)
        other = [v.strip() for v in labels if v.strip() != RUNS_ON]
        check(f"{name}: every job runs self-hosted", bool(labels) and not other, str(other))
        # On Apple Silicon it installs with sudo, which the runner's service user does not have.
        check(f"{name}: no actions/setup-python (use astral-sh/setup-uv)",
              "uses: actions/setup-python" not in text)


if __name__ == "__main__":
    test_workflows()
    sys.exit(1 if FAILS else 0)
