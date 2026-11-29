"""
Script: tests/bash_launcher.py
What: The one place in tests/ that starts bash. Runs a step body or a script under bash with a fresh environment, and a PATH made of nothing but a stub directory and a directory of symlinks to plain utilities.
Doing: Starts bash by absolute path with `--norc --noprofile`, closes its stdin, gives it a temporary `HOME` and `TMPDIR`, and builds `PATH` from the caller's stub directory followed by symlinks to the plain utilities the step bodies and stubs use (no `/usr/bin`, no `/bin`). Every container or network tool the step could call gets a stub that prints `unexpected <tool>` and fails, unless the caller supplied its own. Before the step runs, a probe through the same launcher asks bash where each of those tools resolves, and the call is refused unless every one resolves inside the stub directory.
Why: A socket on stdin makes bash load `~/.bashrc`, which can put `/usr/bin` ahead of the stubs, and `/usr/bin` on `PATH` lets any tool with no stub resolve to the real one. Either runs a real `buildah`, `podman`, `skopeo` or `cosign` against a developer's own container storage and registry credentials. #371 closed that for two test files; this closes it for every test that starts bash (#373).
Goal: Make a test that could reach a real tool fail before the step runs, and make it impossible to start bash from a test without the protections.

tests/test_bash_launcher.py holds the launcher to this and fails when a test file starts bash any other way. That scan gives a precise error at lint time and cannot be complete, so the guarantee is the runtime hook in tests/subprocess_guard.py: it refuses every shell the launcher did not start and every real container or network tool in the test process. The launcher marks the one bash it starts with `launcher_call(BASH)`, which no other file may use, and registers its stub directory with it.

The launcher passes nothing else through to `subprocess`: `executable=`, `shell=True` and `preexec_fn` are not parameters. A utility that cannot be found, or no bash on the machine, is an error and never a skipped step.

`PATH` is built here and is not a parameter. A test that needs a real utility beyond PLAIN_TOOLS names it in `tools`; it cannot name a container or network tool, apart from `python3` for tests that run the repository's own Python (a test that stubs `python3` leaves it out and the stub wins).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from tests import subprocess_guard

# Absolute, so no PATH lookup decides which bash starts.
BASH = next((path for path in ("/usr/bin/bash", "/bin/bash") if os.access(path, os.X_OK)), None)

# `--norc` and `--noprofile` keep bash from reading startup files, which can rewrite PATH.
BASH_FLAGS = ("--norc", "--noprofile")

# Where the symlinked utilities are looked up. The result of the lookup is only ever linked into
# a directory of our own; this is never on the PATH a step sees.
HOST_TOOL_PATH = "/usr/bin:/bin"

# The plain utilities the step bodies and the stubs use. None of them talks to a network or a
# container runtime. A test that needs another one names it in `tools`.
PLAIN_TOOLS = (
    "awk",
    "base64",
    "basename",
    "cat",
    "chmod",
    "chown",
    "cp",
    "cut",
    "date",
    "df",
    "dirname",
    "grep",
    "head",
    "id",
    "ln",
    "ls",
    "mkdir",
    "mktemp",
    "mv",
    "paste",
    "rm",
    "sed",
    "sleep",
    "sort",
    "stat",
    "tail",
    "tee",
    "touch",
    "tr",
    "uname",
    "uniq",
    "wc",
)

# The real programs the PreToolUse gate (.claude/hooks/gate-git-diff.sh) and the tests that feed
# it need: the script starts with `#!/usr/bin/env bash`, asks git which names are commits, reads
# its payload with jq, resolves paths with realpath and bounds itself with timeout.
GATE_TOOLS = ("bash", "env", "git", "jq", "realpath", "timeout")

# Locale variables the gate's time budget depends on (it is slower under a UTF-8 locale). The
# launcher starts from an empty environment, so a test that runs the gate copies them over.
LOCALE_VARS = ("LANG", "LC_ALL", "LC_CTYPE")

# Every tool that would build, push, sign, pull, escalate or fetch from the network. Each one
# resolves to a stub in the stub directory, never to a real binary. `python3` is on the list
# because tests stub it (a real one could run `ci_tools/sign_image.py`, which runs `cosign
# sign`); a test that runs the repository's own Python names it in `tools`.
GUARDED_TOOLS = (
    "bootc",
    "buildah",
    "cosign",
    "curl",
    "docker",
    "gh",
    "oras",
    "podman",
    "python3",
    "rpm-ostree",
    "skopeo",
    "sudo",
)

# The only guarded tool a test may ask to run for real.
MAY_BE_REAL = frozenset({"python3"})

# What a guarded tool prints, and exits with, when a test did not expect the step to call it.
UNEXPECTED_STATUS = 97


class LauncherRefusal(AssertionError):
    """A guarded tool does not resolve inside the stub directory, so the step must not run."""


def unexpected_stub(tool: str) -> str:
    """The stub for a guarded tool the step is not expected to call."""

    return f"#!/bin/sh\necho 'unexpected {tool}' >&2\nexit {UNEXPECTED_STATUS}\n"


def write_stub(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _link_tools(directory: Path, names: Iterable[str]) -> None:
    for name in names:
        link = directory / name
        if link.is_symlink() or link.exists():
            continue
        found = shutil.which(name, path=HOST_TOOL_PATH)
        if not found:
            raise LauncherRefusal(f"{name} is not in {HOST_TOOL_PATH}, and the step needs it")
        link.symlink_to(found)


def refuse_unless_stubbed(
    stub_directory: Path,
    environment: Mapping[str, str],
    cwd: Path,
    *,
    real: Sequence[str] = (),
) -> None:
    """
    Raise LauncherRefusal unless every guarded tool resolves inside `stub_directory`.

    The question is put to bash itself, started the way the step will be and given the
    environment the step will get, so a startup file or a PATH that hides the stubs shows up
    here and not as a real tool running.
    """

    names = [tool for tool in GUARDED_TOOLS if tool not in real]
    with subprocess_guard.launcher_call(BASH):
        probe = subprocess.run(
            [
                BASH,
                *BASH_FLAGS,
                "-c",
                'for tool in "$@"; do command -v "${tool}" || echo "not found: ${tool}"; done',
                "probe",
                *names,
            ],
            env=dict(environment),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    expected = [f"{stub_directory}/{tool}" for tool in names]
    resolved = probe.stdout.splitlines()
    if probe.returncode != 0 or resolved != expected:
        offenders = [
            f"{tool} -> {found}"
            for tool, found in zip(names, resolved, strict=False)
            if found != f"{stub_directory}/{tool}"
        ]
        raise LauncherRefusal(
            "refusing to run: a container or network tool does not resolve inside the stub "
            f"directory {stub_directory}: {offenders or resolved or probe.stderr!r}"
        )


def run_bash(
    args: Sequence[str],
    *,
    stubs: Mapping[str, str] | None = None,
    stub_dir: Path | None = None,
    tools: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    inherit: Sequence[str] = (),
    options: Sequence[str] = (),
    cwd: Path | str | None = None,
    timeout: float = 60,
    input: str | bytes | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """
    Run bash with `args` and return the finished process.

    `args` is what follows bash's own options: `["-c", body]` or `[script_path, argument...]`.
    `options` are extra single-letter bash options placed before it, such as `("-e",)`.

    `stubs` maps a tool name to the text of its stub, written into `stub_dir` (a fresh directory
    when none is given). A guarded tool with no stub there gets one that prints `unexpected
    <tool>` and fails. `tools` names real utilities to add to PLAIN_TOOLS. `env` adds variables
    to the fresh environment (it may replace `HOME` and `TMPDIR`, never `PATH`); `inherit`
    copies the named variables, such as the locale, from the test process.

    Nothing else reaches `subprocess.run`. Output is captured (as text unless `text` is false)
    and a non-zero status does not raise. `stdin` is closed, or carries `input` when the caller
    gives some. With no `cwd` the step starts in its temporary `HOME`.
    """

    if BASH is None:
        raise LauncherRefusal("bash is not installed; this test cannot start a shell")
    environment_extra = dict(env or {})
    if "PATH" in environment_extra:
        raise ValueError("PATH is built by the launcher; name real utilities in `tools`")
    refused = sorted(set(tools) & set(GUARDED_TOOLS) - MAY_BE_REAL)
    if refused:
        raise ValueError(f"a test cannot run {', '.join(refused)} for real; stub it instead")

    real = tuple(tools)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch_name:
        scratch = Path(scratch_name)
        home = scratch / "home"
        temporary = scratch / "tmp"
        tool_directory = scratch / "tools"
        for directory in (home, temporary, tool_directory):
            directory.mkdir()
        stub_directory = Path(stub_dir) if stub_dir is not None else scratch / "stubs"
        stub_directory.mkdir(exist_ok=True)

        for name, stub_text in (stubs or {}).items():
            write_stub(stub_directory, name, stub_text)
        for tool in GUARDED_TOOLS:
            if tool in real:
                continue
            if not (stub_directory / tool).exists():
                write_stub(stub_directory, tool, unexpected_stub(tool))
        _link_tools(tool_directory, (*PLAIN_TOOLS, *real))

        environment = {
            "PATH": f"{stub_directory}:{tool_directory}",
            "HOME": str(home),
            "TMPDIR": str(temporary),
        }
        for name in inherit:
            if name in os.environ:
                environment[name] = os.environ[name]
        environment.update(environment_extra)

        working_directory = Path(cwd) if cwd is not None else home
        stdin = {"stdin": subprocess.DEVNULL} if input is None else {"input": input}
        # The runtime guard (tests/subprocess_guard.py) refuses any shell that is not the BASH
        # marked here, so the probe and the step are the only places bash starts, and only
        # guarded tools inside this stub directory may run.
        with subprocess_guard.launcher_stub_directory(stub_directory):
            refuse_unless_stubbed(stub_directory, environment, working_directory, real=real)
            with subprocess_guard.launcher_call(BASH):
                return subprocess.run(
                    [BASH, *BASH_FLAGS, *options, *args],
                    capture_output=True,
                    text=text,
                    check=False,
                    env=environment,
                    cwd=working_directory,
                    timeout=timeout,
                    **stdin,
                )
