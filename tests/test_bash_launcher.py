"""
Script: tests/test_bash_launcher.py
What: Holds tests/bash_launcher.py to what it promises, and fails when a test file starts bash any other way.
Doing: Checks the launcher's own invocation (absolute bash, `--norc --noprofile`, closed stdin, a fresh environment, a PATH of a stub directory plus symlinks to plain utilities), runs a `.bashrc` decoy and a socket on stdin through it, and parses every file under tests/ for a way to start a shell that does not go through it.
Why: A socket on stdin makes bash load `~/.bashrc`, and a PATH that still names `/usr/bin` lets any tool with no stub resolve to the real one, so a test can run a real `buildah`, `podman`, `skopeo` or `cosign` on a developer machine. #371 fixed two files and left the rest open, and nothing would have noticed the fix being undone (#373).
Goal: Make removing `--norc`, the closed stdin or the PATH construction fail here, and make a new test that starts bash by itself fail here before it can reach a real tool.

A check of `$-` proves nothing about the launcher: it reads the same whether or not `~/.bashrc` was loaded. The decoy test below puts a fake `buildah` ahead of everything in a `.bashrc` and shows it never runs.

Standard library only.
"""

from __future__ import annotations

import ast
import contextlib
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import bash_launcher
from tests.bash_launcher import (
    BASH,
    GUARDED_TOOLS,
    PLAIN_TOOLS,
    UNEXPECTED_STATUS,
    LauncherRefusal,
    refuse_unless_stubbed,
    run_bash,
    unexpected_stub,
    write_stub,
)

TESTS_DIR = Path(__file__).resolve().parent

# The files that may name a shell: the launcher itself, and this file, whose fixtures below are
# strings the scanner reads and never code it runs.
EXEMPT = {"bash_launcher.py", "test_bash_launcher.py"}

SHELL_NAMES = {"ash", "bash", "dash", "ksh", "sh", "zsh"}
SUBPROCESS_FUNCTIONS = {
    "Popen",
    "call",
    "check_call",
    "check_output",
    "getoutput",
    "getstatusoutput",
    "run",
}
SHELL_STARTERS = {"system", "popen", "popen2", "popen3", "spawnl", "spawnlp", "spawnv", "spawnvp"}


def _is_shell_word(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.rsplit("/", 1)[-1] in SHELL_NAMES
    )


def _is_shell_name(node: ast.AST) -> bool:
    """A variable named like a shell (`BASH`, `GITHUB_BASH`, `RUNNER_SHELL`), plain or splatted."""

    if isinstance(node, ast.Starred):
        node = node.value
    return isinstance(node, ast.Name) and any(word in node.id.upper() for word in ("BASH", "SHELL"))


def _starts_with_shell(node: ast.AST) -> bool:
    if not isinstance(node, ast.List | ast.Tuple) or not node.elts:
        return False
    first = node.elts[0]
    return _is_shell_word(first) or _is_shell_name(first)


def _call_name(call: ast.Call) -> tuple[str, str]:
    """(module-ish prefix, function) for `subprocess.run(...)` style calls; `("", name)` otherwise."""

    func = call.func
    if isinstance(func, ast.Attribute):
        owner = func.value.id if isinstance(func.value, ast.Name) else ""
        return owner, func.attr
    if isinstance(func, ast.Name):
        return "", func.id
    return "", ""


def shell_launches(source: str) -> list[tuple[int, str]]:
    """Every place `source` starts, or sets up the starting of, a shell. (line, reason) pairs."""

    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            owner, function = _call_name(node)
            if function == "which" and node.args and _is_shell_word(node.args[0]):
                found.append((node.lineno, "looks up a shell on the host PATH"))
            if owner == "subprocess" and function in SUBPROCESS_FUNCTIONS:
                argv = node.args[0] if node.args else None
                for keyword in node.keywords:
                    if keyword.arg == "args":
                        argv = keyword.value
                    if keyword.arg == "shell" and (
                        not isinstance(keyword.value, ast.Constant) or keyword.value.value
                    ):
                        found.append((node.lineno, "passes shell=True to subprocess"))
                if argv is not None and _starts_with_shell(argv):
                    found.append((node.lineno, "starts a shell through subprocess"))
            if owner == "os" and function in SHELL_STARTERS:
                found.append((node.lineno, f"calls os.{function}, which starts a shell"))
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            value = node.value
            if value is not None and _starts_with_shell(value):
                found.append((node.lineno, "defines a shell command line"))
    return sorted(set(found))


