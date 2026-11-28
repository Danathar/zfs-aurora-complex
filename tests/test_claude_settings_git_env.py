"""
Script: tests/test_claude_settings_git_env.py
What: Checks the `env` block in `.claude/settings.json` and that it stops a committed bare repository from running a program.
Doing: Plants a bare repository as ordinary files in a clone, runs the pre-approved `git show` and `git log -p` inside it with and without the settings `env`, and asserts the program runs only without it.
Why: `.claude/settings.json` allows `git log` and `git show` with no prompt, and a branch can carry a bare repository whose config names a diff program; the guard hook never sees that config.
Goal: Make a removed or edited `env` block fail here, rather than the first time a hostile branch is checked out and its history is read.

Git treats a directory holding `HEAD`, `objects/` and `refs/` as a bare repository
wherever it sits. A branch can commit one as ordinary files (`evil/HEAD`,
`evil/config`, `evil/info/attributes`, ...). When the working directory is inside it
(`git -C evil show`, or `cd evil` and then `git show`), git uses it instead of the
checkout's `.git/`, and its `info/attributes` (`* diff=x`) plus config
(`diff.x.textconv`) name a program git runs to render the diff. The `env` block sets
`safe.bareRepository=explicit` for every command an agent runs, so git refuses such a
directory unless it is named with `--git-dir` (or `--bare`, which is `--git-dir=.`).
Those named spellings are refused by `.claude/hooks/gate-git-diff.sh` instead, which
the last test below checks against the same planted repository. The checkout's own
`.git/` is not bare and is unaffected.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.bash_launcher import BASH, GATE_TOOLS, LOCALE_VARS, run_bash

REPO_ROOT = Path(__file__).resolve().parent.parent
SETTINGS = REPO_ROOT / ".claude" / "settings.json"
GATE = REPO_ROOT / ".claude" / "hooks" / "gate-git-diff.sh"
JQ = shutil.which("jq")

EXPECTED_ENV = {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.bareRepository",
    "GIT_CONFIG_VALUE_0": "explicit",
}


def _base_env(home: Path) -> dict[str, str]:
    """A clean git environment: no user or system config, no inherited GIT_* overrides."""
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }


def _without_path(env: dict[str, str]) -> dict[str, str]:
    """`env` for a bash run: the launcher builds PATH itself, so the host's is left out."""
    return {name: value for name, value in env.items() if name != "PATH"}


def _git(
    cwd: Path, env: dict[str, str], *args: str, input: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=False, input=input
    )


def _git_ok(cwd: Path, env: dict[str, str], *args: str) -> None:
    result = _git(cwd, env, *args)
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")


