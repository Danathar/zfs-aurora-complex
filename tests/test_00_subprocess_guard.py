"""
Script: tests/test_00_subprocess_guard.py
What: Installs tests/subprocess_guard.py under `unittest discover` and proves the runtime guard is active and refuses what it promises to.
Doing: Installs the guard when this module is imported, then checks that the hook is installed, that a real `subprocess.run(["buildah", "--version"])` is refused before anything runs, and that the other ways of starting a shell or a real tool are refused too (a shell given as a plain string, `executable=`, an aliased import, `timeout 5 bash`, `subprocess.getoutput`, `os.system`, a repository script started by its path, an absolute path to a guarded tool). It runs this file again in a child under `python3 -I -m unittest discover -s tests` and under `python3 tests/run_tests.py` to show the hook is on under each runner.
Why: `unittest discover` never reads tests/conftest.py, so nothing installs the hook there unless a test module does. It imports modules in name order and runs none until all are imported, so the first name in the directory installs it before any other module is imported. A guard that nothing shows to be active is a guard that a refactor can switch off without a test noticing.
Goal: Fail when the hook is not installed under pytest, `run_tests.py` or `unittest discover`, or when any way of starting a shell, a real container tool or a repository script gets through it.

The shapes that the static scan in tests/test_bash_launcher.py flags (a shell in a list literal, `shell=True`, a direct `subprocess.getoutput` call) are spelled here so the scan does not see them. That is the point of the hook: it does not depend on how the test is written.

Standard library only.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import run as start

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
THIS_FILE = "test_00_subprocess_guard.py"

# Set in the child runs below, so a child does not start children of its own.
CHILD_MARKER = "SUBPROCESS_GUARD_CHILD"


def _install():
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from tests import subprocess_guard as module

    module.install()
    return module


guard = _install()


def popen_event(command: str, env: dict[str, str] | None = None, cwd: str | None = None):
    """The `subprocess.Popen` audit event for a command line, as CPython raises it."""

    words = shlex.split(command)
    return "subprocess.Popen", (words[0], words, cwd, env)


class HookIsActiveTests(unittest.TestCase):
    def test_the_hook_is_installed_and_this_process_path_starts_with_refusing_stubs(self) -> None:
        self.assertTrue(guard.is_installed())
        directory = guard.process_stub_directory()
        self.assertTrue(directory)
        self.assertEqual(os.get_exec_path()[0], directory)
        tools = guard.guarded_tools()
        for name in ("buildah", "podman", "skopeo", "cosign", "gh", "sudo", "curl", "python3"):
            self.assertIn(name, tools)
        for tool in tools:
            with self.subTest(tool=tool):
                self.assertTrue(os.access(os.path.join(directory, tool), os.X_OK))

    def test_a_refusing_stub_fails_loudly_when_it_is_reached(self) -> None:
        stub = Path(guard.process_stub_directory()) / "buildah"
        with guard.launcher_call():
            completed = subprocess.run([str(stub)], capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, guard.STUB_EXIT_STATUS)
        self.assertIn("a test reached the real buildah", completed.stderr)

    def test_a_real_buildah_call_is_refused_before_anything_runs(self) -> None:
        with self.assertRaises(guard.SubprocessRefused) as raised:
            subprocess.run(["buildah", "--version"], capture_output=True, check=False)
        message = str(raised.exception)
        self.assertIn("buildah is a container or network tool", message)
        self.assertIn("test_a_real_buildah_call_is_refused_before_anything_runs", message)

    def test_a_shell_given_as_a_plain_string_is_refused(self) -> None:
        with self.assertRaises(guard.SubprocessRefused) as raised:
            subprocess.run("/bin/bash", input="true\n", text=True, capture_output=True, check=False)
        self.assertIn("'/bin/bash' is a shell", str(raised.exception))

    def test_a_shell_given_as_executable_is_refused(self) -> None:
        with self.assertRaises(guard.SubprocessRefused) as raised:
            subprocess.run(["harmless"], executable="/bin/bash", capture_output=True, check=False)
        self.assertIn("'/bin/bash' is a shell", str(raised.exception))

    def test_a_shell_started_through_an_aliased_import_is_refused(self) -> None:
        with self.assertRaises(guard.SubprocessRefused) as raised:
            start(shlex.split("sh -c harmless"), capture_output=True, check=False)
        self.assertIn("'sh' is a shell", str(raised.exception))

    def test_a_shell_behind_timeout_is_refused(self) -> None:
        with self.assertRaises(guard.SubprocessRefused) as raised:
            subprocess.run(shlex.split("timeout 5 bash"), capture_output=True, check=False)
        self.assertIn("'bash' is a shell", str(raised.exception))

    def test_getoutput_and_os_system_are_refused_because_they_start_bin_sh(self) -> None:
        # Spelled with getattr so the static scan, which flags the direct spelling, does not see
        # these two calls. The command is one that does nothing if the hook were ever missing.
        with self.assertRaises(guard.SubprocessRefused) as raised:
            getattr(subprocess, "getoutput")("true")  # noqa: B009
        self.assertIn("'/bin/sh' is a shell", str(raised.exception))
        with self.assertRaises(guard.SubprocessRefused) as raised:
            getattr(os, "system")("true")  # noqa: B009
        self.assertIn("'/bin/sh' is a shell", str(raised.exception))

    def test_a_repository_script_started_by_its_path_is_refused(self) -> None:
        hooks = REPO_ROOT / ".claude" / "hooks"
        script = min(hooks.glob("*.sh"))
        self.assertTrue(os.access(script, os.X_OK), f"{script} is not executable")
        with self.assertRaises(guard.SubprocessRefused) as raised:
            subprocess.run([str(script)], capture_output=True, check=False)
        message = str(raised.exception)
        self.assertIn("a script whose shebang starts bash", message)
        self.assertIn(script.name, message)

    def test_a_refusal_ends_with_the_block_that_marked_the_launcher_call(self) -> None:
        with contextlib.suppress(RuntimeError), guard.launcher_call():
            raise RuntimeError("a launcher call that failed")
        with self.assertRaises(guard.SubprocessRefused) as raised:
            subprocess.run(["podman", "ps"], capture_output=True, check=False)
        self.assertIn("podman is a container or network tool", str(raised.exception))

    def test_programs_that_are_not_guarded_still_run(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        completed = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0)
        completed = subprocess.run(
            [sys.executable, "-c", "print('ran')"], capture_output=True, text=True, check=False
        )
        self.assertEqual((completed.returncode, completed.stdout), (0, "ran\n"))


class LauncherStartsAreAllowedTests(unittest.TestCase):
    def test_a_start_made_by_the_launcher_runs_and_the_next_one_outside_it_is_refused(self) -> None:
        bash_launcher = importlib.import_module("tests.bash_launcher")
        if bash_launcher.BASH is None:
            self.skipTest("bash is not installed")
        completed = bash_launcher.run_bash(["-c", "echo ran"])
        self.assertEqual((completed.returncode, completed.stdout), (0, "ran\n"))
        with self.assertRaises(guard.SubprocessRefused) as raised:
            subprocess.run(shlex.split("bash -c harmless"), capture_output=True, check=False)
        self.assertIn("'bash' is a shell", str(raised.exception))


class RefusalShapeTests(unittest.TestCase):
    """What `guard.refusal` says about a start, without starting anything."""

    def test_a_shell_is_refused_behind_every_wrapper_and_every_start_event(self) -> None:
        for command in (
            "env bash -c harmless",
            "env -i bash",
            "env FOO=1 PATH=/usr/bin bash",
            "env -S 'bash -e'",
            "env --split-string=bash",
            "nice bash",
            "nice -n 5 bash",
            "stdbuf -oL bash",
            "stdbuf -o L bash",
            "nohup bash",
            "setsid bash",
            "ionice -c 3 bash",
            "timeout 5 bash",
            "timeout -k 1 5 bash",
            "timeout --signal=KILL 5 dash",
            "env nice timeout 5 zsh",
            "/usr/bin/env bash",
        ):
            with self.subTest(command=command):
                reason = guard.refusal(*popen_event(command))
                self.assertIsNotNone(reason)
                self.assertIn("is a shell", reason)

    def test_the_other_start_events_are_judged_the_same_way(self) -> None:
        for event, args in (
            ("os.system", (b"true",)),
            ("os.posix_spawn", ("/bin/bash", ["bash"], {})),
            ("os.exec", ("/bin/sh", ["sh"], {})),
            ("os.spawn", (0, "dash", ["dash"], {})),
        ):
            with self.subTest(event=event):
                reason = guard.refusal(event, args)
                self.assertIsNotNone(reason)
                self.assertIn("is a shell", reason)

    def test_sudo_is_refused_because_it_is_a_guarded_tool(self) -> None:
        reason = guard.refusal(*popen_event("sudo -u root bash"))
        self.assertIsNotNone(reason)
        self.assertIn("sudo is a container or network tool", reason)

    def test_a_guarded_tool_is_refused_by_absolute_path_and_through_a_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            real = directory / "podman"
            real.write_text("not a script\n", encoding="utf-8")
            real.chmod(0o755)
            alias = directory / "harmless"
            alias.symlink_to(real)
            for command in (str(real), f"{real} ps", str(alias), f"timeout 5 {real}"):
                with self.subTest(command=command):
                    reason = guard.refusal(*popen_event(command))
                    self.assertIsNotNone(reason)
                    self.assertIn("podman is a container or network tool", reason)
            reason = guard.refusal(*popen_event("podman ps", env={"PATH": raw}))
            self.assertIn("podman is a container or network tool", reason)

    def test_a_guarded_tool_the_child_cannot_find_is_left_to_fail_on_its_own(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            self.assertIsNone(guard.refusal(*popen_event("podman ps", env={"PATH": raw})))

    def test_a_guarded_tool_inside_a_stub_directory_the_launcher_made_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            stub = Path(raw) / "podman"
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
            event = popen_event("podman ps", env={"PATH": raw})
            self.assertIsNotNone(guard.refusal(*event))
            with guard.launcher_stub_directory(raw):
                self.assertIsNone(guard.refusal(*event))
            self.assertIsNotNone(guard.refusal(*event))

    def test_this_interpreter_is_allowed_only_when_no_real_guarded_tool_is_on_the_path(self) -> None:
        command = f"{shlex.quote(sys.executable)} -c pass"
        with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as tools:
            real = Path(tools) / "podman"
            real.write_text("not a script\n", encoding="utf-8")
            real.chmod(0o755)
            self.assertIsNone(guard.refusal(*popen_event(command)))
            self.assertIsNone(guard.refusal(*popen_event(command, env={"PATH": empty})))
            reason = guard.refusal(*popen_event(command, env={"PATH": tools}))
            self.assertIsNotNone(reason)
            self.assertIn("a child Python would find the real podman", reason)
            reason = guard.refusal(*popen_event(f"env PATH={tools} {command}"))
            self.assertIn("a child Python would find the real podman", reason)
            with guard.launcher_stub_directory(tools):
                self.assertIsNone(guard.refusal(*popen_event(command, env={"PATH": tools})))

    def test_another_python_is_judged_by_its_name_like_any_guarded_tool(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            other = Path(raw) / "python3"
            other.write_text("not a script\n", encoding="utf-8")
            other.chmod(0o755)
            reason = guard.refusal(*popen_event(str(other)))
            self.assertIn("python3 is a container or network tool", reason)

    def test_a_program_that_is_not_guarded_is_left_alone(self) -> None:
        for command in ("git status", "jq .", "node -e 0", "env git status", "timeout 5 git log"):
            with self.subTest(command=command):
                self.assertIsNone(guard.refusal(*popen_event(command)))


@unittest.skipIf(os.environ.get(CHILD_MARKER), "this is a child run; it starts no children")
class UnderEachRunnerTests(unittest.TestCase):
    """The same file, run by the other two ways the suite is run, with the hook on in each."""

    def child_environment(self) -> dict[str, str]:
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("COV_CORE", "COVERAGE", "PYTEST_"))
        }
        environment[CHILD_MARKER] = "1"
        return environment

    def test_the_hook_is_active_under_unittest_discover(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-I", "-m", "unittest", "discover", "-s", "tests", "-p", THIS_FILE],
            cwd=REPO_ROOT,
            env=self.child_environment(),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertRegex(completed.stderr, r"Ran \d+ tests")
        self.assertRegex(completed.stderr, r"\nOK( \(skipped=\d+\))?\s*$")

    def test_the_hook_is_active_under_run_tests(self) -> None:
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("this is not a git checkout, which run_tests.py needs")
        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed, so run_tests.py would fall back to unittest")
        completed = subprocess.run(
            [sys.executable, str(TESTS_DIR / "run_tests.py"), f"tests/{THIS_FILE}"],
            cwd=REPO_ROOT,
            env=self.child_environment(),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if completed.returncode == 2 and "Refusing to run" in completed.stderr:
            self.skipTest("run_tests.py refuses this checkout: " + completed.stderr.strip())
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertRegex(completed.stdout, r"\d+ passed")
        self.assertNotRegex(completed.stdout, r"\d+ failed")


if __name__ == "__main__":
    unittest.main()
