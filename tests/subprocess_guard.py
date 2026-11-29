"""
Script: tests/subprocess_guard.py
What: A runtime backstop that stops any test in the process from starting a real container or network tool, a shell, or a repository script, whatever the test code looks like.
Doing: Installs a `sys.addaudithook` hook that looks at every `subprocess.Popen`, `os.system`, `os.exec*`, `os.posix_spawn*` and `os.spawn*` event before anything runs, works out the program that would actually start (`executable=` if given, else `argv[0]`, looking through `env`, `timeout`, `nice`, `stdbuf`, `nohup`, `sudo`, `ionice` and `setsid`, and resolving a bare name against the PATH and working directory the child would get), and raises `SubprocessRefused` unless the start is allowed. It also puts a directory of refusing stubs for every guarded tool first on the test process's own PATH.
Why: The static scan in tests/test_bash_launcher.py reads test source for ways of starting a shell, and every review of it found another gap (a renamed import, a plain string as argv, `executable=`, `timeout bash`). It also cannot see `ci_tools` code that a test forgot to mock, which would run a real `buildah`, `podman` or `skopeo` with the host PATH. Both end the same way: a unit test acting on a developer's own container storage and registry credentials.
Goal: Make "a test reached a real tool" impossible whatever the test looks like, under `pytest`, `python3 tests/run_tests.py` and `python3 -I -m unittest discover -s tests`, and make the refusal name the test that tried.

Where it is installed, because the hook has to be in place before any test module is imported:

  * pytest, which is how CI runs the suite (and how tests/run_tests.py runs it): tests/conftest.py.
    tests/run_tests.py refuses `--noconftest`, which would skip that file.
  * `python3 -m unittest discover -s tests`, with or without `-I`: tests/_guard/__init__.py.
    `unittest discover` imports packages in sorted order and `_guard` sorts before every other
    entry, so it is the first thing imported.
  * Anything that imports the `tests/e2e/` package: tests/e2e/__init__.py.

Each of those loads this file under the one name `tests.subprocess_guard`, so every importer
shares one hook and one set of state. tests/test_00_subprocess_guard.py records, when it is
imported, whether the hook was already there, and fails if it was not.

What the hook allows, and what it refuses:

  * A guarded tool (`GUARDED_TOOLS` in tests/bash_launcher.py) is refused unless the file it
    resolves to, through symlinks, is inside a stub directory the launcher registered with
    `launcher_stub_directory()`. An absolute path to the real tool, a symlink to it under another
    name or inside a stub directory, and a bare name that finds it on PATH are all refused. A
    guarded tool that resolves to nothing is refused too: the child may find it where the hook did
    not look, and "not installed here" is not a reason to let a test call it.
  * A shell (`bash`, `sh`, `dash`, `zsh` and the like) is refused. `shell=True`, `os.system` and
    `subprocess.getoutput` start `/bin/sh`, so they are refused too. The one exception is the bash
    tests/bash_launcher.py starts: it marks its call with `launcher_call(BASH)`, and while the mark
    is set only that file may start as a shell. The mark changes nothing else.
  * A program that starts another program in a way the hook does not read (`xargs`, `flock`,
    `unshare`, `busybox`, the privilege tools, the toolbox escapes such as `host-spawn`, and the
    rest of `OPAQUE_STARTERS`) is refused.
  * A wrapper given an option the hook cannot read is refused, and so is a chain of wrappers
    deeper than `MAX_WRAPPER_DEPTH`.
  * A script with a shebang that sits in this repository, or whose shebang names a shell, is
    refused, so a repository script cannot be started by its path.
  * `sys.executable` is allowed only when no real guarded tool is on the PATH the child would get.
    A child Python can run `ci_tools` code, which calls `podman` by bare name.

The error is a BaseException, not an Exception, on purpose. Code under test that wraps a process
start in `except Exception` would otherwise turn the refusal into an ordinary "the command failed"
and let the test carry on.

What it does not cover: a process started without Python's own start functions (a C extension
that calls `fork` and `exec` itself); a child Python, which runs without the hook (only the PATH it
gets is checked); and a program that is not guarded and not a shell (`git`, `jq`, `node`).
In-process library calls need no cover: none of the guarded tools runs in-process.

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
# `pty.spawn` and asyncio's subprocess functions all end in one of these. On Linux `os.spawn*`
# forks and then raises `os.exec` in the child, so the refusal ends the child (exit 127).
WATCHED_EVENTS = frozenset(
    {"subprocess.Popen", "os.exec", "os.posix_spawn", "os.spawn", "os.system"}
)

# Programs that read a script or a command line. Starting one is the launcher's job.
SHELL_NAMES = frozenset({"ash", "bash", "csh", "dash", "fish", "ksh", "sh", "tcsh", "zsh"})

# Programs that start another program from their arguments, and whose options the hook reads.
# Each is looked through to the program it starts, so `timeout 5 bash` is judged as `bash`.
WRAPPER_NAMES = frozenset(
    {"env", "ionice", "nice", "nohup", "setsid", "stdbuf", "sudo", "timeout"}
)

# Programs that start another program in a way the hook does not read: from standard input or a
# file, under another user, in another namespace, or on the host outside a toolbox. Each is
# refused outright, whatever follows it.
OPAQUE_STARTERS = frozenset(
    {
        "busybox", "chroot", "chrt", "distrobox", "distrobox-enter", "distrobox-host-exec",
        "doas", "flatpak-spawn", "flock", "host-spawn", "nsenter", "pkexec", "run0", "runuser",
        "script", "setpriv", "su", "systemd-run", "taskset", "toolbox", "unshare", "xargs",
    }
)  # fmt: skip

# How far a chain of wrappers is followed before the hook refuses. `env nice timeout 5 sudo bash`
# is four deep.
MAX_WRAPPER_DEPTH = 8

# What a refusing stub on the test process's own PATH exits with. The same number the launcher's
# stubs use, so a log reads the same either way.
STUB_EXIT_STATUS = 97


class SubprocessRefused(BaseException):
    """A test started, or tried to start, a process the guard does not allow."""


class _Unreadable(Exception):
    """A wrapper was given an option the hook cannot read."""


_state = threading.local()
_launcher_directories: set[str] = set()
_refusing_directories: set[str] = set()
_guarded_tools: frozenset[str] = frozenset()
_python_real_path = os.path.realpath(sys.executable) if sys.executable else ""
_installed = False
_process_stub_directory = ""


# -- what the launcher tells the hook -------------------------------------------------------


@contextlib.contextmanager
def launcher_call(shell_path: str | os.PathLike[str]) -> Iterator[None]:
    """
    Mark the calling thread as inside tests/bash_launcher.py's call that starts bash.

    Only the file `shell_path` resolves to may start as a shell while the mark is set. Every other
    check still applies. Only tests/bash_launcher.py may use this; tests/test_bash_launcher.py
    fails on any other file that names it.
    """

    previous = getattr(_state, "shell", None)
    _state.shell = os.path.realpath(shell_path)
    try:
        yield
    finally:
        _state.shell = previous


@contextlib.contextmanager
def launcher_stub_directory(path: str | os.PathLike[str]) -> Iterator[None]:
    """Register `path` as a stub directory the launcher made, for the length of the block."""

    real = os.path.realpath(path)
    _launcher_directories.add(real)
    _refusing_directories.add(real)
    try:
        yield
    finally:
        _launcher_directories.discard(real)
        _refusing_directories.discard(real)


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
    directory = os.path.realpath(tempfile.mkdtemp(prefix="test-process-stubs-"))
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
    _refusing_directories.add(directory)
    existing = os.environ.get("PATH")
    os.environ["PATH"] = directory if not existing else directory + os.pathsep + existing
    sys.addaudithook(_audit)
    _installed = True


# -- the hook ---------------------------------------------------------------------------------


def _audit(event: str, args: tuple) -> None:
    if event not in WATCHED_EVENTS:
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
    if isinstance(argv, (str, bytes, os.PathLike)):
        argv = [argv]
    words = [os.fsdecode(word) for word in argv]
    return os.fsdecode(program), words, None if cwd is None else os.fsdecode(cwd), env


def _environment(env: Mapping | None) -> dict[str, str]:
    """The environment the child gets: `env` when given, else this process's own."""

    source = os.environ if env is None else env
    return {os.fsdecode(name): os.fsdecode(value) for name, value in source.items()}


