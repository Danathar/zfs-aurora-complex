"""
Script: tests/test_bash_launcher.py
What: Holds tests/bash_launcher.py to what it promises, and fails when a test file starts bash any other way.
Doing: Checks the launcher's own invocation (absolute bash, `--norc --noprofile`, closed stdin, a fresh environment, a PATH of a stub directory plus symlinks to plain utilities, no pass-through of other `subprocess` options), runs startup-file decoys (an interactive shell, a login shell, a socket on stdin) through it, and parses every file under tests/ for a way to start a process that does not go through it: other import names, `+`-built and `env`-fronted argument lists, repository scripts run by their shebang, `exec`/`spawn`/`pty`/`asyncio` starters, and a child given the host's PATH.
Why: A socket on stdin makes bash load `~/.bashrc`, and a PATH that still names `/usr/bin` lets any tool with no stub resolve to the real one, so a test can run a real `buildah`, `podman`, `skopeo` or `cosign` on a developer machine. #371 fixed two files and left the rest open, and nothing would have noticed the fix being undone (#373).
Goal: Make removing `--norc`, the closed stdin or the PATH construction fail here, and make a new test that starts bash by itself fail here before it can reach a real tool.

A check of `$-` proves nothing about the launcher: it reads the same whether or not `~/.bashrc` was loaded. The decoy test below puts a fake `buildah` ahead of everything in a `.bashrc` and shows it never runs.

Standard library only.
"""

from __future__ import annotations

import ast
import contextlib
import os
import re
import socket
import subprocess
import tempfile
import unittest
from collections.abc import Collection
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

# The only file that may name a shell, by exact path and not by name: the launcher itself. This
# file is scanned like any other: its fixtures are strings the scanner reads, never code it runs.
# The scan gives a precise error at lint time and cannot be complete. The guarantee that no test
# starts a shell or a real container tool is the runtime hook in tests/subprocess_guard.py.
EXEMPT = frozenset({TESTS_DIR / "bash_launcher.py"})

# Files that may read the host's PATH. The first builds a clean git environment and starts git and
# nothing else with it; no repository Python or script runs under it. The second is the runtime
# guard, whose job is to put refusing stubs ahead of the host's PATH for the whole test process.
MAY_READ_HOST_PATH = frozenset(
    {
        TESTS_DIR / "test_claude_settings_git_env.py",
        TESTS_DIR / "subprocess_guard.py",
    }
)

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

# `os` functions that start a process (or hand a string to a shell): `system`, `popen*`, the
# `posix_spawn*` pair, and every `exec*` and `spawn*` variant.
OS_STARTERS = {"system", "popen", "popen2", "popen3", "posix_spawn", "posix_spawnp"}
OS_STARTER_PREFIXES = ("exec", "spawn")
OTHER_STARTERS = {
    "asyncio.create_subprocess_exec",
    "asyncio.create_subprocess_shell",
    "pty.spawn",
}

# What the launcher refuses to pass to `subprocess`, as `run_bash` keyword arguments.
REFUSED_RUN_OPTIONS = {"executable", "preexec_fn", "shell"}

# The runtime guard's mark for the one bash the launcher starts. Any other file that names it
# could let a shell through the guard, so only the launcher may.
LAUNCHER_ONLY_NAMES = {"launcher_call"}

# A first line that starts a shell: `#!/bin/sh`, `#!/usr/bin/env bash`, `#!/usr/bin/env -S bash -e`.
SHELL_SHEBANG = re.compile(rb"#!\s*(?:\S*/)?(?:env\s+(?:-\S+\s+)*)?(?:ash|bash|dash|ksh|sh|zsh)\b")
NOT_SCANNED_DIRECTORIES = {".git", ".venv", "__pycache__", "node_modules", "venv"}


def is_exempt(path: Path) -> bool:
    return path in EXEMPT


