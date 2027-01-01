"""Exercise the public sync against a disposable index with fictional account history."""
import csv
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "portfolio_perf"


class PublicSyncAccountValues(unittest.TestCase):
    """Intent: refuse copies of NAV and holding sizes in published files, with a redacted location."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for directory in ("scripts", "portfolio_data", "config", "tests"):
            (self.root / directory).mkdir()
        self.script = self.root / "scripts" / "sync_public.py"
        shutil.copyfile(ROOT / "scripts" / "sync_public.py", self.script)
        (self.root / "config" / "private_strings.json").write_text(
            '{"forbidden_strings": ["Jane Placeholder"]}', encoding="utf-8")
        (self.root / ".gitignore").touch()
        self.target = self.root / "tests" / "test_example.py"
        self.target.touch()
        for name in ("trades.csv", "nav.csv", "positions.csv"):
            shutil.copyfile(FIXTURES / name, self.root / "portfolio_data" / name)
        self._append("nav.csv", date="2026-03-02", nav_gbp="918327.46")
        self._append("nav.csv", date="2026-03-03", nav_gbp="425000")
        self._append("positions.csv", date="2026-03-02", symbol="EXMQ", yahoo="EXMQ.L", qty="-128")
        self._append("positions.csv", date="2026-03-03", symbol="EXMQ", yahoo="EXMQ.L", qty="-156")
        self._append("positions.csv", date="2026-03-03", symbol="VQRT", qty="123.468135")
        git_env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        self.env = {**git_env, **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), temp.name), "PYTHONIOENCODING": "utf-8"}
        self._run("git", "init", "-q").check_returncode()
        self._run("git", "add", ".gitignore", "tests/test_example.py").check_returncode()

    def _append(self, name, **fields):
        with (self.root / "portfolio_data" / name).open("r+", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            row = next(reader) | fields
            columns = reader.fieldnames
            f.seek(0, os.SEEK_END)
            csv.DictWriter(f, fieldnames=columns).writerow(row)

    def _run(self, *args):
        return subprocess.run(args, cwd=self.root, env=self.env, capture_output=True, encoding="utf-8")

    def _sync(self, text):
        self.target.write_text(text, encoding="utf-8")
        return self._run(sys.executable, str(self.script))

    def test_copied_nav(self):
        run = self._sync('value = 918_327.46\n# NAV was £425,000.\n')
        self.assertEqual(run.returncode, 1)
        self.assertIn("tests/test_example.py:1: copied NAV", run.stdout)
        self.assertIn("tests/test_example.py:2: copied NAV", run.stdout)
        for value in ("918_327.46", "918327.46", "425,000", "425000"):
            self.assertNotIn(value, run.stdout + run.stderr)

    def test_copied_holdings(self):
        run = self._sync(
            'positions = [{"symbol": "EXMQ.L", "qty": -128}]\n'
            'more = {"ticker": "EXMQ",\n        "quantity": -156}\n'
            'number = 123.468135\n')
        self.assertEqual(run.returncode, 1)
        for line in (1, 3, 4):
            self.assertIn(f"tests/test_example.py:{line}: copied holding quantity", run.stdout)
        self.assertNotIn("tests/test_example.py:2:", run.stdout)
        for value in ("-128", "-156", "123.468135"):
            self.assertNotIn(value, run.stdout + run.stderr)

    def test_coincidental_numbers(self):
        run = self._sync(
            '# 425,000 votes; NAV was £425,001.\n'
            'example = [{"symbol": "EXMQ.L", "qty": 128, "price": -128}]\n'
            'other = [{"symbol": "ZZTK", "qty": -156}]\n'
            '# EXMQ issued 512 shares and was quoted at -156 pence.\n'
            'fake = 918_327.47\n'
            '# EXMQ on 2026-03-02 reported -128.01 shares.\n')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("2 files staged", run.stdout)

    def test_missing_nav(self):
        (self.root / "portfolio_data" / "nav.csv").unlink()
        run = self._sync("nav = 0\n")
        self.assertEqual(run.returncode, 1)
        self.assertIn("could not load NAV or holding quantities", run.stdout)
        self.assertNotIn("files staged", run.stdout)

    def test_malformed_holding(self):
        self._append("positions.csv", date="2026-03-04", symbol="VQRT", qty="malformed-private-quantity")
        run = self._sync("holding_size = 0\n")
        self.assertEqual(run.returncode, 1)
        self.assertIn("could not load NAV or holding quantities", run.stdout)
        self.assertNotIn("malformed-private-quantity", run.stdout + run.stderr)

    def test_private_names_stay_out_of_the_staged_copy(self):
        """Intent: the public copy names no whitelisted holding and no private run folder, and keeps the rest of both files."""
        bond, run_folder = "XXGOV 1.5 Jan15'31 IBCID000000001", "2026-02-03-EXMQ"
        entry = f"theses/{run_folder}/facts.py:generic-api-key:5"
        files = {
            "config/taxonomy.json": json.dumps({
                "version": 1, "caps": {"ai": 0.5}, "unclassified_ok": [bond],
                "unclassified_ok_reasons": {bond: {"reason": "held, no cluster yet"}}}),
            ".gitleaksignore": f"# reviewed: theses/{run_folder}/facts.py:5\n{'0a' * 20}:{entry}\n{entry}\n"
                               "tests/test_example.py:generic-api-key:7\n",
            "audits/noise-2026Q1-EXMQ.json": json.dumps({"runs": [f"{run_folder}-p0", f"{run_folder}-p1"]}),
        }
        (self.root / "audits").mkdir()
        for name, text in files.items():
            (self.root / name).write_text(text, encoding="utf-8")
        self._run("git", "add", *files).check_returncode()
        run = self._sync("")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        staged = Path(run.stdout.split("Staged tree: ")[1].splitlines()[0])
        text = {p.relative_to(staged).as_posix(): p.read_text(encoding="utf-8") for p in staged.rglob("*") if p.is_file()}
        self.assertEqual([name for name, t in text.items() if bond in t or run_folder in t], [])
        self.assertEqual(json.loads(text["config/taxonomy.json"]),
                         {"version": 1, "caps": {"ai": 0.5}, "unclassified_ok": [], "unclassified_ok_reasons": {}})
        entries = [line for line in text[".gitleaksignore"].splitlines() if not line.startswith("#")]
        self.assertEqual(entries, ["tests/test_example.py:generic-api-key:7"])


class PublicSnapshotTests(unittest.TestCase):
    """Intent: the tests published with their fixtures run from the public snapshot alone, checked before publication."""

    def test_fixture_tests_pass_from_the_staged_selection(self):
        spec = importlib.util.spec_from_file_location("sync_public", ROOT / "scripts" / "sync_public.py")
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        tracked = sync.tracked_files()
        # stage() copies the listed files only; main() is not used because it reads the real account history.
        staged = Path(sync.stage([f for f in tracked if not sync.is_excluded(f)]))
        self.addCleanup(shutil.rmtree, staged, ignore_errors=True)
        # Every fixture folder in this checkout, published or not, so an unlisted one fails the test that reads it.
        folders = {f.split("/")[2] for f in tracked if f.startswith("tests/fixtures/")}
        readers = [p for p in sorted(staged.glob("tests/test_*.py")) if p.name != Path(__file__).name
                   and any(name in p.read_text(encoding="utf-8").lower() for name in folders)]
        self.assertTrue(readers, "no published test reads a fixture")
        # A proxy nothing listens on makes any fetch a test forgot to stub fail, and an empty cache serves no answers.
        dead = dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"), "http://127.0.0.1:9")
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in ("NO_PROXY", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        env.update(dead, IC_CACHE_DIR=cache.name, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        # The mirror is a git checkout, and some tests list its tracked files.
        for args in (("init", "-q"), ("add", "-A")):
            subprocess.run(["git", *args], cwd=staged, env=env, check=True, capture_output=True)
        for test in readers:
            with self.subTest(test.name):
                run = subprocess.run([sys.executable, str(test)], cwd=staged, env=env, capture_output=True,
                                     encoding="utf-8", errors="replace", timeout=300)
                self.assertEqual(run.returncode, 0, (run.stdout + run.stderr)[-3000:])


class PublicSnapshotRecordTests(unittest.TestCase):
    """Intent: checks over the private decision records and committed runs skip in the public snapshot, which publishes neither."""

    def test_private_record_checks_pass_from_the_staged_selection(self):
        spec = importlib.util.spec_from_file_location("sync_public", ROOT / "scripts" / "sync_public.py")
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        tracked = sync.tracked_files()
        staged = Path(sync.stage([f for f in tracked if not sync.is_excluded(f)]))
        self.addCleanup(shutil.rmtree, staged, ignore_errors=True)
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in ("NO_PROXY", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        env.update(dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"), "http://127.0.0.1:9"),
                   PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        gates = subprocess.run([sys.executable, "tests/test_gates.py"], cwd=staged, env=env,
                               capture_output=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(gates.returncode, 0, (gates.stdout + gates.stderr)[-3000:])
        self.assertIn("skip  parity: committed runs", gates.stdout)
        decisions = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, 'tests'); import test_decisions as t; "
             "t.test_real_decisions(); sys.exit(bool(t.FAILURES))"],
            cwd=staged, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(decisions.returncode, 0, (decisions.stdout + decisions.stderr)[-3000:])
        self.assertIn("skip  real decisions/ check", decisions.stdout)


if __name__ == "__main__":
    unittest.main()