@contextlib.contextmanager
def socket_on_stdin(send: bytes = b""):
    """Make this process's own stdin (fd 0) a socket, which is what makes bash read `.bashrc`."""

    parent, child = socket.socketpair()
    try:
        saved = os.dup(0)
    except OSError:
        saved = None
    try:
        if send:
            parent.sendall(send)
        os.dup2(child.fileno(), 0)
        yield
    finally:
        if saved is not None:
            os.dup2(saved, 0)
            os.close(saved)
        else:
            os.close(0)
        parent.close()
        child.close()


def _capture_launch(**kwargs) -> tuple[list[list[str]], list[dict]]:
    """Run run_bash with subprocess.run replaced; return every command and every call's kwargs."""

    commands: list[list[str]] = []
    options: list[dict] = []

    def fake_run(command, **call_kwargs):
        commands.append(list(command))
        snapshot = dict(call_kwargs)
        environment = call_kwargs["env"]
        snapshot["path_entries"] = environment["PATH"].split(":")
        snapshot["env_names"] = sorted(environment)
        options.append(snapshot)
        if "probe" in command:
            stub_dir = environment["PATH"].split(":")[0]
            names = command[command.index("probe") + 1 :]
            return subprocess.CompletedProcess(
                command, 0, stdout="".join(f"{stub_dir}/{name}\n" for name in names), stderr=""
            )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    with mock.patch.object(bash_launcher.subprocess, "run", side_effect=fake_run):
        run_bash(["-c", "true"], **kwargs)
    return commands, options


@unittest.skipIf(BASH is None, "bash is not installed")
class LauncherInvocationTests(unittest.TestCase):
    """How the launcher starts bash, read off the call it makes."""

    def test_bash_starts_by_absolute_path_without_rc_files(self) -> None:
        commands, _ = _capture_launch()
        self.assertTrue(os.path.isabs(commands[-1][0]), commands[-1])
        self.assertEqual(commands[-1][1:3], ["--norc", "--noprofile"])
        self.assertEqual(commands[-1][3:], ["-c", "true"])

    def test_stdin_is_closed(self) -> None:
        _, options = _capture_launch()
        self.assertIs(options[-1]["stdin"], subprocess.DEVNULL)

    def test_the_environment_is_fresh_and_names_only_what_the_launcher_sets(self) -> None:
        _, options = _capture_launch()
        self.assertEqual(options[-1]["env_names"], ["HOME", "PATH", "TMPDIR"])

    def test_path_is_the_stub_directory_then_the_tool_directory_and_nothing_else(self) -> None:
        _, options = _capture_launch()
        entries = options[-1]["path_entries"]
        self.assertEqual(len(entries), 2, entries)
        for system_directory in ("/usr/bin", "/bin", "/usr/local/bin", "/usr/sbin", "/sbin"):
            self.assertNotIn(system_directory, entries)

    def test_the_probe_runs_through_the_same_launcher_before_the_step(self) -> None:
        commands, options = _capture_launch()
        self.assertEqual(len(commands), 2, commands)
        probe, step = commands
        self.assertIn("probe", probe)
        self.assertEqual(probe[:3], step[:3])
        self.assertIs(options[0]["stdin"], subprocess.DEVNULL)

    def test_the_step_does_not_run_when_the_refusal_fires(self) -> None:
        with (
            mock.patch.object(
                bash_launcher, "refuse_unless_stubbed", side_effect=LauncherRefusal("stub")
            ),
            mock.patch.object(bash_launcher.subprocess, "run") as run,
        ):
            with self.assertRaises(LauncherRefusal):
                run_bash(["-c", "true"])
        run.assert_not_called()

    def test_stdin_cannot_be_overridden_and_path_cannot_be_supplied(self) -> None:
        with self.assertRaises(ValueError):
            run_bash(["-c", "true"], stdin=None)
        with self.assertRaises(ValueError):
            run_bash(["-c", "true"], env={"PATH": "/usr/bin"})

    def test_a_container_or_network_tool_cannot_be_asked_for_real(self) -> None:
        for tool in GUARDED_TOOLS:
            if tool == "python3":
                continue
            with self.subTest(tool=tool), self.assertRaises(ValueError):
                run_bash(["-c", "true"], tools=(tool,))