def repo_shell_scripts(root: Path) -> frozenset[str]:
    """File names under `root` whose first line is a shell shebang (running one starts a shell)."""

    names = set()
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in NOT_SCANNED_DIRECTORIES]
        for name in files:
            try:
                with open(os.path.join(directory, name), "rb") as handle:
                    first_line = handle.read(200)
            except OSError:
                continue
            if SHELL_SHEBANG.match(first_line):
                names.add(name)
    return frozenset(names)


def _is_shell_word(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.rsplit("/", 1)[-1] in SHELL_NAMES
    )


def _is_env_word(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.rsplit("/", 1)[-1] == "env"
    )


def _is_shell_name(node: ast.AST) -> bool:
    """A name like a shell (`BASH`, `GITHUB_BASH`, `bash_launcher.BASH`), plain or splatted."""

    if isinstance(node, ast.Starred):
        node = node.value
    if isinstance(node, ast.Name):
        identifier = node.id
    elif isinstance(node, ast.Attribute):
        identifier = node.attr
    else:
        return False
    return any(word in identifier.upper() for word in ("BASH", "SHELL"))


def _argv_list(node: ast.AST) -> list[ast.expr] | None:
    """The leading list or tuple of an argument vector, looking through `[...] + extra`."""

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _argv_list(node.left)
    if isinstance(node, ast.List | ast.Tuple) and node.elts:
        return list(node.elts)
    return None


def _starts_with_shell(node: ast.AST) -> bool:
    words = _argv_list(node)
    if words is None:
        return False
    if _is_env_word(words[0]):
        # `env bash`, `/usr/bin/env -i FOO=1 sh`: skip env's own options and assignments.
        for word in words[1:]:
            if (
                isinstance(word, ast.Constant)
                and isinstance(word.value, str)
                and (word.value.startswith("-") or "=" in word.value)
            ):
                continue
            return _is_shell_word(word) or _is_shell_name(word)
        return False
    return _is_shell_word(words[0]) or _is_shell_name(words[0])


def _string_constants(
    node: ast.AST, assignments: dict[str, ast.expr], seen: tuple[str, ...] = ()
) -> list[str]:
    """Every string in `node`, following a name to the value the file assigns it."""

    found = []
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            found.append(child.value)
        elif isinstance(child, ast.Name) and child.id in assignments and child.id not in seen:
            found.extend(_string_constants(assignments[child.id], assignments, (*seen, child.id)))
    return found


def _runs_shell_script(
    argv: ast.AST, scripts: Collection[str], assignments: dict[str, ast.expr]
) -> bool:
    """The first word of `argv` is, or is built from, the name of a repository shell script."""

    words = _argv_list(argv)
    if words is None:
        return False
    names = (text.rsplit("/", 1)[-1] for text in _string_constants(words[0], assignments))
    return any(name in scripts for name in names)


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """Local name -> what it stands for: `sp` -> `subprocess`, `run` -> `subprocess.run`."""

    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    top = alias.name.split(".")[0]
                    aliases[top] = top
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def _qualified(node: ast.AST, aliases: dict[str, str]) -> str:
    """`sp.run` as `subprocess.run`, a bare imported `run` as `subprocess.run`; `""` if neither."""

    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    parts.append(aliases.get(node.id, node.id))
    return ".".join(reversed(parts))


