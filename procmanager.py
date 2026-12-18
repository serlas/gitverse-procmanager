"""Small foreground runner for trusted .service files (not a systemd daemon)."""
import argparse
import datetime
from dataclasses import dataclass
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time


RETRY_DIRECTIVE = "x-procmanager-maxretries"
RETRY_KEY = re.compile(r"x-procmanager-maxretries(?![\w-])", re.IGNORECASE)
RETRY_VALUES = {str(n) for n in range(11)}


@dataclass(frozen=True)
class UnitSpec:
    command: list[str]
    dependencies: list[str]
    max_retries: int


class ProcessManager:
    def __init__(self, repo_path):
        self.repo = Path(repo_path).resolve()
        if not self.repo.is_dir():
            raise ValueError(f"Unit directory does not exist: {repo_path}")
        self.units = {}
        self.processes = {}

    def git(self, *args):
        return subprocess.run(
            ["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def init_repo(self):
        # Don't change branches, reinitialize existing repositories, or chdir globally.
        if not (self.repo / ".git").exists():
            self.git("init")
        self.git("var", "GIT_AUTHOR_IDENT")
        self.git("var", "GIT_COMMITTER_IDENT")

    def read_unit(self, name):
        path = self.repo / name
        if (Path(name).is_absolute() or ".." in Path(name).parts or ".git" in Path(name).parts
                or path.suffix != ".service" or not path.resolve().is_relative_to(self.repo)
                or path.resolve() != path or not path.is_file()):
            raise ValueError(f"Invalid or missing unit: {name}")
        values = {}
        section = ""
        retry_limit = None
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].lower()
                continue
            key, equals, value = line.partition("=")
            key, value = key.strip().lower(), value.strip()
            # Catch a recognizable retry directive even when its assignment is malformed.
            if RETRY_KEY.match(line):
                if (not equals or key != RETRY_DIRECTIVE or section != "service"
                        or retry_limit is not None or value not in RETRY_VALUES):
                    raise ValueError(f"{name}: X-ProcManager-MaxRetries must appear once "
                                     "in [Service] and be assigned an integer from 0 to 10")
                retry_limit = int(value)
            elif equals:
                values[key] = value
        try:
            cmd = shlex.split(values.get("execstart", ""))
        except ValueError as exc:
            raise ValueError(f"{name}: invalid ExecStart: {exc}") from exc
        if not cmd or not cmd[0]:
            raise ValueError(f"{name}: missing ExecStart")
        return UnitSpec(cmd, values.get("after", "").split(), 3 if retry_limit is None else retry_limit)

    def plan(self, unit_path):
        """Validate the entire dependency graph before launching anything."""
        self.units.clear()
        visiting = []
        order = []

        def visit(name):
            name = str(Path(name))
            if name in visiting:
                raise ValueError("Dependency cycle: " + " -> ".join([*visiting, name]))
            if name in self.units:
                return
            spec = self.read_unit(name)
            visiting.append(name)
            for dep in spec.dependencies:
                if not dep.endswith(".target"):  # systemd targets aren't local processes
                    visit(dep)
            visiting.pop()
            self.units[name] = spec
            order.append(name)

        visit(unit_path)
        return order

    def commit_change(self, unit_path, action):
        # Staged changes to other paths must never enter service history.
        when = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        self.git("add", "--", unit_path)
        self.git("commit", "--only", "--allow-empty", "-m", f"{action} {unit_path} at {when}",
                 "--", unit_path)

    def start_unit(self, unit_path, retries=0):
        proc = subprocess.Popen(self.units[unit_path].command, cwd=self.repo)
        self.processes[unit_path] = (proc, retries)
        print(f"Started {unit_path} with PID {proc.pid}", flush=True)
        self.commit_change(unit_path, "started" if not retries else f"restarted (attempt {retries})")

    def run(self, order):
        try:
            self.init_repo()
            for name in order:
                self.start_unit(name)
            while self.processes:
                for name, (proc, retries) in list(self.processes.items()):
                    code = proc.poll()
                    if code is None:
                        continue
                    del self.processes[name]
                    if code and retries < self.units[name].max_retries:
                        self.start_unit(name, retries + 1)
                    else:
                        self.commit_change(name, f"stopped (exit {code})")
                        if code:
                            print(f"{name} exited with {code}; retry limit reached", file=sys.stderr)
                            return 1
                if self.processes:
                    time.sleep(0.2)
            return 0
        finally:
            # Only direct children started by this invocation, in reverse order.
            for proc, _ in reversed(list(self.processes.values())):
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            self.processes.clear()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="directory containing trusted .service files")
    parser.add_argument("--action", choices=["check", "start", "stop", "restart"], required=True)
    parser.add_argument("--unit", required=True, help="unit file path relative to --repo")
    args = parser.parse_args(argv)
    if args.action in {"stop", "restart"}:
        parser.error("processes belong to the foreground instance: stop it with Ctrl+C; run start again to restart")
    try:
        manager = ProcessManager(args.repo)
        order = manager.plan(args.unit)
        if args.action == "check":
            print("\n".join(order))
            return 0
        return manager.run(order)
    except KeyboardInterrupt:
        return 130
    except subprocess.CalledProcessError as exc:
        print(f"Git error: {exc.stderr.strip() or exc}", file=sys.stderr)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
