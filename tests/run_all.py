"""Run every test. Finds tests/test_*.py by itself, so a new test file runs in CI, on macOS / Linux
and on Windows without being added to any list.

  python tests/run_all.py [--offline] [--jobs N] [--list] [NAME ...]

  --offline   smoke_cli.py skips its two live spot-checks
  --jobs N    test files run side by side (default: 4, or fewer on a small machine; 1 = one by one)
  NAME        only files whose name contains it, e.g. `roster models`

Each file runs as its own process and passes when it exits 0 and printed something (a file that
prints nothing ran no checks). smoke_cli.py runs last and alone,
because it scaffolds run folders in this checkout. Output is printed per file, never interleaved.
Exit code: 0 all passed, 1 any failure or nothing to run.

.github/workflows/ci.yml, run_all.sh and run_all.ps1 all call this file.
"""
import argparse
import glob
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
LAST = "smoke_cli.py"
TIMEOUT = 600


def discover(folder=HERE):
    """Test file names in run order: every test_*.py, then smoke_cli.py."""
    names = sorted(os.path.basename(p) for p in glob.glob(os.path.join(folder, "test_*.py")))
    return names + ([LAST] if os.path.isfile(os.path.join(folder, LAST)) else [])


def run_one(name, folder=HERE, args=()):
    """(name, exit code, seconds, output). A timeout or a crash counts as a failure."""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    t0 = time.monotonic()
    try:
        r = subprocess.run([sys.executable, os.path.join(folder, name), *args], env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=TIMEOUT)
        code, out = r.returncode, r.stdout
        if code == 0 and not out.strip():
            code, out = 1, "printed nothing: no checks ran\n"
    except subprocess.TimeoutExpired as e:
        got = e.stdout or ""
        code, out = 124, (got.decode("utf-8", "replace") if isinstance(got, bytes) else got) + f"\ntimed out after {TIMEOUT}s\n"
    return name, code, time.monotonic() - t0, out


def run_all(names, folder=HERE, jobs=4, offline=False):
    """Run the files and print each one's output. Returns the names that failed."""
    failed = []

    def report(result):
        name, code, secs, out = result
        print(f"\n=== {name}  ({secs:.1f}s)\n{out.rstrip()}", flush=True)
        if code != 0:
            print(f"=== {name} FAILED (exit {code})", flush=True)
            failed.append(name)

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for result in pool.map(lambda n: run_one(n, folder), [n for n in names if n != LAST]):
            report(result)
    if LAST in names:
        report(run_one(LAST, folder, ["--offline"] if offline else []))
    return failed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*", metavar="NAME")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    ap.add_argument("--list", action="store_true", help="print the files that would run")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    names = [n for n in discover() if not a.names or any(x in n for x in a.names)]
    if a.list:
        print("\n".join(names))
        return 0 if names else 1
    if not names:
        print("TESTS FAILED: no test file matches")
        return 1
    t0 = time.monotonic()
    failed = run_all(names, jobs=a.jobs, offline=a.offline)
    print(f"\n{len(names)} test files in {time.monotonic() - t0:.0f}s")
    if failed:
        print(f"TESTS FAILED ({len(failed)}): {', '.join(failed)}")
        return 1
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