def shell_launches(source: str, scripts: Collection[str] = frozenset()) -> list[tuple[int, str]]:
    """
    Every place `source` starts, or sets up the starting of, a process the launcher does not.

    (line, reason) pairs. `scripts` are the names of the repository's shell scripts: running one
    by its path runs its shebang's shell.
    """

    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    assignments = {
        target.id: node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        used = None
        if isinstance(node, ast.Name):
            used = node.id
        elif isinstance(node, ast.Attribute):
            used = node.attr
        elif isinstance(node, ast.ImportFrom):
            used = next((a.name for a in node.names if a.name in LAUNCHER_ONLY_NAMES), None)
        if used in LAUNCHER_ONLY_NAMES:
            found.append((node.lineno, f"uses {used}, which only tests/bash_launcher.py may use"))
        if isinstance(node, ast.Call):
            name = _qualified(node.func, aliases)
            owner, _, function = name.rpartition(".")
            if function == "which" and node.args and _is_shell_word(node.args[0]):
                found.append((node.lineno, "looks up a shell on the host PATH"))
            if function == "run_bash":
                for keyword in node.keywords:
                    if keyword.arg in REFUSED_RUN_OPTIONS:
                        found.append((node.lineno, f"passes {keyword.arg}= to run_bash"))
            if owner == "subprocess" and function in SUBPROCESS_FUNCTIONS:
                argv = node.args[0] if node.args else None
                if function in {"getoutput", "getstatusoutput"}:
                    found.append((node.lineno, f"calls subprocess.{function}, which starts /bin/sh"))
                for keyword in node.keywords:
                    if keyword.arg == "args":
                        argv = keyword.value
                    if keyword.arg == "shell" and (
                        not isinstance(keyword.value, ast.Constant) or keyword.value.value
                    ):
                        found.append((node.lineno, "passes shell=True to subprocess"))
                if argv is not None and _starts_with_shell(argv):
                    found.append((node.lineno, "starts a shell through subprocess"))
                elif argv is not None and _runs_shell_script(argv, scripts, assignments):
                    found.append((node.lineno, "runs a repository shell script by its shebang"))
            if (
                owner == "os"
                and (function in OS_STARTERS or function.startswith(OS_STARTER_PREFIXES))
            ) or name in OTHER_STARTERS:
                found.append((node.lineno, f"calls {name}, which starts a process"))
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            value = node.value
            if value is not None and _starts_with_shell(value):
                found.append((node.lineno, "defines a shell command line"))
    return sorted(set(found))


def host_path_reads(source: str) -> list[int]:
    """Lines of `source` that read the PATH of the process running the tests."""

    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript):
            key = node.slice
            reads = _qualified(node.value, aliases) == "os.environ"
        elif isinstance(node, ast.Call):
            key = node.args[0] if node.args else None
            reads = _qualified(node.func, aliases) in {"os.environ.get", "os.getenv"}
        else:
            continue
        if reads and isinstance(key, ast.Constant) and key.value == "PATH":
            lines.append(node.lineno)
    return sorted(set(lines))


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


# Startup files bash reads for an interactive shell, a login shell and a shell that thinks it is
# on a network connection. Each one puts the decoy directory ahead of PATH.
STARTUP_FILES = (".bashrc", ".bash_profile", ".bash_login", ".profile")

# The stub a decoy must lose to.
STUB_BUILDAH = "#!/bin/sh\nprintf 'stub buildah'\n"


