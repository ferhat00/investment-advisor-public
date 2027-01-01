"""Intent: Publish public mirror authenticates only the push and keeps credentials out of argv, logs and staging."""
import base64
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "disposable-mirror-credential"
ENCODED = base64.b64encode(b"x-access-token:" + TOKEN.encode()).decode("ascii")
AUTH = f"Basic {ENCODED}"

# Keep the real CLI, Git and HTTP transport. Only the allowed endpoint changes for the loopback server.
LOOPBACK_CLI = """
import os, re, sys
sys.path.insert(0, "scripts")
import sync_public
remote = sys.argv[sys.argv.index("--remote") + 1]
sync_public.MIRROR_REMOTE = re.compile(re.escape(remote))
token, auth = (os.environ.pop(key) for key in ("ASSERT_TOKEN", "ASSERT_AUTH"))
def audit(event, data):
    if event == "subprocess.Popen":
        _, argv, _, env = data
        # Windows reports a command-line string; POSIX reports the argument vector.
        command_line = argv if isinstance(argv, str) else " ".join(argv)
        if token in command_line or auth in command_line:
            raise AssertionError("Git argv contained credentials")
        if " push " not in command_line and any(token in value or auth in value for value in (env or os.environ).values()):
            raise AssertionError("Non-push Git subprocess received credentials")
sys.addaudithook(audit)
sync_public.main()
"""


class GitHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.do_POST()

    def do_POST(self):
        server = self.server
        authorized = self.headers.get("Authorization") == AUTH
        if authorized:
            server.authenticated.set()
        if not authorized or not server.release.wait(20) or server.reject:
            self.send_response(401, f"Rejected {TOKEN} ({AUTH})" if authorized else "Unauthorized")
            self.send_header("WWW-Authenticate", 'Basic realm="disposable mirror"')
            self.end_headers()
            return
        target = urlsplit(self.path)
        request = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        response = subprocess.run(
            ["git", "http-backend"], input=request, capture_output=True, check=True, timeout=15,
            env={**server.git_env, "GIT_PROJECT_ROOT": str(server.root), "GIT_HTTP_EXPORT_ALL": "1",
                 "PATH_INFO": target.path, "QUERY_STRING": target.query, "REQUEST_METHOD": self.command,
                 "CONTENT_TYPE": self.headers.get("Content-Type", ""), "REMOTE_USER": "mirror-test"},
        ).stdout
        headers, body = response.split(b"\r\n\r\n", 1)
        self.send_response(200)
        for line in headers.decode("ascii").split("\r\n"):
            self.send_header(*line.split(": ", 1))
        self.end_headers()
        self.wfile.write(body)


class PublicPushTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        for directory in ("scripts", "config", "portfolio_data"):
            (self.source / directory).mkdir(parents=True)
        self.script = self.source / "scripts" / "sync_public.py"
        shutil.copyfile(ROOT / "scripts" / "sync_public.py", self.script)
        (self.source / "config" / "private_strings.json").write_text(
            '{"forbidden_strings":["Jane Placeholder"]}', encoding="utf-8")
        self.content = "# A disposable public snapshot\n"
        (self.source / "README.md").write_text(self.content, encoding="utf-8")
        for name in ("trades.csv", "nav.csv", "positions.csv"):
            shutil.copyfile(ROOT / "tests" / "fixtures" / "portfolio_perf" / name, self.source / "portfolio_data" / name)
        self.git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONIOENCODING="utf-8")
        self.git("init", "-q", "--template=")
        self.git("add", "README.md")
        self.git("init", "-q", "--template=", "--bare", str(self.root / "mirror.git"))
        config = self.root / "gitconfig"
        config.write_text('[credential]\n\thelper = "!echo called > ../helper-called"\n', encoding="utf-8")
        self.env = {**self.git_env, **dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(self.root)),
                    "MIRROR_TOKEN": TOKEN, "ASSERT_TOKEN": TOKEN, "ASSERT_AUTH": ENCODED,
                    "GIT_CONFIG_GLOBAL": str(config), "GIT_TRACE_CURL": "1", "GIT_TRACE_REDACT": "0",
                    "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.source, env=self.git_env,
                              check=True, capture_output=True, text=True, timeout=15).stdout

    def start_push(self, *, reject=False, pause=False):
        server = HTTPServer(("127.0.0.1", 0), GitHTTPHandler)
        self.addCleanup(server.server_close)
        server.root, server.git_env, server.reject = self.root, self.git_env, reject
        server.authenticated, server.release = threading.Event(), threading.Event()
        if not pause:
            server.release.set()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release.set)
        remote = f"http://127.0.0.1:{server.server_port}/mirror.git"
        process = subprocess.Popen(
            [sys.executable, "-c", LOOPBACK_CLI, "--remote", remote, "--branch", "published", "--push"],
            cwd=self.source, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop, process)
        return process, server

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.kill()
        return process.communicate(timeout=15)

    def assert_no_leak(self, output):
        for secret in (TOKEN, ENCODED):
            self.assertFalse(secret in output, "credentials appeared in output")
            for path in self.root.glob("invadv-public-sync-*/**/*"):
                if path.is_file():
                    self.assertFalse(secret.encode() in path.read_bytes(), f"credentials written to {path.name}")
        self.assertFalse((self.root / "helper-called").exists(), "Git called an inherited credential helper")

    def test_authenticated_snapshot(self):
        process, server = self.start_push()
        stdout, stderr = process.communicate(timeout=25)
        self.assert_no_leak(stdout + stderr)
        self.assertEqual(process.returncode, 0, stdout + stderr)
        self.assertTrue(server.authenticated.is_set())
        self.assertEqual(self.git("--git-dir", str(self.root / "mirror.git"), "show", "published:README.md"), self.content)

    def test_failed_push(self):
        process, server = self.start_push(reject=True)
        stdout, stderr = process.communicate(timeout=25)
        self.assert_no_leak(stdout + stderr)
        self.assertTrue(server.authenticated.is_set())
        self.assertEqual(process.returncode, 1)
        self.assertIn("ABORT: could not publish the snapshot", stderr)
        self.assertFalse(list(self.root.glob("invadv-public-sync-*")), "failed push left a staging repository")

    def test_killed_during_push(self):
        process, server = self.start_push(reject=True, pause=True)
        self.assertTrue(server.authenticated.wait(15), "Git never reached the server with credentials")
        stdout, stderr = self.stop(process)
        self.assertNotEqual(process.returncode, 0)
        self.assertTrue(list(self.root.glob("invadv-public-sync-*/.git/config")), "kill did not leave an inspectable repository")
        self.assert_no_leak(stdout + stderr)

    def test_credential_url_rejected_without_echo(self):
        run = subprocess.run(
            [sys.executable, str(self.script), "--remote", f"https://x-access-token:{TOKEN}@github.com/owner/repo.git", "--push"],
            cwd=self.source, env=self.env, capture_output=True, text=True, timeout=15,
        )
        self.assert_no_leak(run.stdout + run.stderr)
        self.assertEqual(run.returncode, 2)
        self.assertIn("without credentials", run.stderr)

    def test_dry_run_needs_neither_remote_nor_token(self):
        env = self.env.copy()
        del env["MIRROR_TOKEN"]
        run = subprocess.run([sys.executable, str(self.script)], cwd=self.source, env=env,
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("Dry run", run.stdout)
        self.assertFalse(list(self.root.glob("invadv-public-sync-*/.git")), "dry run initialized a staging repository")


if __name__ == "__main__":
    unittest.main()
