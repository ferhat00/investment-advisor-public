"""Tests for tools/py, the repo Python launcher seats use instead of a bare `python3` (some hosts'
python3 has no numpy). Offline.

  python tests/test_launcher.py

1. The real launcher runs tools' --help with no virtualenv on PATH: on a dev machine it finds the
   checkout's (or, from a worktree, the main checkout's) .venv; in CI it falls back to python3. Where
   neither checkout has a .venv and python3 on PATH has no numpy, it prints skip: no interpreter the
   launcher may pick can run the tools there.
2. Resolution order on a fake tree: own .venv, then the main checkout's .venv from a git worktree,
   then python3, then python on PATH; arguments, stdin and the exit code pass through.
3. The docs point at it: ORCHESTRATOR.md and the personas carry no bare `python3 tools/` command.
"""
import glob
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
LAUNCHER = os.path.join(ROOT, "tools", "py")
SH = shutil.which("sh")
FAILS = 0


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {detail}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def no_venv_env():
    """The caller's environment minus any activated virtualenv: VIRTUAL_ENV unset and every
    PATH entry that is a venv's bin/Scripts dropped, as in a seat's Bash call."""
    env = dict(os.environ)
    venv = env.pop("VIRTUAL_ENV", None)
    keep = []
    for d in env.get("PATH", "").split(os.pathsep):
        norm = d.replace("\\", "/").rstrip("/")
        if norm.endswith(("/.venv/bin", "/.venv/Scripts")) or (venv and os.path.normpath(d).startswith(os.path.normpath(venv))):
            continue
        keep.append(d)
    env["PATH"] = os.pathsep.join(keep)
    return env


def run(args, env=None, stdin=None, launcher=LAUNCHER):
    p = subprocess.run([SH, launcher, *args], input=stdin if stdin is not None else "", capture_output=True,
                       text=True, env=env, timeout=120)
    return p.returncode, p.stdout, p.stderr


def venv_in_reach():
    """Whether tools/py has a .venv to run before PATH: this checkout's or, when this checkout is a git
    worktree, the main checkout's (the parent of the shared git directory)."""
    roots = [ROOT]
    if os.path.isfile(os.path.join(ROOT, ".git")) and shutil.which("git"):
        p = subprocess.run(["git", "-C", ROOT, "rev-parse", "--git-common-dir"], capture_output=True, text=True,
                           timeout=60)
        if p.returncode == 0 and p.stdout.strip():
            roots.append(os.path.dirname(os.path.normpath(os.path.join(ROOT, p.stdout.strip()))))
    return any(os.path.isfile(os.path.join(r, ".venv", *rel)) for r in roots
               for rel in (("bin", "python"), ("Scripts", "python.exe")))


def test_real_launcher():
    mode = os.stat(LAUNCHER).st_mode
    check("tools/py is executable (seats run it as `tools/py`)", os.name == "nt" or bool(mode & stat.S_IXUSR))
    env = no_venv_env()
    rc, out, err = run(["-c", "import numpy, pandas, sys; print(sys.executable)"], env=env)
    if rc != 0 and "ModuleNotFoundError" in err and not venv_in_reach():
        # With no .venv to find, the launcher's choice is python3 on PATH, and this one lacks numpy: the host's
        # setup (say a worktree of a clone that never made a .venv), not a launcher fault. The fakes below
        # still test the order.
        print("skip  real launcher: no .venv in this checkout or the main checkout, and python3 on PATH has "
              "no numpy (python3 -m venv .venv && .venv/bin/pip install -r requirements.txt makes one)")
        return
    check("interpreter chosen without a venv on PATH imports numpy and pandas", rc == 0, err.strip()[-300:])
    for tool in ("valuation.py", "risk_sizing.py", "verdicts.py"):
        rc, out, err = run([os.path.join(ROOT, "tools", tool), "--help"], env=env)
        check(f"tools/py tools/{tool} --help runs without a venv on PATH", rc == 0 and "usage" in out.lower(),
              f"rc={rc} {err.strip()[-300:]}")


def _write_exe(path, body):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("#!/bin/sh\n" + body + "\n")
    os.chmod(path, 0o755)


def _fake_python(path, label):
    # Echoes which interpreter ran with its arguments, copies stdin (builtins only: PATH is bare), exits with $FAKE_RC (default 0).
    _write_exe(path, f'printf "%s|%s\\n" "{label}" "$*"; '
               'while IFS= read -r line; do printf "%s\\n" "$line"; done; exit "${FAKE_RC:-0}"')