def _plant_decoy(root: Path) -> tuple[Path, Path]:
    """
    A home whose startup files put a `buildah` that records it ran ahead of everything.

    Returns the home and the marker file the decoy creates.
    """

    home = root / "home"
    decoy = root / "decoy"
    home.mkdir()
    decoy.mkdir()
    marker = root / "decoy-ran"
    write_stub(decoy, "buildah", f"#!/bin/sh\ntouch '{marker}'\n")
    for name in STARTUP_FILES:
        (home / name).write_text(f'PATH="{decoy}:${{PATH}}"\n', encoding="utf-8")
    return home, marker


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
            self.assertRaises(LauncherRefusal),
        ):
            run_bash(["-c", "true"])
        run.assert_not_called()

    def test_stdin_cannot_be_overridden_and_path_cannot_be_supplied(self) -> None:
        with self.assertRaises(TypeError):
            run_bash(["-c", "true"], stdin=None)
        with self.assertRaises(ValueError):
            run_bash(["-c", "true"], env={"PATH": "/usr/bin"})

    def test_no_other_option_reaches_subprocess(self) -> None:
        # Each of these would change what starts, or how, and the launcher has no parameter for it.
        for option, value in (
            ("executable", "/bin/sh"),
            ("shell", True),
            ("preexec_fn", None),
            ("check", True),
            ("capture_output", False),
            ("start_new_session", True),
        ):
            with self.subTest(option=option), self.assertRaises(TypeError):
                run_bash(["-c", "true"], **{option: value})

    def test_curl_and_python3_are_guarded_tools(self) -> None:
        self.assertLessEqual({"curl", "python3"}, set(GUARDED_TOOLS))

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
            home, marker = _plant_decoy(Path(tmp))

            with socket_on_stdin():
                result = run_bash(
                    ["-c", "buildah build ."],
                    env={"HOME": str(home), "SSH_CLIENT": "127.0.0.1 1 2"},
                )

            self.assertFalse(marker.exists(), "the decoy buildah ran")
            self.assertEqual(result.returncode, UNEXPECTED_STATUS, result.stderr)
            self.assertIn("unexpected buildah", result.stderr)

    def test_an_interactive_shell_does_not_read_bashrc(self) -> None:
        # Without --norc, `bash -i` reads ~/.bashrc, which here puts the decoy first. This holds
        # on every bash build, unlike the socket case above.
        with tempfile.TemporaryDirectory() as tmp:
            home, marker = _plant_decoy(Path(tmp))
            result = run_bash(
                ["-i", "-c", "buildah"], stubs={"buildah": STUB_BUILDAH}, env={"HOME": str(home)}
            )
            self.assertFalse(marker.exists(), "a startup file ran and put the decoy first")
        self.assertEqual(result.stdout, "stub buildah")

    def test_a_login_shell_does_not_read_a_profile(self) -> None:
        # Without --noprofile, `bash -l` reads ~/.bash_profile.
        with tempfile.TemporaryDirectory() as tmp:
            home, marker = _plant_decoy(Path(tmp))
            result = run_bash(
                ["-l", "-c", "buildah"], stubs={"buildah": STUB_BUILDAH}, env={"HOME": str(home)}
            )
            self.assertFalse(marker.exists(), "a profile ran and put the decoy first")
        self.assertEqual(result.stdout, "stub buildah")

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

    def test_the_step_starts_in_the_temporary_home_unless_the_test_says_otherwise(self) -> None:
        body = 'pwd -P; cd "${HOME}"; pwd -P'
        started, home = run_bash(["-c", body]).stdout.splitlines()
        self.assertEqual(started, home)
        with tempfile.TemporaryDirectory() as tmp:
            elsewhere = run_bash(["-c", "pwd -P"], cwd=tmp).stdout.strip()
            self.assertEqual(elsewhere, os.path.realpath(tmp))

    def test_a_test_can_replace_home_and_tmpdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_bash(["-c", 'printf "%s" "${HOME}"'], env={"HOME": tmp})
        self.assertEqual(result.stdout, tmp)


class LauncherErrorTests(unittest.TestCase):
    """What the launcher does when the machine cannot give it what a step needs."""

    def test_no_bash_is_an_error_and_not_a_skip(self) -> None:
        with (
            mock.patch.object(bash_launcher, "BASH", None),
            self.assertRaises(LauncherRefusal) as refusal,
        ):
            run_bash(["-c", "true"])
        self.assertIn("bash is not installed", str(refusal.exception))

    def test_a_missing_utility_is_an_error_and_not_left_out(self) -> None:
        with self.assertRaises(LauncherRefusal) as refusal:
            run_bash(["-c", "true"], tools=("no-such-utility-for-the-launcher",))
        self.assertIn("no-such-utility-for-the-launcher", str(refusal.exception))

    def test_a_missing_plain_utility_is_an_error_too(self) -> None:
        with (
            tempfile.TemporaryDirectory() as empty,
            mock.patch.object(bash_launcher, "HOST_TOOL_PATH", empty),
            self.assertRaises(LauncherRefusal) as refusal,
        ):
            run_bash(["-c", "true"])
        self.assertIn(f"awk is not in {empty}", str(refusal.exception))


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


