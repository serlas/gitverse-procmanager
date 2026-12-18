"""Black-box CLI tests in isolated directories; children only write test markers."""
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

CLI = Path(__file__).resolve().parents[1] / "procmanager.py"


class CLITest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.units = self.root / "example units"
        self.units.mkdir()
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }

    def unit(self, name, cmd, after=""):
        path = self.units / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"[Unit]\nAfter={after}\n[Service]\nExecStart={cmd}\n", encoding="utf-8")

    def args(self, action, name):
        return [sys.executable, str(CLI), "--repo", self.units.name,
                "--action", action, "--unit", name]

    def cli(self, action="start", name="test.service"):
        return subprocess.run(self.args(action, name), cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=12)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.units, env=self.env,
                                       stderr=subprocess.STDOUT, text=True).strip()

    def fixture(self, code, *args):
        script = self.units / "test fixture.py"
        script.write_text(code, encoding="utf-8")
        return shlex.join([sys.executable, script.name, *args])

    def test_check_orders_exact_dependencies_without_writes_or_running(self):
        cmd = self.fixture("from pathlib import Path; Path('unexpected').touch()")
        self.unit("app.service", cmd, "lib/setup.service second.service network.target")
        self.unit("second.service", cmd, "lib/setup.service")
        self.unit("lib/setup.service", cmd)
        self.unit("not-app.service", cmd)
        result = self.cli("check", "./app.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["lib/setup.service", "second.service", "app.service"])
        self.assertFalse((self.units / ".git").exists())
        self.assertFalse((self.units / "unexpected").exists())

    def test_invalid_graphs_fail_before_side_effects(self):
        cmd = self.fixture("from pathlib import Path; Path('unexpected').touch()")
        self.unit("test.service", cmd, "dep.service")
        for after, error in [("test.service", "cycle"), ("missing.service", "missing"),
                             ("../outside.service", "Invalid")]:
            with self.subTest(after=after):
                self.unit("dep.service", cmd, after)
                result = self.cli()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse((self.units / ".git").exists())
                self.assertFalse((self.units / "unexpected").exists())

    def test_invalid_execstart(self):
        for command in ["", '""', '"broken']:
            with self.subTest(command=command):
                self.unit("test.service", command)
                result = self.cli("check")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ExecStart", result.stderr)

    def test_starts_twice_with_quoted_arg_keeps_branch_and_other_staged_changes(self):
        cmd = self.fixture("import sys\nfrom pathlib import Path\n"
                           "with Path('out').open('a') as f: f.write(sys.argv[1] + '\\n')", "two words")
        self.unit("test.service", cmd)
        self.git("init", "-b", "fixture")
        (self.units / "other").write_text("staged only")
        self.git("add", "other")
        for _ in range(2):
            result = self.cli()
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.units / "out").read_text().splitlines(), ["two words"] * 2)
        self.assertEqual(self.git("branch", "--show-current"), "fixture")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "other")
        self.assertEqual(self.git("ls-tree", "--name-only", "HEAD"), "test.service")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "4")

    def test_failure_after_three_retries_exits_nonzero(self):
        cmd = self.fixture("with open('attempts', 'a') as f: f.write('x')\nraise SystemExit(7)")
        self.unit("test.service", cmd)
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("retry limit", result.stderr)
        self.assertEqual((self.units / "attempts").read_text(), "xxxx")

    def append_policy(self, name, value):
        with (self.units / name).open("a", encoding="utf-8") as file:
            file.write(f"X-ProcManager-MaxRetries={value}\n")

    def test_zero_disables_retries_but_still_reports_failure(self):
        cmd = self.fixture("with open('attempts', 'a') as f: f.write('x')\nraise SystemExit(2)")
        self.unit("test.service", cmd)
        self.append_policy("test.service", "0")
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual((self.units / "attempts").read_text(), "x")
        self.assertIn("stopped (exit 2)", self.git("log", "--format=%s"))

    def test_independent_budgets_and_success_after_retry(self):
        script = ("from pathlib import Path\nimport sys\n"
                  "path=Path(sys.argv[1])\n"
                  "n=int(path.read_text())+1 if path.exists() else 1\n"
                  "path.write_text(str(n))\nraise SystemExit(n < int(sys.argv[2]))")
        self.unit("dep.service", self.fixture(script, "dep.attempts", "3"))
        self.append_policy("dep.service", "2")
        self.unit("app.service", self.fixture(script, "app.attempts", "1"), "dep.service")
        self.append_policy("app.service", "0")
        result = self.cli(name="app.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.units / "dep.attempts").read_text(), "3")
        self.assertEqual((self.units / "app.attempts").read_text(), "1")

    def test_explicit_positive_budget_stops_one_past_initial_attempt(self):
        cmd = self.fixture("with open('attempts', 'a') as f: f.write('x')\nraise SystemExit(4)")
        self.unit("test.service", cmd)
        self.append_policy("test.service", "1")
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual((self.units / "attempts").read_text(), "xx")

    def test_maximum_is_accepted_in_check_without_execution(self):
        self.unit("test.service", self.fixture("raise SystemExit(73)"))
        self.append_policy("test.service", "10")
        self.assertEqual(self.cli("check").returncode, 0)
        self.assertFalse((self.units / ".git").exists())

    def test_bad_dependency_policy_fails_before_git_or_processes(self):
        cmd = self.fixture("from pathlib import Path; Path('unexpected').touch()")
        self.unit("test.service", cmd, "first.service dep.service")
        self.unit("first.service", cmd)
        for value in ("", "-1", "11", "1.5", "always", "1\nX-ProcManager-MaxRetries=2",
                      "0\n[Unit]\nX-ProcManager-MaxRetries=2"):
            with self.subTest(value=value):
                self.unit("dep.service", cmd)
                self.append_policy("dep.service", value)
                out = self.cli()
                self.assertEqual(out.returncode, 1)
                self.assertIn("X-ProcManager-MaxRetries", out.stderr)
                self.assertFalse((self.units / ".git").exists())
                self.assertFalse((self.units / "unexpected").exists())
        self.unit("dep.service", cmd)
        with (self.units / "dep.service").open("a", encoding="utf-8") as file:
            file.write("[Unit]\nX-ProcManager-MaxRetries=1\n")
        self.assertEqual(self.cli("check").returncode, 1)
        self.assertFalse((self.units / ".git").exists())

    def test_malformed_retry_assignment_is_not_silently_ignored(self):
        cmd = self.fixture("from pathlib import Path; Path('unexpected').touch()")
        self.unit("test.service", cmd, "dep.service")
        for line in ("X-ProcManager-MaxRetries", "X-ProcManager-MaxRetries 0",
                     "X-ProcManager-MaxRetries: 0", "X-ProcManager-MaxRetries : 0",
                     "x-procmanager-maxretries : =0"):
            with self.subTest(line=line):
                self.unit("dep.service", cmd)
                with (self.units / "dep.service").open("a", encoding="utf-8") as file:
                    file.write(line + "\n")
                for action in ("check", "start"):
                    out = self.cli(action)
                    self.assertEqual(out.returncode, 1)
                    self.assertIn("X-ProcManager-MaxRetries", out.stderr)
                self.assertFalse((self.units / ".git").exists())
                self.assertFalse((self.units / "unexpected").exists())

    def test_retry_keyword_in_comments_or_other_keys_is_not_a_directive(self):
        self.unit("test.service", self.fixture("raise SystemExit(73)"))
        with (self.units / "test.service").open("a", encoding="utf-8") as file:
            file.write("# X-ProcManager-MaxRetries 0\n"
                       ";X-ProcManager-MaxRetries: 0\n"
                       "X-ProcManager-MaxRetries-Example=not-a-directive\n")
        self.append_policy("test.service", "0")
        out = self.cli("check")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse((self.units / ".git").exists())

    def test_independent_stop_and_restart_fail_without_creating_a_repo(self):
        for action in ["stop", "restart"]:
            with self.subTest(action=action):
                result = self.cli(action)
                self.assertEqual(result.returncode, 2)
                self.assertIn("foreground", result.stderr)
        self.assertFalse((self.units / ".git").exists())

    def test_foreground_interrupt_reaps_its_own_child(self):
        cmd = self.fixture(
            "import signal, time\nfrom pathlib import Path\n"
            "def finish(*_):\n Path('stopped').touch()\n raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, finish)\nPath('ready').touch()\ntime.sleep(10)\n"
        )
        self.unit("test.service", cmd)
        with subprocess.Popen(self.args("start", "test.service"), cwd=self.root, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as manager:
            try:
                until = time.monotonic() + 5
                while not (self.units / "ready").exists() and time.monotonic() < until:
                    if manager.poll() is not None:
                        self.fail(f"manager exited: {manager.stderr.read()}")
                    time.sleep(0.02)
                self.assertTrue((self.units / "ready").exists())
                manager.send_signal(signal.SIGINT)
                self.assertEqual(manager.wait(timeout=6), 130)
                self.assertTrue((self.units / "stopped").is_file())
            finally:
                if manager.poll() is None:
                    manager.kill()
                    manager.wait()


if __name__ == "__main__":
    unittest.main()
