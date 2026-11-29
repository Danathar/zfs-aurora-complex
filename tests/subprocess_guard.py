"""
Script: tests/subprocess_guard.py
What: A runtime backstop that stops any test in the process from starting a real container or network tool, a shell, or a repository script, whatever the test code looks like.
Doing: Installs a `sys.addaudithook` hook that looks at every `subprocess.Popen`, `os.system`, `os.exec*`, `os.posix_spawn*` and `os.spawn*` event before anything runs, works out the program that would actually start (`executable=` if given, else `argv[0]`, looking through `env`, `timeout`, `nice`, `stdbuf`, `nohup`, `sudo`, `ionice` and `setsid`, and resolving a bare name against the PATH the child would get), and raises `SubprocessRefused` unless the start is allowed. It also puts a directory of refusing stubs for every guarded tool first on the test process's own PATH.
Why: The static scan in tests/test_bash_launcher.py reads test source for ways of starting a shell, and every review of it found another gap (a renamed import, a plain string as argv, `executable=`, `timeout bash`). It also cannot see `ci_tools` code that a test forgot to mock, which would run a real `buildah`, `podman` or `skopeo` with the host PATH. Both end the same way: a unit test acting on a developer's own container storage and registry credentials.
Goal: Make "a test reached a real tool" impossible whatever the test looks like, under `pytest`, `python3 tests/run_tests.py` and `python3 -I -m unittest discover -s tests`, and make the refusal name the test that tried.

What the hook allows, and what it refuses:

  * A start made by tests/bash_launcher.py is allowed. The launcher marks its own calls with
    `launcher_call()`, and registers the stub directory it made with `launcher_stub_directory()`.
  * A guarded tool (`GUARDED_TOOLS` in tests/bash_launcher.py) is refused unless it resolves
    inside a stub directory the launcher registered. The check is on the resolved path, so an
    absolute path to the real tool, a symlink to it under another name and a bare name that finds
    it on PATH are all refused. A name that resolves to nothing cannot run, so it is left alone.
  * A shell (`bash`, `sh`, `dash`, `zsh` and the like) is refused. `shell=True`, `os.system` and
    `subprocess.getoutput` start `/bin/sh`, so they are refused too.
  * A script with a shebang that sits in this repository, or whose shebang names a shell, is
    refused, so a repository script cannot be started by its path.
  * `sys.executable` is allowed only when no real guarded tool is on the PATH the child would get.
    A child Python can run `ci_tools` code, which calls `podman` by bare name.

What it does not cover: a process started without Python's own start functions (a C extension
that calls `fork` and `exec` itself), and a program that is not guarded and not a shell (`git`,
`jq`, `node`). In-process library calls need no cover: none of the guarded tools runs in-process.

Standard library only.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import shlex
import shutil
import sys
import tempfile
import threading
import unittest
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Events that start a process. `subprocess.Popen` carries (executable, args, cwd, env),
# `os.exec` and `os.posix_spawn` carry (path, args, env), `os.spawn` carries (mode, path, args,
# env) and `os.system` carries (command,). `os.popen`, `subprocess.run`, `subprocess.getoutput`,
# `pty.spawn` and asyncio's subprocess functions all end in one of these.
WATCHED_EVENTS = frozenset(
    {"subprocess.Popen", "os.exec", "os.posix_spawn", "os.spawn", "os.system"}
)

# Programs that read a script or a command line. Starting one is the launcher's job.
SHELL_NAMES = frozenset({"ash", "bash", "csh", "dash", "fish", "ksh", "sh", "tcsh", "zsh"})

# Programs that start another program from their arguments. Each is looked through to the program
# it starts, so `timeout 5 bash` is judged as `bash`.
WRAPPER_NAMES = frozenset(
    {"env", "ionice", "nice", "nohup", "setsid", "stdbuf", "sudo", "timeout"}
)

# How far a chain of wrappers is followed. `env nice timeout 5 sudo bash` is four deep.
MAX_WRAPPER_DEPTH = 16

# What a refusing stub on the test process's own PATH exits with. The same number the launcher's
# stubs use, so a log reads the same either way.
STUB_EXIT_STATUS = 97


class SubprocessRefused(AssertionError):
    """A test started, or tried to start, a process the guard does not allow."""


_state = threading.local()
_launcher_directories: set[str] = set()
_refusing_directories: set[str] = set()
_guarded_tools: frozenset[str] = frozenset()
_python_real_path = os.path.realpath(sys.executable) if sys.executable else ""
_installed = False
_process_stub_directory = ""


# -- what the launcher tells the hook -------------------------------------------------------


@contextlib.contextmanager
def launcher_call() -> Iterator[None]:
    """Mark the starts made inside the block as the launcher's own."""

    _state.depth = getattr(_state, "depth", 0) + 1
    try:
        yield
    finally:
        _state.depth -= 1