# The name of a shell script, for the fixtures that run one by its shebang.
FIXTURE_SCRIPTS = frozenset({"gate.sh"})


class ScannerTests(unittest.TestCase):
    """The scan below is only worth anything if it sees each way of starting a shell."""

    def reasons(self, source: str) -> list[str]:
        return [reason for _, reason in shell_launches(source, FIXTURE_SCRIPTS)]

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
            "import subprocess\nsubprocess.getoutput(body)",
            "import subprocess\nsubprocess.getstatusoutput(body)",
            "from subprocess import getoutput\ngetoutput(body)",
            'import shutil\nBASH = shutil.which("bash")',
            'GITHUB_BASH = ["bash", "--noprofile", "--norc", "-e"]',
            'RUNNER_SHELL: list[str] = ["bash", "-eo", "pipefail"]',
            'import shutil\nshutil.which("sh")',
        ):
            with self.subTest(source=source):
                self.assertTrue(shell_launches(source, FIXTURE_SCRIPTS), f"not seen: {source}")

    def test_it_sees_a_shell_started_under_another_import_name(self) -> None:
        for source in (
            'from subprocess import run\nrun(["bash", "-c", body])',
            'from subprocess import run as start\nstart(["bash", script])',
            'from subprocess import Popen\nPopen(["sh", script])',
            'from subprocess import check_output\ncheck_output(body, shell=True)',
            'import subprocess as sp\nsp.run(["bash", "-c", body])',
            'import subprocess as sp\nsp.run(body, shell=True)',
            "from os import system\nsystem(body)",
            "import os as operating_system\noperating_system.system(body)",
            'from shutil import which\nwhich("bash")',
            'import shutil as su\nsu.which("sh")',
        ):
            with self.subTest(source=source):
                self.assertTrue(shell_launches(source), f"not seen: {source}")

    def test_it_sees_an_argument_list_that_is_not_a_plain_literal(self) -> None:
        for source in (
            'import subprocess\nsubprocess.run(["bash", "-c", body] + extra)',
            'import subprocess\nsubprocess.run(("bash", "-c", body) + extra)',
            'import subprocess\nsubprocess.run(["bash"] + flags + [script])',
            'import subprocess\nsubprocess.run(args=["sh", "-c"] + [body])',
            "import subprocess\nsubprocess.run([bash_launcher.BASH, script])",
            "import subprocess\nsubprocess.run([launcher.BASH, '-c', body] + extra)",
            "import subprocess\nsubprocess.run([*config.GITHUB_BASH, script])",
            "import subprocess\nsubprocess.run([self.shell, script])",
            'COMMAND = ["bash", "-c"] + [body]',
            "COMMAND = [bash_launcher.BASH, script]",
        ):
            with self.subTest(source=source):
                self.assertTrue(shell_launches(source), f"not seen: {source}")

    def test_it_sees_run_bash_given_an_option_the_launcher_refuses(self) -> None:
        for source in (
            'run_bash(["-c", body], shell=True)',
            'run_bash(["-c", body], executable="/bin/sh")',
            'run_bash(["-c", body], preexec_fn=os.setsid)',
            'bash_launcher.run_bash(["-c", body], shell=True)',
            'from tests.bash_launcher import run_bash as go\ngo(["-c", body], shell=True)',
        ):
            with self.subTest(source=source):
                self.assertTrue(shell_launches(source), f"not seen: {source}")

    def test_it_sees_a_shell_script_run_by_its_shebang(self) -> None:
        for source in (
            (
                "import subprocess\nSCRIPT = ROOT / 'hooks' / 'gate.sh'\n"
                "subprocess.run([str(SCRIPT)], env=os.environ)"
            ),
            'import subprocess\nsubprocess.run(["./gate.sh"])',
            'import subprocess\nsubprocess.run(["/repo/hooks/gate.sh", "--check"])',
            'import subprocess\nsubprocess.run([ROOT / "hooks" / "gate.sh", arg])',
            'import subprocess\nsubprocess.check_output([str(ROOT / "gate.sh")] + extra)',
            (
                'import subprocess\nHOOK = "hooks/gate.sh"\nSCRIPT = ROOT / HOOK\n'
                "subprocess.run(args=[SCRIPT])"
            ),
        ):
            with self.subTest(source=source):
                self.assertIn("runs a repository shell script by its shebang", self.reasons(source))

    def test_it_sees_a_shell_started_through_env(self) -> None:
        for source in (
            'import subprocess\nsubprocess.run(["env", "bash", "-c", body])',
            'import subprocess\nsubprocess.run(["/usr/bin/env", "bash"])',
            'import subprocess\nsubprocess.run(["/usr/bin/env", "sh", script])',
            'import subprocess\nsubprocess.run(["env", "-i", "HOME=/tmp", "bash", script])',
            'import subprocess\nsubprocess.run(["env", "-S", "bash", "-e"])',
            'import subprocess\nsubprocess.run(["env", "bash"] + extra)',
            'COMMAND = ["/usr/bin/env", "zsh", script]',
        ):
            with self.subTest(source=source):
                self.assertTrue(shell_launches(source), f"not seen: {source}")

    def test_it_sees_a_shell_by_the_base_name_of_an_absolute_path(self) -> None:
        for shell in (
            "/usr/local/bin/bash",
            "/usr/bin/dash",
            "/bin/zsh",
            "/usr/bin/sh",
            "/opt/homebrew/bin/bash",
            "/bin/ksh",
            "/bin/ash",
        ):
            source = f'import subprocess\nsubprocess.run(["{shell}", script])'
            with self.subTest(shell=shell):
                self.assertTrue(shell_launches(source), f"not seen: {source}")

    def test_it_sees_the_other_ways_to_start_a_process(self) -> None:
        for source in (
            'import os\nos.execv("/usr/bin/true", ["true"])',
            'import os\nos.execvp("true", ["true"])',
            'import os\nos.execle("/usr/bin/true", "true", env)',
            'import os\nos.execlp("true", "true")',
            'import os\nos.spawnv(os.P_WAIT, "/usr/bin/true", ["true"])',
            'import os\nos.spawnvp(os.P_WAIT, "true", ["true"])',
            'import os\nos.spawnlpe(os.P_WAIT, "true", "true", env)',
            'import os\nos.posix_spawn("/usr/bin/true", ["true"], env)',
            'import os\nos.posix_spawnp("true", ["true"], env)',
            'from os import execvp\nexecvp("true", ["true"])',
            'from os import posix_spawn as launch\nlaunch("/usr/bin/true", ["true"], env)',
            'import pty\npty.spawn(["true"])',
            'from pty import spawn\nspawn(["true"])',
            'import asyncio\ntask = asyncio.create_subprocess_exec("true")',
            'import asyncio\ntask = asyncio.create_subprocess_shell("true")',
            'from asyncio import create_subprocess_exec\ntask = create_subprocess_exec("true")',
            'import asyncio as aio\ntask = aio.create_subprocess_exec("true")',
        ):
            with self.subTest(source=source):
                self.assertTrue(shell_launches(source), f"not seen: {source}")

    def test_it_sees_the_launchers_mark_used_anywhere_else(self) -> None:
        # The mark lets the one bash it names start, so a test that set it could start a shell.
        for source in (
            "from tests import subprocess_guard as g\nwith g.launcher_call(BASH):\n    pass",
            "from tests.subprocess_guard import launcher_call",
            "from tests.subprocess_guard import launcher_call as mark",
            "import tests.subprocess_guard as guard\nmark = guard.launcher_call",
            "with guard.launcher_call('/usr/bin/bash'):\n    pass",
        ):
            with self.subTest(source=source):
                self.assertIn(
                    "uses launcher_call, which only tests/bash_launcher.py may use",
                    self.reasons(source),
                )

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
            'run_bash(["-c", body], timeout=5, input="x", text=False, cwd=root)',
            'from subprocess import run\nrun(["git", "status"])',
            'import subprocess as sp\nsp.run(["git", "status"] + extra)',
            'import subprocess\nsubprocess.run(["env", "git", "status"])',
            'import subprocess\nsubprocess.run(["/usr/bin/env", "FOO=1", "git", "status"])',
            'import subprocess\nsubprocess.run(["/usr/bin/env"])',
            (
                'import subprocess\nSCRIPT = ROOT / "sign_image.py"\n'
                'subprocess.run([sys.executable, "-I", str(SCRIPT)])'
            ),
            'import subprocess\nsubprocess.run(["git", "hash-object", "gate.sh"])',
            'import os\nos.path.join("a", "b")\nos.environ.get("HOME")\nos.getcwd()',
            'import os\nos.walk(root)\nos.getpid()\nos.kill(1, 0)',
            "import asyncio\nasyncio.run(main())",
            "import pty\npty.openpty()",
            "from subprocess import CompletedProcess\nCompletedProcess(args, 0)",
            "run(command)",
            "system(command)",
        ):
            with self.subTest(source=source):
                self.assertEqual(shell_launches(source, FIXTURE_SCRIPTS), [], source)

    def test_it_names_the_line_and_the_reason(self) -> None:
        found = shell_launches('import subprocess\n\nsubprocess.run(["bash", "-c", body])\n')
        self.assertEqual(found, [(3, "starts a shell through subprocess")])