@unittest.skipIf(BASH is None, "bash is not installed")
class LauncherBehaviourTests(unittest.TestCase):
    """What a step sees when it runs through the launcher."""

    def test_a_bashrc_decoy_ahead_of_everything_never_runs(self) -> None:
        """
        A `.bashrc` that puts a fake `buildah` first, a socket on stdin and `SSH_CLIENT` set.

        Bash reads `~/.bashrc` when its stdin is a socket (or `SSH_CLIENT` is set) unless it is
        started with `--norc`. If the launcher stopped passing `--norc`, the decoy would win
        `command -v buildah` and the launcher would refuse to run the step, which fails this
        test too; if it ever ran the step anyway, the marker below would exist.
        """

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            decoy = root / "decoy"
            home.mkdir()
            decoy.mkdir()
            marker = root / "decoy-ran"
            write_stub(decoy, "buildah", f"#!/bin/sh\ntouch '{marker}'\n")
            (home / ".bashrc").write_text(f'PATH="{decoy}:${{PATH}}"\n', encoding="utf-8")

            with socket_on_stdin():
                result = run_bash(
                    ["-c", "buildah build ."],
                    env={"HOME": str(home), "SSH_CLIENT": "127.0.0.1 1 2"},
                )

            self.assertFalse(marker.exists(), "the decoy buildah ran")
            self.assertEqual(result.returncode, UNEXPECTED_STATUS, result.stderr)
            self.assertIn("unexpected buildah", result.stderr)

    def test_a_socket_on_the_test_process_stdin_never_reaches_the_step(self) -> None:
        with socket_on_stdin(b"data from the parent\n"):
            result = run_bash(
                ["-c", 'if read -r line; then echo "read: ${line}"; else echo eof; fi']
            )
        self.assertEqual(result.stdout.strip(), "eof")

    def test_input_is_the_one_way_to_give_the_step_stdin(self) -> None:
        result = run_bash(["-c", "cat"], input="given\n")
        self.assertEqual(result.stdout, "given\n")

    def test_the_options_and_arguments_reach_bash(self) -> None:
        result = run_bash(["-c", 'printf "%s %s" "$-" "$0"', "named"], options=("-e",))
        flags, _, name = result.stdout.partition(" ")
        self.assertIn("e", flags)
        self.assertNotIn("i", flags)
        self.assertEqual(name, "named")

    def test_every_guarded_tool_resolves_inside_the_stub_directory(self) -> None:
        body = 'printf "%s\\n" "${PATH}"; for tool in "$@"; do command -v "${tool}"; done'
        result = run_bash(["-c", body, "probe", *GUARDED_TOOLS])
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        stub_directory = lines[0].split(":")[0]
        self.assertEqual(lines[1:], [f"{stub_directory}/{tool}" for tool in GUARDED_TOOLS])

    def test_a_guarded_tool_nobody_stubbed_fails_loudly(self) -> None:
        for tool in GUARDED_TOOLS:
            with self.subTest(tool=tool):
                result = run_bash(["-c", f"{tool} --version"])
                self.assertEqual(result.returncode, UNEXPECTED_STATUS)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"unexpected {tool}", result.stderr)

    def test_a_stub_the_caller_supplies_replaces_the_unexpected_one(self) -> None:
        result = run_bash(["-c", "gh version"], stubs={"gh": "#!/bin/sh\necho stubbed gh\n"})
        self.assertEqual(result.stdout.strip(), "stubbed gh")

    def test_the_tool_directory_holds_plain_utilities_and_no_guarded_tool(self) -> None:
        result = run_bash(["-c", 'for entry in "${PATH#*:}"/*; do basename "${entry}"; done'])
        names = set(result.stdout.split())
        self.assertTrue(names, "the tool directory is empty")
        self.assertLessEqual(names, set(PLAIN_TOOLS))
        self.assertFalse(names & set(GUARDED_TOOLS))
        self.assertTrue({"cat", "rm", "mktemp"} <= names)

    def test_a_real_python3_is_only_there_when_the_test_names_it(self) -> None:
        stubbed = run_bash(["-c", "python3 -c 'print(1)'"])
        self.assertEqual(stubbed.returncode, UNEXPECTED_STATUS)
        self.assertIn("unexpected python3", stubbed.stderr)
        if not _on_host("python3"):
            self.skipTest("python3 is not installed in /usr/bin")
        real = run_bash(["-c", 'command -v python3; printf "%s" "${PATH#*:}"'], tools=("python3",))
        found, _, tool_directory = real.stdout.partition("\n")
        self.assertEqual(found, f"{tool_directory}/python3")

    def test_home_and_tmpdir_are_fresh_directories_the_step_can_write(self) -> None:
        body = 'printf "%s\\n%s\\n" "${HOME}" "${TMPDIR}"; touch "${HOME}/a" "${TMPDIR}/b"'
        result = run_bash(["-c", body])
        self.assertEqual(result.returncode, 0, result.stderr)
        home, temporary = result.stdout.splitlines()
        self.assertNotEqual(home, os.path.expanduser("~"))
        self.assertNotEqual(home, temporary)
        self.assertFalse(Path(home).exists(), "the launcher left its scratch directory behind")

    def test_a_test_can_replace_home_and_tmpdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_bash(["-c", 'printf "%s" "${HOME}"'], env={"HOME": tmp})
        self.assertEqual(result.stdout, tmp)