def _bin_dir(tmp, extra=()):
    """A PATH holding only what the launcher needs (dirname, and git when asked) plus fakes."""
    b = os.path.join(tmp, "bin")
    os.makedirs(b, exist_ok=True)
    for name in ("dirname", *extra):
        real = shutil.which(name)
        if not real or os.path.exists(os.path.join(b, name)):
            continue
        if name == "git":
            # The git on PATH may be a wrapper that hands over to the next git on PATH and finds none on this
            # bare one, so the launcher would read "not a worktree". Give git alone the caller's PATH.
            _write_exe(os.path.join(b, name),
                       f"PATH={shlex.quote(os.environ.get('PATH', ''))}; export PATH; exec {shlex.quote(real)} \"$@\"")
        else:
            os.symlink(real, os.path.join(b, name))
    return b


def _git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                    "-c", "init.defaultBranch=main", *args], cwd=cwd, check=True, capture_output=True, timeout=60)


def test_resolution_order():
    if os.name == "nt":
        print("skip  resolution order (POSIX fakes)")
        return
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        repo = os.path.join(tmp, "repo")
        os.makedirs(os.path.join(repo, "tools"))
        launcher = os.path.join(repo, "tools", "py")
        shutil.copy(LAUNCHER, launcher)
        b = _bin_dir(tmp)
        env = {"PATH": b, "HOME": tmp}

        rc, out, err = run([], env=env, launcher=launcher)
        check("no interpreter anywhere: exit 127 with a message", rc == 127 and "no Python found" in err, f"{rc} {err}")

        _fake_python(os.path.join(b, "python"), "path-python")
        rc, out, _ = run(["x"], env=env, launcher=launcher)
        check("falls back to python on PATH", out.startswith("path-python|x"), out)

        _fake_python(os.path.join(b, "python3"), "path-python3")
        rc, out, _ = run(["x"], env=env, launcher=launcher)
        check("prefers python3 over python on PATH", out.startswith("path-python3|x"), out)

        _fake_python(os.path.join(repo, ".venv", "bin", "python"), "own-venv")
        rc, out, _ = run(["tools/valuation.py", "--help", "a b"], env=env, launcher=launcher)
        check("prefers this checkout's .venv over PATH, arguments intact",
              out.startswith("own-venv|tools/valuation.py --help a b"), out)
        rc, out, _ = run(["-"], env=dict(env, FAKE_RC="7"), stdin="print(1)\n", launcher=launcher)
        check("stdin and the exit code pass through", rc == 7 and out.endswith("print(1)\n"), f"{rc} {out!r}")

        rc, out, _ = run(["x"], env=env, launcher=os.path.join(tmp, "repo", "tools", "..", "tools", "py"))
        check("works when called through a non-canonical path", out.startswith("own-venv|x"), out)

    if not shutil.which("git"):
        print("skip  worktree resolution (no git)")
        return
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        main = os.path.join(tmp, "main")
        os.makedirs(os.path.join(main, "tools"))
        shutil.copy(LAUNCHER, os.path.join(main, "tools", "py"))
        _git("init", "-q", cwd=main)
        _git("add", "tools/py", cwd=main)
        _git("commit", "-q", "-m", "launcher", cwd=main)
        wt = os.path.join(main, ".claude", "worktrees", "w1")
        _git("worktree", "add", "-q", wt, cwd=main)
        b = _bin_dir(tmp, extra=("git",))
        _fake_python(os.path.join(b, "python3"), "path-python3")
        env = {"PATH": b, "HOME": tmp}
        _fake_python(os.path.join(main, ".venv", "bin", "python"), "main-venv")
        rc, out, err = run(["x"], env=env, launcher=os.path.join(wt, "tools", "py"))
        check("from a git worktree, uses the main checkout's .venv", out.startswith("main-venv|x"), out + err)
        _fake_python(os.path.join(wt, ".venv", "bin", "python"), "wt-venv")
        rc, out, _ = run(["x"], env=env, launcher=os.path.join(wt, "tools", "py"))
        check("a worktree's own .venv wins over the main checkout's", out.startswith("wt-venv|x"), out)


def test_docs_use_launcher():
    bare = re.compile(r"(?<![\w./-])python3?(?= +(?:\./)?tools/)")
    files = [os.path.join(ROOT, "ORCHESTRATOR.md")] + sorted(glob.glob(os.path.join(ROOT, "agents", "**", "*.md"),
                                                                       recursive=True))
    offenders = []
    for f in files:
        with open(f, encoding="utf-8") as fh:
            n = len(bare.findall(fh.read()))
        if n:
            offenders.append(f"{os.path.relpath(f, ROOT)}:{n}")
    check("ORCHESTRATOR.md and agents/ write tool commands as `tools/py tools/...`", not offenders, ", ".join(offenders))
    with open(os.path.join(ROOT, "agents", "_SEAT_RULES.md"), encoding="utf-8") as fh:
        check("seat rules name the launcher", "tools/py" in fh.read())


if __name__ == "__main__":
    if not SH:
        print("skip  no POSIX sh on this host (tools/py needs one)")
        sys.exit(0)
    test_real_launcher()
    test_resolution_order()
    test_docs_use_launcher()
    print(f"{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)