@contextlib.contextmanager
def launcher_stub_directory(path: str | os.PathLike[str]) -> Iterator[None]:
    """Register `path` as a stub directory the launcher made, for the length of the block."""

    forms = _path_forms(os.fspath(path))
    _launcher_directories.update(forms)
    _refusing_directories.update(forms)
    try:
        yield
    finally:
        _launcher_directories.difference_update(forms)
        _refusing_directories.difference_update(forms)


def _path_forms(path: str) -> set[str]:
    return {os.path.normpath(os.path.abspath(path)), os.path.realpath(path)}


# -- install ----------------------------------------------------------------------------------


def is_installed() -> bool:
    return _installed


def process_stub_directory() -> str:
    """The directory of refusing stubs that is first on this process's PATH ('' before install)."""

    return _process_stub_directory


def guarded_tools() -> frozenset[str]:
    return _guarded_tools


def install() -> None:
    """
    Put refusing stubs first on this process's PATH and start watching process starts.

    Safe to call again: the second call does nothing. It cannot be undone, because an audit hook
    cannot be removed, which is the point.
    """

    global _installed, _guarded_tools, _process_stub_directory
    if _installed:
        return
    from tests import bash_launcher  # imported here: the launcher imports this module

    _guarded_tools = frozenset(bash_launcher.GUARDED_TOOLS)
    directory = tempfile.mkdtemp(prefix="test-process-stubs-")
    atexit.register(shutil.rmtree, directory, True)
    for tool in sorted(_guarded_tools):
        stub = Path(directory) / tool
        stub.write_text(
            "#!/bin/sh\n"
            f"echo 'a test reached the real {tool}: start it through tests/bash_launcher.py "
            "with a stub' >&2\n"
            f"exit {STUB_EXIT_STATUS}\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
    _process_stub_directory = directory
    _refusing_directories.update(_path_forms(directory))
    existing = os.environ.get("PATH")
    os.environ["PATH"] = directory if not existing else directory + os.pathsep + existing
    sys.addaudithook(_audit)
    _installed = True


# -- the hook ---------------------------------------------------------------------------------


def _audit(event: str, args: tuple) -> None:
    if event not in WATCHED_EVENTS or getattr(_state, "depth", 0):
        return
    try:
        message = refusal(event, args)
    # Fail closed: a guard that cannot decide must not wave the start through.
    except Exception as error:  # noqa: BLE001
        message = f"the guard could not decide ({type(error).__name__}: {error})"
    if message is not None:
        raise SubprocessRefused(f"{current_test()}: refusing to start a process: {message}")


def current_test() -> str:
    """The id of the test that is running, as pytest or unittest names it."""

    running = os.environ.get("PYTEST_CURRENT_TEST")
    if running:
        return running.rsplit(" ", 1)[0]
    frame = sys._getframe(1)
    while frame is not None:
        candidate = frame.f_locals.get("self")
        if isinstance(candidate, unittest.TestCase):
            return candidate.id()
        frame = frame.f_back
    return "code outside a test"


def _unpack(event: str, args: tuple) -> tuple[str, list[str], str | None, Mapping | None]:
    """(program, argv, cwd, env) of a start event."""

    if event == "subprocess.Popen":
        program, argv, cwd, env = args
    elif event == "os.system":
        return "/bin/sh", ["/bin/sh", "-c", os.fsdecode(args[0])], None, None
    elif event == "os.spawn":
        _mode, program, argv, env = args
        cwd = None
    else:
        program, argv, env = args
        cwd = None
    words = [os.fsdecode(word) for word in argv]
    return os.fsdecode(program), words, None if cwd is None else os.fsdecode(cwd), env


def refusal(event: str, args: tuple) -> str | None:
    """
    Why the start the event describes is refused, or None when it is allowed.

    Pure apart from reading the file system: it starts nothing, so tests can ask it about shapes
    they must not run.
    """

    program, argv, cwd, env = _unpack(event, args)
    directory = cwd if cwd is not None else os.getcwd()
    search = _search_path(env)
    rest = argv[1:]
    for _ in range(MAX_WRAPPER_DEPTH):
        problem = _check_program(program, search, directory)
        if problem is not None:
            return problem
        inner = _inside_wrapper(program, rest, search)
        if inner is None:
            return None
        program, rest, search = inner
    return None


def _search_path(env: Mapping | None) -> list[str]:
    """The directories a bare program name is looked for in, for a child given `env`."""

    try:
        return [os.fsdecode(entry) for entry in os.get_exec_path(env)]
    except (TypeError, ValueError):
        return [os.defpath]


def _resolve(program: str, search: Sequence[str], cwd: str) -> str | None:
    """The executable file `program` names for a child with this search path, or None."""

    if os.sep in program:
        candidates = [program]
    else:
        candidates = [os.path.join(entry or ".", program) for entry in search]
    for candidate in candidates:
        path = candidate if os.path.isabs(candidate) else os.path.join(cwd, candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return os.path.normpath(path)
    return None


def _check_program(program: str, search: Sequence[str], cwd: str) -> str | None:
    resolved = _resolve(program, search, cwd)
    names = {os.path.basename(program)}
    real = None
    if resolved is not None:
        real = os.path.realpath(resolved)
        names.add(os.path.basename(real))
    if real is not None and real == _python_real_path:
        return _check_python_child(search, cwd)
    guarded = sorted(names & _guarded_tools)
    if guarded:
        if resolved is None or os.path.dirname(resolved) in _launcher_directories:
            return None
        return (
            f"{guarded[0]} is a container or network tool and {program!r} resolves to "
            f"{resolved}, which is not a stub directory tests/bash_launcher.py made. Stub it "
            "and run the step through run_bash"
        )
    if names & SHELL_NAMES:
        return (
            f"{program!r} is a shell, and only tests/bash_launcher.py may start one "
            "(shell=True, os.system and subprocess.getoutput start /bin/sh)"
        )
    if real is not None:
        return _check_script(program, resolved, real)
    return None


def _check_python_child(search: Sequence[str], cwd: str) -> str | None:
    """A child Python runs repository code, so the PATH it gets must hold no real guarded tool."""

    for tool in sorted(_guarded_tools - {"python3"}):
        found = _resolve(tool, search, cwd)
        if found is not None and os.path.dirname(found) not in _refusing_directories:
            return (
                f"a child Python would find the real {tool} at {found}. Give it an env= whose "
                "PATH is an empty directory, or leave env unset so it inherits this process's "
                "PATH, which has refusing stubs first"
            )
    return None


def _check_script(program: str, resolved: str | None, real: str) -> str | None:
    """Refuse a script that is started through its shebang and is a shell or is ours."""

    interpreter = _shebang_interpreter(real)
    if interpreter is None:
        return None
    if interpreter in SHELL_NAMES:
        return f"{program!r} is a script whose shebang starts {interpreter}; run it through run_bash"
    if real.startswith(str(REPO_ROOT) + os.sep):
        return (
            f"{program!r} is a script in this repository, started through its shebang "
            f"({interpreter}); run it through run_bash, or start the interpreter yourself"
        )
    return None


def _shebang_interpreter(path: str) -> str | None:
    """The base name of the interpreter a script's first line names, or None for a non-script."""

    try:
        with open(path, "rb") as handle:
            head = handle.read(256)
    except OSError:
        return None
    if not head.startswith(b"#!"):
        return None
    words = head[2:].split(b"\n", 1)[0].decode("utf-8", "replace").split()
    if not words:
        return ""
    if os.path.basename(words[0]) == "env":
        words = [word for word in words[1:] if not word.startswith("-") and "=" not in word]
        if not words:
            return "env"
    return os.path.basename(words[0])


# -- looking through wrappers -----------------------------------------------------------------


def _inside_wrapper(
    program: str, rest: list[str], search: list[str]
) -> tuple[str, list[str], list[str]] | None:
    """(program, args, search path) of what a wrapper starts, or None if `program` is no wrapper."""

    name = os.path.basename(program)
    if name not in WRAPPER_NAMES:
        return None
    if name == "env":
        return _inside_env(rest, search)
    if name == "timeout":
        words = _after_options(rest, {"-k", "-s", "--kill-after", "--signal"})
        words = words[1:]  # the duration
    elif name == "nice":
        words = _after_options(rest, {"-n", "--adjustment"})
    elif name == "stdbuf":
        words = _after_options(rest, {"-i", "-o", "-e", "--input", "--output", "--error"})
    elif name == "ionice":
        words = _after_options(rest, {"-c", "-n", "-t", "--class", "--classdata", "--ignore"})
    elif name == "sudo":
        words = _after_options(rest, SUDO_VALUE_OPTIONS)
        while words and "=" in words[0] and not words[0].startswith("-"):
            words = words[1:]
    else:  # nohup, setsid
        words = _after_options(rest, set())
    if not words:
        return None
    return words[0], words[1:], search


# sudo options that take the next word as their value.
SUDO_VALUE_OPTIONS = {
    "-C", "-D", "-R", "-T", "-U", "-g", "-h", "-p", "-r", "-t", "-u",
    "--chdir", "--chroot", "--close-from", "--command-timeout", "--group", "--host",
    "--other-user", "--prompt", "--role", "--type", "--user",
}  # fmt: skip


def _after_options(words: list[str], takes_value: set[str]) -> list[str]:
    """`words` without the leading options, and the value of each option in `takes_value`."""

    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            index += 1
            break
        if not word.startswith("-") or word == "-":
            break
        index += 2 if word in takes_value else 1
    return words[index:]


def _inside_env(
    rest: list[str], search: list[str]
) -> tuple[str, list[str], list[str]] | None:
    """What `env [OPTION]... [NAME=VALUE]... [COMMAND [ARG]...]` starts, and its PATH."""

    words = list(rest)
    search = list(search)
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            index += 1
            break
        if word in ("-S", "--split-string") and index + 1 < len(words):
            words[index : index + 2] = shlex.split(words[index + 1])
            continue
        if word.startswith("--split-string="):
            words[index : index + 1] = shlex.split(word.split("=", 1)[1])
            continue
        if word.startswith("-S") and not word.startswith("--") and len(word) > 2:
            words[index : index + 1] = shlex.split(word[2:])
            continue
        if word in ("-u", "--unset", "-C", "--chdir") and index + 1 < len(words):
            if word in ("-u", "--unset") and words[index + 1] == "PATH":
                search = [os.defpath]
            index += 2
            continue
        if word in ("-i", "--ignore-environment"):
            search = [os.defpath]
            index += 1
            continue
        if word.startswith("-"):
            index += 1
            continue
        if "=" in word:
            name, value = word.split("=", 1)
            if name == "PATH":
                search = value.split(os.pathsep)
            index += 1
            continue
        break
    command = words[index:]
    if not command:
        return None
    return command[0], command[1:], search