@unittest.skipIf(BASH is None, "bash is not installed")
class RefusalTests(unittest.TestCase):
    """The check that runs before any step does."""

    def _stub_directory(self, root: Path) -> Path:
        stubs = root / "stubs"
        stubs.mkdir()
        for tool in GUARDED_TOOLS:
            write_stub(stubs, tool, unexpected_stub(tool))
        return stubs

    def test_it_passes_when_every_tool_resolves_in_the_stub_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stubs = self._stub_directory(root)
            refuse_unless_stubbed(stubs, {"PATH": str(stubs)}, root)

    def test_it_refuses_when_a_decoy_directory_comes_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stubs = self._stub_directory(root)
            decoy = root / "decoy"
            decoy.mkdir()
            write_stub(decoy, "podman", "#!/bin/sh\nexit 0\n")
            with self.assertRaises(LauncherRefusal) as refusal:
                refuse_unless_stubbed(stubs, {"PATH": f"{decoy}:{stubs}"}, root)
            self.assertIn("podman", str(refusal.exception))

    def test_it_refuses_when_a_tool_has_no_stub_at_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stubs = self._stub_directory(root)
            (stubs / "cosign").unlink()
            with self.assertRaises(LauncherRefusal):
                refuse_unless_stubbed(stubs, {"PATH": str(stubs)}, root)

    def test_it_refuses_when_a_real_directory_is_on_the_path(self) -> None:
        # The shape this file exists for: `/usr/bin` still on PATH behind the stub directory.
        # A tool with no stub then resolves to the real binary, when one is installed.
        installed = next((tool for tool in GUARDED_TOOLS if _on_host(tool)), None)
        if installed is None:
            self.skipTest("no guarded tool is installed on this host")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stubs = self._stub_directory(root)
            (stubs / installed).unlink()
            with self.assertRaises(LauncherRefusal) as refusal:
                refuse_unless_stubbed(stubs, {"PATH": f"{stubs}:/usr/bin:/bin"}, root)
            self.assertIn(installed, str(refusal.exception))