class RepoShellScriptTests(unittest.TestCase):
    def test_it_finds_the_scripts_whose_first_line_starts_a_shell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "hooks").mkdir()
            (root / ".git").mkdir()
            files = {
                "hooks/env-bash.sh": "#!/usr/bin/env bash\necho\n",
                "hooks/plain-sh": "#!/bin/sh\necho\n",
                "hooks/env-split": "#!/usr/bin/env -S bash -e\necho\n",
                "hooks/dash-path": "#! /usr/local/bin/dash\necho\n",
                "hooks/python": "#!/usr/bin/env python3\nprint()\n",
                "hooks/bashful": "#!/usr/bin/bashful\n",
                "hooks/later": "echo\n#!/bin/sh\n",
                "hooks/notes.txt": "run it with #!/bin/sh\n",
                ".git/hook-sh": "#!/bin/sh\n",
            }
            for name, text in files.items():
                (root / name).write_text(text, encoding="utf-8")
            (root / "binary").write_bytes(b"\x00\xff\x00")
            self.assertEqual(
                repo_shell_scripts(root),
                {"env-bash.sh", "plain-sh", "env-split", "dash-path"},
            )

    def test_the_tree_has_the_two_shell_scripts_this_repository_ships(self) -> None:
        scripts = repo_shell_scripts(TESTS_DIR.parent)
        self.assertLessEqual({"gate-git-diff.sh", "build-image.sh"}, scripts)