def refusal(event: str, args: tuple) -> str | None:
    """
    Why the start the event describes is refused, or None when it is allowed.

    Pure apart from reading the file system: it starts nothing, so tests can ask it about shapes
    they must not run.
    """

    program, argv, cwd, env = _unpack(event, args)
    directory = cwd if cwd is not None else os.getcwd()
    environment = _environment(env)
    rest = argv[1:]
    for _ in range(MAX_WRAPPER_DEPTH):
        search = _search_path(environment)
        problem = _check_program(program, search, directory)
        if problem is not None:
            return problem
        try:
            inner = _inside_wrapper(program, rest, environment, directory, search)
        except _Unreadable as error:
            return (
                f"{os.path.basename(program)} was given {error}, an option the guard cannot read, "
                "so it cannot tell which program would start"
            )
        if inner is None:
            return None
        program, rest, environment, directory = inner
    return (
        f"more than {MAX_WRAPPER_DEPTH} wrappers deep and {program!r} is still a wrapper; "
        "refusing rather than not looking at what it starts"
    )


def _search_path(environment: Mapping[str, str]) -> list[str]:
    """The directories a bare program name is looked for in, for a child given `environment`."""

    try:
        return [os.fsdecode(entry) for entry in os.get_exec_path(dict(environment))]
    except (TypeError, ValueError):
        return os.defpath.split(os.pathsep)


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