class SettingsEnvTests(unittest.TestCase):
    """The `env` block exists, is exactly what the protection needs, and works."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.settings_env = json.loads(SETTINGS.read_text(encoding="utf-8")).get("env", {})

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="bare-repo-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.marker = self.dir / "ran"
        self.victim = self._planted_clone()

    def _planted_clone(self) -> Path:
        """A clone whose tree carries a committed bare repository `evil/` with a textconv."""
        env = _base_env(self.dir)
        ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
        src = self.dir / "src"
        evil = src / "evil"
        _git_ok(self.dir, env, "init", "-q", str(src))
        _git_ok(src, env, "init", "-q", "--bare", "--initial-branch=main", "evil")
        # Give the bare repository one commit so `git show` and `git log -p` have a diff
        # to render (plumbing only, so no work tree is needed), then name the program
        # that renders it.
        blob = _git(evil, env, "hash-object", "-w", "--stdin", input="hello\n").stdout.strip()
        tree = _git(evil, env, "mktree", input=f"100644 blob {blob}\tf.txt\n").stdout.strip()
        commit = _git(evil, env, *ident, "commit-tree", tree, "-m", "planted").stdout.strip()
        _git_ok(evil, env, "update-ref", "refs/heads/main", commit)
        (evil / "info").mkdir(exist_ok=True)
        (evil / "info" / "attributes").write_text("* diff=x\n", encoding="utf-8")
        _git_ok(
            evil,
            env,
            "config",
            "diff.x.textconv",
            f"touch '{self.marker}'; cat",
        )
        _git_ok(src, env, "add", "evil")
        _git_ok(src, env, *ident, "commit", "-qm", "x")
        _git_ok(self.dir, env, "clone", "-q", str(src), "victim")
        return self.dir / "victim"

    def test_settings_set_safe_bare_repository_explicit_through_git_config_env(self) -> None:
        self.assertEqual(self.settings_env, EXPECTED_ENV)

    def test_planted_program_runs_without_the_setting(self) -> None:
        # Guard the guard: if this does not run, the refusal checks below prove nothing.
        for cwd, args in self._routes():
            with self.subTest(cwd=cwd.name, args=args):
                self.marker.unlink(missing_ok=True)
                _git(cwd, _base_env(self.dir), *args)
                self.assertTrue(
                    self.marker.exists(),
                    f"git {' '.join(args)} did not run the planted textconv program",
                )

    def test_planted_program_is_refused_with_the_setting(self) -> None:
        agent_env = {**_base_env(self.dir), **self.settings_env}
        for cwd, args in self._routes():
            with self.subTest(cwd=cwd.name, args=args):
                self.marker.unlink(missing_ok=True)
                result = _git(cwd, agent_env, *args)
                self.assertNotEqual(result.returncode, 0, "git should refuse the bare repository")
                self.assertIn("safe.bareRepository", result.stderr)
                self.assertFalse(self.marker.exists(), "the planted program ran")

    def test_checkouts_own_repository_still_works_with_the_setting(self) -> None:
        agent_env = {**_base_env(self.dir), **self.settings_env}
        self.assertEqual(_git(self.victim, agent_env, "status", "--short").returncode, 0)
        log = _git(self.victim, agent_env, "log", "-1", "--format=%s")
        self.assertEqual(log.returncode, 0)
        self.assertEqual(log.stdout.strip(), "x")

    @unittest.skipUnless(BASH and JQ, "the gate is a bash script written in terms of jq")
    def test_explicit_spellings_the_setting_allows_are_refused_by_the_gate(self) -> None:
        # `--git-dir=evil` and `--bare` name the directory, which is what
        # safe.bareRepository=explicit allows, so the planted program still
        # runs with the settings env applied. The guard hook is what stops
        # these spellings; prove both halves so neither assertion is vacuous.
        agent_env = {**_base_env(self.dir), **self.settings_env}
        evil = self.victim / "evil"
        for cwd, args in (
            (self.victim, ["--git-dir=evil", "log", "-p", "-1"]),
            (self.victim, ["--git-dir", "evil", "show"]),
            (evil, ["--bare", "log", "-p", "-1"]),
        ):
            with self.subTest(cwd=cwd.name, args=args):
                self.marker.unlink(missing_ok=True)
                _git(cwd, agent_env, *args)
                self.assertTrue(
                    self.marker.exists(),
                    f"git {' '.join(args)} did not reach the planted program with the setting",
                )
                command = "git " + " ".join(args)
                gate = run_bash(
                    [str(GATE)],
                    input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
                    cwd=REPO_ROOT,
                    env={"CLAUDE_PROJECT_DIR": str(REPO_ROOT)},
                    tools=GATE_TOOLS,
                    inherit=LOCALE_VARS,
                )
                self.assertEqual(
                    gate.returncode, 2, f"{command!r} passed the gate: {gate.stderr!r}"
                )
                self.assertIn("git global option", gate.stderr)

    @unittest.skipUnless(BASH and JQ, "the gate is a bash script written in terms of jq")
    def test_removing_the_setting_is_refused_by_the_gate(self) -> None:
        # The protection lives in the environment, so a command that takes the
        # variables away (or zeroes the count) before the pre-approved
        # `git log -p` undoes it. Prove each spelling reaches the planted
        # program with the settings env exported, and that the gate refuses it.
        agent_env = {**_base_env(self.dir), **self.settings_env}
        evil = self.victim / "evil"
        for command in (
            "unset GIT_CONFIG_COUNT; git log -p -1",
            "export -n GIT_CONFIG_COUNT; git log -p -1",
            "declare +x GIT_CONFIG_COUNT; git log -p -1",
            "env -u GIT_CONFIG_COUNT git log -p -1",
            "env -i git log -p -1",
            "exec -c git log -p -1",
            "GIT_CONFIG_COUNT=0; git log -p -1",
            "printf -v GIT_CONFIG_COUNT 0; git log -p -1",
            "read GIT_CONFIG_COUNT <<< 0; git log -p -1",
            "mapfile GIT_CONFIG_COUNT < /dev/null; git log -p -1",
            "readarray -t GIT_CONFIG_COUNT <<< 0; git log -p -1",
            "let GIT_CONFIG_COUNT=0; git log -p -1",
            "for GIT_CONFIG_COUNT in 0; do git log -p -1; done",
            "select GIT_CONFIG_COUNT in 0; do break; done <<< 1; git log -p -1",
            "(( GIT_CONFIG_COUNT = 0 )); git log -p -1",
        ):
            with self.subTest(command=command):
                self.marker.unlink(missing_ok=True)
                run_bash(
                    ["-c", command],
                    cwd=evil,
                    env=_without_path(agent_env),
                    tools=("git", "env"),
                )
                self.assertTrue(
                    self.marker.exists(),
                    f"{command!r} did not reach the planted program with the setting",
                )
                gate = run_bash(
                    [str(GATE)],
                    input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
                    cwd=REPO_ROOT,
                    env={"CLAUDE_PROJECT_DIR": str(REPO_ROOT)},
                    tools=GATE_TOOLS,
                    inherit=LOCALE_VARS,
                )
                self.assertEqual(
                    gate.returncode, 2, f"{command!r} passed the gate: {gate.stderr!r}"
                )
                self.assertIn("settings environment", gate.stderr)

    def _routes(self) -> list[tuple[Path, list[str]]]:
        """The pre-approved commands that reach the planted repository, and where from."""
        evil = self.victim / "evil"
        return [
            (self.victim, ["-C", "evil", "show"]),
            (self.victim, ["-C", "evil", "log", "-p", "-1"]),
            (evil, ["show"]),
            (evil, ["log", "-p", "-1"]),
        ]


if __name__ == "__main__":
    unittest.main()