class HostPathScannerTests(unittest.TestCase):
    def test_it_sees_each_way_a_test_reads_the_host_path(self) -> None:
        for source in (
            'import os\nenv = {"PATH": os.environ.get("PATH", "")}',
            'import os\nenv = {"PATH": os.environ["PATH"]}',
            'import os\nPATH = os.getenv("PATH")',
            'import os\nPATH = os.getenv("PATH", "")',
            'from os import environ\nPATH = environ["PATH"]',
            'from os import getenv\nPATH = getenv("PATH")',
            'import os as o\nPATH = o.environ.get("PATH")',
        ):
            with self.subTest(source=source):
                self.assertTrue(host_path_reads(source), f"not seen: {source}")

    def test_it_leaves_other_variables_and_other_dictionaries_alone(self) -> None:
        for source in (
            'import os\nHOME = os.environ.get("HOME")',
            'import os\nHOME = os.environ["HOME"]',
            'import os\nos.getenv("GITHUB_PATH")',
            'env = {"PATH": "/nonexistent"}',
            'import os\nenv = dict(os.environ)',
            'config = {}\nconfig["PATH"]',
            'other.environ["PATH"]',
        ):
            with self.subTest(source=source):
                self.assertEqual(host_path_reads(source), [], source)

    def test_it_names_the_line(self) -> None:
        self.assertEqual(host_path_reads('import os\n\nPATH = os.environ["PATH"]\n'), [3])