def _on_host(tool: str) -> bool:
    return any(os.access(f"{directory}/{tool}", os.X_OK) for directory in ("/usr/bin", "/bin"))


class ScannerTests(unittest.TestCase):
    """The scan below is only worth anything if it sees each way of starting a shell."""

    def reasons(self, source: str) -> list[str]:
        return [reason for _, reason in shell_launches(source)]

    def test_it_sees_every_way_a_test_starts_bash_today(self) -> None:
        for source in (
            'import subprocess\nsubprocess.run(["bash", "-c", body])',
            'import subprocess\nsubprocess.run(["bash", "--norc", "--noprofile", "-c", body])',
            'import subprocess\nsubprocess.run(["/bin/bash", script])',
            'import subprocess\nsubprocess.run(["/usr/bin/bash", script])',
            'import subprocess\nsubprocess.run(["sh", "-c", body])',
            "import subprocess\nsubprocess.run([BASH, script])",
            "import subprocess\nsubprocess.run([*GITHUB_BASH, '-c', body])",
            "import subprocess\nsubprocess.run(args=[BASH, script])",
            'import subprocess\nsubprocess.Popen(("bash", "-c", body))',
            'import subprocess\nsubprocess.check_output(["bash", script])',
            "import subprocess\nsubprocess.run(body, shell=True)",
            "import os\nos.system(body)",
            "import os\nos.popen(body)",
            'import shutil\nBASH = shutil.which("bash")',
            'GITHUB_BASH = ["bash", "--noprofile", "--norc", "-e"]',
            'RUNNER_SHELL: list[str] = ["bash", "-eo", "pipefail"]',
            'import shutil\nshutil.which("sh")',
        ):
            with self.subTest(source=source):
                self.assertTrue(shell_launches(source), f"not seen: {source}")

    def test_it_leaves_other_programs_and_plain_strings_alone(self) -> None:
        for source in (
            'import subprocess\nsubprocess.run(["git", "init", "-q", "."], check=True)',
            "import subprocess\nsubprocess.run([sys.executable, '-m', 'pytest'])",
            "import subprocess\nsubprocess.run(command, shell=False)",
            'import shutil\nJQ = shutil.which("jq")',
            'ROWS = [("bash -c \'git log -p\'", "refused")]',
            'text = "bash --norc -c true"',
            'import subprocess\nsubprocess.run(["python3", "-I", "bash"])',
            "run_bash(['-c', body], tools=('git',))",
        ):
            with self.subTest(source=source):
                self.assertEqual(shell_launches(source), [], source)

    def test_it_names_the_line_and_the_reason(self) -> None:
        found = shell_launches('import subprocess\n\nsubprocess.run(["bash", "-c", body])\n')
        self.assertEqual(found, [(3, "starts a shell through subprocess")])


class OnlyTheLauncherStartsBashTests(unittest.TestCase):
    def test_no_test_file_starts_a_shell_except_through_the_launcher(self) -> None:
        files = sorted(
            path for path in TESTS_DIR.rglob("*.py") if path.name not in EXEMPT
        )
        self.assertGreater(len(files), 50, "the scan found too few test files to mean anything")
        offenders = []
        for path in files:
            for line, reason in shell_launches(path.read_text(encoding="utf-8")):
                offenders.append(f"{path.relative_to(TESTS_DIR.parent)}:{line}: {reason}")
        self.assertEqual(
            offenders,
            [],
            "start bash through tests/bash_launcher.py's run_bash, which closes stdin, skips "
            "rc files and puts only stubs and plain utilities on PATH:\n" + "\n".join(offenders),
        )

    def test_the_launcher_is_the_only_exempt_code_that_starts_a_shell(self) -> None:
        # The exemption is for the one file that must name bash. This file starts none itself.
        own = (TESTS_DIR / "test_bash_launcher.py").read_text(encoding="utf-8")
        self.assertEqual(shell_launches(own), [])
        launcher = (TESTS_DIR / "bash_launcher.py").read_text(encoding="utf-8")
        self.assertTrue(shell_launches(launcher), "the launcher no longer starts bash")


if __name__ == "__main__":
    unittest.main()