def _names(program: str, real: str | None) -> set[str]:
    """The names a program goes by: the one it was started as, and its resolved file's."""

    names = {os.path.basename(program)}
    if real is not None:
        names.add(os.path.basename(real))
    return names


def _check_program(program: str, search: Sequence[str], cwd: str) -> str | None:
    resolved = _resolve(program, search, cwd)
    real = os.path.realpath(resolved) if resolved is not None else None
    names = _names(program, real)
    if real is not None and real == _python_real_path:
        return _check_python_child(search, cwd)
    guarded = sorted(names & _guarded_tools)
    if guarded:
        if real is not None and os.path.dirname(real) in _launcher_directories:
            return None
        where = f"resolves to {real}" if real is not None else "resolves to nothing"
        return (
            f"{guarded[0]} is a container or network tool and {program!r} {where}, which is not "
            "inside a stub directory tests/bash_launcher.py made. Stub it and run the step "
            "through run_bash"
        )
    opaque = sorted(names & OPAQUE_STARTERS)
    if opaque:
        return (
            f"{program!r} is {opaque[0]}, which starts another program in a way the guard does "
            "not read; run the step through run_bash"
        )
    if names & SHELL_NAMES:
        launcher_shell = getattr(_state, "shell", None)
        if launcher_shell is not None and real == launcher_shell:
            return None
        return (
            f"{program!r} is a shell, and only tests/bash_launcher.py may start one "
            "(shell=True, os.system and subprocess.getoutput start /bin/sh)"
        )
    if real is not None:
        return _check_script(program, real)
    return None


def _check_python_child(search: Sequence[str], cwd: str) -> str | None:
    """A child Python runs repository code, so the PATH it gets must hold no real guarded tool."""

    for tool in sorted(_guarded_tools - {"python3"}):
        found = _resolve(tool, search, cwd)
        if found is None:
            continue
        if os.path.dirname(os.path.realpath(found)) not in _refusing_directories:
            return (
                f"a child Python would find the real {tool} at {found}. Give it an env= whose "
                "PATH is an empty directory, or leave env unset so it inherits this process's "
                "PATH, which has refusing stubs first"
            )
    return None


def _check_script(program: str, real: str) -> str | None:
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