class OnlyTheLauncherStartsBashTests(unittest.TestCase):
    def test_only_the_launcher_is_exempt_and_by_exact_path(self) -> None:
        self.assertTrue(is_exempt(TESTS_DIR / "bash_launcher.py"))
        for path in (
            TESTS_DIR / "test_bash_launcher.py",
            TESTS_DIR / "subprocess_guard.py",
            TESTS_DIR / "e2e" / "bash_launcher.py",
            TESTS_DIR / "helpers" / "test_bash_launcher.py",
            TESTS_DIR / "test_something.py",
            TESTS_DIR.parent / "bash_launcher.py",
        ):
            with self.subTest(path=path):
                self.assertFalse(is_exempt(path))

    def test_no_test_file_starts_a_shell_except_through_the_launcher(self) -> None:
        files = sorted(path for path in TESTS_DIR.rglob("*.py") if not is_exempt(path))
        self.assertGreater(len(files), 50, "the scan found too few test files to mean anything")
        scripts = repo_shell_scripts(TESTS_DIR.parent)
        offenders = []
        for path in files:
            for line, reason in shell_launches(path.read_text(encoding="utf-8"), scripts):
                offenders.append(f"{path.relative_to(TESTS_DIR.parent)}:{line}: {reason}")
        self.assertEqual(
            offenders,
            [],
            "start bash through tests/bash_launcher.py's run_bash, which closes stdin, skips "
            "rc files and puts only stubs and plain utilities on PATH:\n" + "\n".join(offenders),
        )

    def test_no_test_file_hands_a_child_process_the_host_path(self) -> None:
        offenders = []
        for path in sorted(TESTS_DIR.rglob("*.py")):
            if is_exempt(path) or path in MAY_READ_HOST_PATH:
                continue
            for line in host_path_reads(path.read_text(encoding="utf-8")):
                offenders.append(f"{path.relative_to(TESTS_DIR.parent)}:{line}")
        self.assertEqual(
            offenders,
            [],
            "a child process gets the host's PATH, so it can find the developer's own "
            "container tools; give it an empty directory or the launcher's PATH:\n"
            + "\n".join(offenders),
        )

    def test_only_the_launcher_uses_the_guards_mark(self) -> None:
        offenders = []
        for path in sorted(TESTS_DIR.rglob("*.py")):
            if is_exempt(path):
                continue
            for line, reason in shell_launches(path.read_text(encoding="utf-8")):
                if "launcher_call" in reason:
                    offenders.append(f"{path.relative_to(TESTS_DIR.parent)}:{line}")
        self.assertEqual(offenders, [], "only tests/bash_launcher.py may use launcher_call")
        launcher = (TESTS_DIR / "bash_launcher.py").read_text(encoding="utf-8")
        self.assertIn("launcher_call(BASH)", launcher)

    def test_the_launcher_is_the_only_exempt_code_that_starts_a_shell(self) -> None:
        # The exemption is for the one file that must name bash. This file is scanned like the
        # rest and starts none itself.
        own = (TESTS_DIR / "test_bash_launcher.py").read_text(encoding="utf-8")
        self.assertEqual(shell_launches(own, repo_shell_scripts(TESTS_DIR.parent)), [])
        launcher = (TESTS_DIR / "bash_launcher.py").read_text(encoding="utf-8")
        self.assertTrue(shell_launches(launcher), "the launcher no longer starts bash")


if __name__ == "__main__":
    unittest.main()
