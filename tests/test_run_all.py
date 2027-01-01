"""Tests for tests/run_all.py: every test file is found, a failure is reported, and CI and both shell
wrappers use the runner instead of a list of their own. Offline.

  python tests/test_run_all.py
"""
import contextlib
import io
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import run_all  # noqa: E402

FAILS = 0


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {detail}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def test_discovery():
    on_disk = {n for n in os.listdir(HERE) if n.startswith("test_") and n.endswith(".py")}
    names = run_all.discover()
    check("every tests/test_*.py is found once", set(names[:-1]) == on_disk and len(names) == len(on_disk) + 1)
    check("smoke_cli.py runs last", names[-1] == "smoke_cli.py")


def test_failures_are_reported():
    with tempfile.TemporaryDirectory() as tmp:
        for name, body in {"test_good.py": "print('fine')", "test_bad.py": "raise SystemExit(3)",
                           "test_crash.py": "1 / 0", "test_empty.py": "def test_x(): pass",
                           "smoke_cli.py": "import sys; print('smoke'); sys.exit('--offline' not in sys.argv)"}.items():
            with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                fh.write(body + "\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            failed = run_all.run_all(run_all.discover(tmp), tmp, jobs=2, offline=True)
            live = run_all.run_all(["smoke_cli.py"], tmp)
        check("exit codes, crashes and files that ran nothing fail; a pass does not",
              failed == ["test_bad.py", "test_crash.py", "test_empty.py"], str(failed))
        check("a crash's traceback is shown", "ZeroDivisionError" in out.getvalue())
        check("--offline reaches smoke_cli.py only when asked", live == ["smoke_cli.py"], str(live))
        with contextlib.redirect_stdout(io.StringIO()):
            check("a filter that matches nothing fails", run_all.main(["no_such_test"]) == 1)


def test_no_second_list():
    for rel in (".github/workflows/ci.yml", "tests/run_all.sh", "tests/run_all.ps1"):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
            text = fh.read()
        listed = re.findall(r"\btest_\w+\.py", text)
        check(f"{rel} calls run_all.py and lists no test file", "run_all.py" in text and not listed, str(listed))


def main():
    test_discovery()
    test_failures_are_reported()
    test_no_second_list()
    print("all ok" if not FAILS else f"{FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