# Per wrapper: (options that take a value, options that take none, long options whose value is
# optional and attached with `=`). An option not listed here cannot be read, so the hook refuses
# rather than guess which word is the program.
_OPTIONS: dict[str, tuple[frozenset[str], frozenset[str], frozenset[str]]] = {
    "env": (
        frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
        frozenset(
            {"-i", "--ignore-environment", "-0", "--null", "-v", "--debug",
             "--list-signal-handling"}
        ),
        frozenset({"--default-signal", "--ignore-signal", "--block-signal"}),
    ),
    "timeout": (
        frozenset({"-s", "--signal", "-k", "--kill-after"}),
        frozenset({"--foreground", "--preserve-status", "-v", "--verbose"}),
        frozenset(),
    ),
    "nice": (frozenset({"-n", "--adjustment"}), frozenset(), frozenset()),
    "stdbuf": (
        frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
        frozenset(),
        frozenset(),
    ),
    "nohup": (frozenset(), frozenset(), frozenset()),
    "setsid": (
        frozenset(),
        frozenset({"-c", "--ctty", "-f", "--fork", "-w", "--wait"}),
        frozenset(),
    ),
    "ionice": (
        frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid",
                   "-u", "--uid"}),
        frozenset({"-t", "--ignore"}),
        frozenset(),
    ),
    "sudo": (
        frozenset({"-C", "-D", "-R", "-T", "-U", "-g", "-h", "-p", "-r", "-t", "-u",
                   "--chdir", "--chroot", "--close-from", "--command-timeout", "--group",
                   "--host", "--other-user", "--prompt", "--role", "--type", "--user"}),
        frozenset({"-A", "-B", "-E", "-H", "-K", "-N", "-P", "-S", "-b", "-e", "-i", "-k",
                   "-l", "-n", "-s", "-V", "-v", "--askpass", "--bell", "--background",
                   "--edit", "--help", "--list", "--login", "--no-update", "--non-interactive",
                   "--preserve-groups", "--remove-timestamp", "--reset-timestamp",
                   "--set-home", "--shell", "--stdin", "--validate", "--version"}),
        frozenset({"--preserve-env"}),
    ),
}  # fmt: skip


def _read_options(wrapper: str, words: list[str]) -> tuple[int, list[tuple[str, str]], list[str]]:
    """
    Where a wrapper's own options end, the (option, value) pairs it took, and the words.

    The words come back because `env -S STRING` splits STRING into more of them.
    """

    valued, plain, optional = _OPTIONS[wrapper]
    words = list(words)
    taken: list[tuple[str, str]] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            return index + 1, taken, words
        if wrapper == "env" and word == "-":
            taken.append(("-i", ""))
            index += 1
            continue
        if not word.startswith("-") or word == "-":
            break
        if wrapper == "nice" and word[1:].isdigit():
            index += 1
            continue
        if word.startswith("--"):
            option, equals, value = word.partition("=")
            if option in valued:
                if not equals:
                    if index + 1 >= len(words):
                        raise _Unreadable(f"{word} with no value")
                    value = words[index + 1]
                    index += 1
            elif option in optional or (option in plain and not equals):
                pass
            else:
                raise _Unreadable(word)
            index += 1
        else:
            option = ""
            value = ""
            for position, letter in enumerate(word[1:], start=1):
                flag = f"-{letter}"
                if flag in plain:
                    taken.append((flag, ""))
                    continue
                if flag not in valued:
                    raise _Unreadable(word)
                option = flag
                value = word[position + 1 :]
                if not value:
                    if index + 1 >= len(words):
                        raise _Unreadable(f"{word} with no value")
                    value = words[index + 1]
                    index += 1
                break
            index += 1
            if not option:
                continue
        if wrapper == "env" and option in ("-S", "--split-string"):
            words[index:index] = shlex.split(value)
            continue
        taken.append((option, value))
    return index, taken, words


def _inside_wrapper(
    program: str,
    rest: list[str],
    environment: dict[str, str],
    directory: str,
    search: Sequence[str],
) -> tuple[str, list[str], dict[str, str], str] | None:
    """
    (program, args, environment, working directory) of what a wrapper starts.

    None if `program` is no wrapper, or a wrapper with nothing to start.
    """

    resolved = _resolve(program, search, directory)
    real = os.path.realpath(resolved) if resolved is not None else None
    wrappers = sorted(_names(program, real) & WRAPPER_NAMES)
    if not wrappers:
        return None
    name = wrappers[0]
    index, taken, words = _read_options(name, rest)
    environment = dict(environment)
    if name == "env":
        if any(option in ("-i", "--ignore-environment") for option, _ in taken):
            environment = {}
        for option, value in taken:
            if option in ("-u", "--unset"):
                environment.pop(value, None)
            elif option in ("-C", "--chdir"):
                directory = os.path.join(directory, value)
        while index < len(words) and "=" in words[index]:
            variable, _, value = words[index].partition("=")
            environment[variable] = value
            index += 1
    elif name == "timeout":
        index += 1  # the duration
    elif name == "sudo":
        for option, value in taken:
            if option in ("-D", "--chdir"):
                directory = os.path.join(directory, value)
        while index < len(words) and "=" in words[index]:
            variable, _, value = words[index].partition("=")
            environment[variable] = value
            index += 1
    command = words[index:]
    if not command:
        return None
    return command[0], command[1:], environment, directory
