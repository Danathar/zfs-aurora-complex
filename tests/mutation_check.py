"""
Script: tests/mutation_check.py
What: Mutation-tests the lines a change touches in the measured modules, the git guard hook and the workflow and action YAML, and reports the survivors.
Doing: Runs cosmic-ray over only the changed lines of each changed module, runs only the test files that import that module, does the same for the changed lines of .claude/hooks/gate-git-diff.sh with a few bash operators of its own and for the changed `${{ }}` wiring lines of .github/workflows/ and .github/actions/ with two YAML operators, and prints a Markdown report of every surviving mutant .mutation-survivors.json has not accepted.
Why: Line coverage says a rule ran; it does not say a test would notice the rule breaking. Run by hand against #210, 27 of the 62 mutants on its changed lines survived the tests (#243).
Goal: Report, on the pull request that adds it, a change whose tests would not notice it breaking.

A mutant is a copy of a module with one small deliberate break: a comparison
flipped, a constant changed, a loop that never iterates. When the tests still
pass against it, the rule it broke is unprotected. This is a copy of
the sister project zfs-kinoite-complex's tests/mutation_check.py, itself a port
of atomic-image-builder's, with the same operator filter, ledger shape and
report, so the repositories read the same output. Two things differ from
atomic-image-builder's:

  * The modules it mutates are the ones test.yml measures for coverage (see
    MEASURED), not a hand-kept table.
  * The test files run against a module are derived rather than listed: every
    tests/**/test_*.py that imports it, or, for a script outside a package,
    loads it by file name with spec_from_file_location. Run under pytest,
    because tests import one another as `tests.<module>`. A test that only
    reaches a module through another one, or through a subprocess (tests/e2e/),
    is not run, so a mutant only such a test kills is reported as a survivor.

Before mutating a module it runs that module's test files once against the
unmodified code. A test that already fails there would kill every mutant, and
the report would read as clean, so a failing baseline stops the run instead.

The git guard hook, .claude/hooks/gate-git-diff.sh, is bash, which cosmic-ray
cannot read, so its changed lines get a small fixed set of bash mutants
instead (see bash_mutants): drop one alternative from a `case` pattern, delete
a `case` arm of one alternative written on one line, turn a `refuse` call into
`:`, swap `-eq`/`-ne` and `==`/`!=`, flip a `x=1` or `x=0` assignment, and drop
one `|` branch from a regular expression assigned to a name ending in `_re`
(the sister's #783). Only a pattern written as one quoted literal is read: one
built from several quoted pieces or with a `$` expansion, and one written
straight into `[[ ... =~ ... ]]`, have no such mutant. Each runs against HOOK_TESTS, the test files that run the
hook. Their survivors go in the same report and the same ledger
(Danathar/akmods#192 for the ruling, #329 here).

A workflow under .github/workflows/ or a composite action under
.github/actions/ passes values between steps, jobs and actions in one-line
`${{ }}` hand-offs that no unit test executes. Each changed line of the form
`<key>: ${{ <expr> }}` inside a `with:`, `env:` or `outputs:` block, or an
output's `value: ${{ <expr> }}`, gets two mutants (see yaml_mutants): the line
deleted, and its value replaced with "". Each runs against the test files
whose text names the YAML file's repository path, for a workflow its directory
and its file name apart, or for an action its directory (see names_target). A changed wiring line in a file no test names is
reported the way a module no test imports is. Their survivors go in the same
report and the same ledger (#349).

It mutates the Python modules and the YAML in place, one mutant at a time, and
restores each file afterwards: cosmic-ray for a Python module, a try/finally
that rewrites the original bytes for the YAML. Run it in a checkout you are not
editing.

The hook's mutants run in parallel, because one at a time a large change to it
came close to the job's time limit (#466). Each processor gets a throwaway copy
of the checkout that holds one mutant at a time, so the hook in the checkout is
never written (see mutate_in_copies).

A run has a time budget, --budget-seconds (default 3000, so it ends before the
60 minutes test.yml gives the job; #504). Once it is spent no new hook or YAML
mutant starts, the ones already running finish or time out, and the report
covers the mutants that finished and counts the ones that never ran. A run that
spent its budget with a mutant unrun fails, so a partial run never reads as a
pass. The report is flushed as soon as it is written. The cosmic-ray run of a
Python module cannot be stopped part way and is not bounded by the budget.

Exit status: 0 when no unaccepted mutant survives, 1 when one does, when a
changed module has no test file that imports it (or a changed wiring line is
in a file no test file names) or when the time budget left a mutant unrun,
2 when the unmodified tests fail or cosmic-ray itself fails.
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import contextlib
import functools
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / ".mutation-survivors.json"

# The --cov paths in .github/workflows/test.yml. tests/test_mutation_check.py
# fails when the two lists disagree.
MEASURED = ("ci_tools", "shared", "containerfiles/zfs-akmods", "files/scripts")

# The bash hook that re-gates the allow-listed git commands, and the test
# files that run it. Line coverage leaves the hook out by decision
# (tests/check_coverage.py); mutation testing does not.
HOOK = ".claude/hooks/gate-git-diff.sh"
HOOK_TESTS = (
    "tests/test_git_diff_gate.py",
    "tests/test_gate_refusal_corpus.py",
    "tests/test_claude_settings_git_env.py",
)

# cosmic-ray's core operators replace each binary operator with every other
# one and each comparison with every other one. Most of those replacements
# raise on the first call and say nothing a single swap would not, while
# multiplying the run time by ten. Keep one swap per binary operator and the
# boundary and negation swaps per comparison; skip every other one.
KEPT_SWAPS = {
    "ReplaceBinaryOperator": {
        "Add_Sub", "Sub_Add", "Mul_Div", "Div_Mul", "FloorDiv_Div", "Mod_FloorDiv",
        "Pow_Mul", "LShift_RShift", "RShift_LShift", "BitOr_BitAnd", "BitAnd_BitOr",
        "BitXor_BitOr",
    },
    "ReplaceComparisonOperator": {
        "Eq_NotEq", "NotEq_Eq", "Lt_LtE", "Lt_GtE", "LtE_Lt", "LtE_Gt", "Gt_GtE",
        "Gt_LtE", "GtE_Gt", "GtE_Lt", "Is_IsNot", "IsNot_Is", "In_NotIn", "NotIn_In",
    },
}

# The workflow and composite-action files whose `${{ }}` wiring lines get the
# YAML mutants, as git pathspecs.
WIRING_FILES = (
    ".github/workflows/*.yml",
    ".github/workflows/*.yaml",
    ".github/actions/*/action.yml",
    ".github/actions/*/action.yaml",
)

TIMEOUT_SECONDS = 120.0

# Fifty minutes, so a run ends before the 60 the job in test.yml is given (#504).
BUDGET_SECONDS = 3000.0

# When the run's time budget is spent, on the time.monotonic clock; None for no
# limit. main sets it for the length of a run.
deadline: float | None = None

# What a throwaway copy of the checkout leaves out: compiled files, and the
# private signing key a maintainer's checkout may hold, which no test needs.
NOT_COPIED = ("__pycache__", "cosign.key", "cosign.key.*")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

# The bash mutants other than a case arm. Each pattern must start and end on
# code (see code_columns), never in a string or a comment.
TEST_SWAPS = {"-eq": "-ne", "-ne": "-eq", "==": "!=", "!=": "=="}
TEST_WORD = re.compile(r"(?<!\S)(-eq|-ne|==|!=)(?!\S)")
FLAG = re.compile(r"(?<![^\s;])[A-Za-z_]\w*=([01])(?![^\s;)])")
REFUSE = re.compile(r"(?<![^\s;&|(])refuse(?![^\s;)])")
CASE_TERMINATOR = re.compile(r";;&|;;|;&")

# A regular expression assigned to a name ending in `_re` as one quoted literal
# with no expansion in it. Group 1 or 2 is the pattern.
REGEX_VARIABLE = re.compile(
    r"""(?<![^\s;])[A-Za-z_]\w*_re=(?:'([^']*)'|"([^"$`\\]*)")(?![^\s;)])"""
)
# One unit of a POSIX extended pattern: an escape, a bracket expression (where a
# backslash is an ordinary character and `[:space:]` is one member), or a single
# character.
REGEX_UNIT = re.compile(r"\\.|\[\^?\]?(?:\[([:.=]).*?\1\]|[^\]])*\]|.")

# A YAML line whose whole value is one `${{ }}` expression, quoted or not,
# and a line that opens a mapping: a key with no value on the same line.
WIRING = re.compile(
    r"""^(?P<indent> *)(?P<key>[A-Za-z_][\w-]*): +(?P<q>["']?)\$\{\{.*\}\}(?P=q) *(?:#.*)?$"""
)
MAPPING_KEY = re.compile(r"^ *(?:- +)?([A-Za-z_][\w-]*): *(?:#.*)?$")
WIRING_BLOCKS = ("with", "env", "outputs")


def kept_operator(name: str) -> bool:
    """Whether a mutation by the cosmic-ray operator `name` is worth running."""
    family, _, swap = name.removeprefix("core/").partition("_")
    return family not in KEPT_SWAPS or swap in KEPT_SWAPS[family]


def changed_lines(diff: str) -> set[int]:
    """The new-side line numbers a `git diff -U0` of one file adds or changes."""
    lines = set()
    for line in diff.splitlines():
        match = HUNK.match(line)
        if match:
            start = int(match.group(1))
            count = 1 if match.group(2) is None else int(match.group(2))
            lines.update(range(start, start + count))
    return lines


def code_columns(line: str) -> list[bool]:
    """Which characters of one line of bash are code: outside quotes and comments.

    It reads one line on its own, so a quote it misreads cannot hide the rest
    of the file. A `$(...)` inside double quotes is code again.
    """
    code = [False] * len(line)
    state = ""  # "" for code, or the quote that is open: ', " or $'
    outer = []  # [state to return to, open parentheses] per `$(` in double quotes
    i = 0
    while i < len(line):
        ch = line[i]
        if state == "":
            if ch == "\\":
                i += 2
                continue
            if ch == "#" and (i == 0 or line[i - 1] in " \t"):
                break
            if line.startswith("$'", i):
                state, i = "$'", i + 2
                continue
            if ch in "'\"":
                state = ch
            elif ch == ")" and outer and not outer[-1][1]:
                state = outer.pop()[0]
            else:
                if outer and ch in "()":
                    outer[-1][1] += 1 if ch == "(" else -1
                code[i] = True
        elif ch == "\\" and state != "'":
            i += 2
            continue
        elif ch == state[-1]:
            state = ""
        elif state == '"' and line.startswith("$(", i):
            outer.append([state, 0])
            state, i = "", i + 2
            continue
        i += 1
    return code


def case_alternatives(line: str) -> list[tuple[int, int]] | None:
    """The spans of the alternatives of the `case` pattern one line holds, or None.

    The line is the pattern, optionally after `(`, ended by `)` or by `| \\`
    when the pattern carries on to the next line. A quoted alternative such
    as `'|'` is one word.
    """
    i = len(line) - len(line.lstrip()) + (line.lstrip().startswith("("))
    spans = []
    while True:
        start = i
        while i < len(line) and line[i] not in " \t|()":
            if line[i] in ";&<>`":
                return None
            if line[i] in "'\"":
                end = line.find(line[i], i + 1)
                if end < 0:
                    return None
                i = end
            i += 1
        if i == start:
            return None
        spans.append((start, i))
        rest = line[i:].lstrip(" \t")
        if rest.startswith(")"):
            return spans
        if not rest.startswith("|"):
            return None
        after = rest[1:].lstrip(" \t")
        if after.rstrip() == "\\":
            return spans
        i = len(line) - len(after)


def is_one_line_case_arm(line: str, spans: list[tuple[int, int]]) -> bool:
    """Whether `line` is a `case` arm whose body and terminator are on the line too.

    `spans` are the alternatives of its pattern (see case_alternatives). The
    body must not be empty, and the terminator (`;;`, `;&` or `;;&`) must be
    code and the last thing on the line but a comment. An arm that carries on
    to later lines has no terminator here, so it is not one.
    """
    rest = line[spans[-1][1] :].lstrip(" \t")
    if not rest.startswith(")"):
        return False
    body_start = len(line) - len(rest) + 1
    code = code_columns(line)
    for match in CASE_TERMINATOR.finditer(line, body_start):
        if not code[match.start()]:
            continue
        tail = line[match.end() :]
        after = tail.lstrip(" \t")
        comment_or_nothing = not after.strip() or (
            after.startswith("#") and not code[len(line) - len(after)]
        )
        return bool(line[body_start : match.start()].strip()) and comment_or_nothing
    return False


def with_a_branch_dropped(pattern: str) -> list[tuple[str, str]]:
    """(branch, `pattern` without it) for each `|` branch of a POSIX extended pattern.

    An inner group's branches come before those of the group around it. The
    Python counterpart is in Danathar/goodreads-mcp's scripts/mutate_changed.py.
    """
    found = []
    # Where each branch of a group starts, for every group still open. The
    # whole pattern counts as one, closed by the `)` added here.
    open_groups = [[0]]
    for unit in REGEX_UNIT.finditer(pattern + ")"):
        if unit[0] == "(":
            open_groups.append([unit.end()])
        elif unit[0] == "|":
            open_groups[-1].append(unit.end())
        elif unit[0] == ")":
            starts = open_groups.pop()
            ends = [start - 1 for start in starts[1:]] + [unit.start()]
            branches = [pattern[a:b] for a, b in zip(starts, ends, strict=True)]
            if len(branches) == 1:
                continue
            for index, branch in enumerate(branches):
                kept = "|".join(branches[:index] + branches[index + 1 :])
                found.append((branch, pattern[: starts[0]] + kept + pattern[unit.start() :]))
    return found


def bash_mutants(source: str, lines: set[int]) -> list[tuple[int, str, str | None]]:
    """(line number, operator, mutated line, None to delete it) per bash mutant.

    The mutants are on `lines` of `source`. The operators are the ones #329 names: drop one alternative from a `case`
    pattern of two or more, turn a `refuse` call into the no-op `:`, swap
    `-eq`/`-ne` and `==`/`!=`, and flip `x=1`/`x=0`; and two more. One deletes a
    `case` arm of one alternative whose body and terminator are on its line
    (an arm with its body on later lines has no such mutant). The other drops
    one `|` branch from a REGEX_VARIABLE pattern; its name numbers the branch,
    because one pattern can hold the same branch twice and a ledger entry must
    accept only one of them. A comment line has none.
    """
    rows = source.splitlines()
    found = []
    for number in sorted(n for n in lines if 1 <= n <= len(rows)):
        line = rows[number - 1]
        if line.lstrip().startswith("#"):
            continue
        spans = case_alternatives(line)
        if spans and len(spans) > 1:
            words = [line[a:b] for a, b in spans]
            for index, word in enumerate(words):
                kept = " | ".join(words[:index] + words[index + 1 :])
                mutated = line[: spans[0][0]] + kept + line[spans[-1][1] :]
                found.append((number, f"bash/DropCaseAlternative_{word}", mutated))
        elif spans and is_one_line_case_arm(line, spans):
            found.append((number, "bash/DeleteCaseArm", None))
        code = code_columns(line)
        for pattern in (REFUSE, TEST_WORD, FLAG):
            for match in pattern.finditer(line):
                if not (code[match.start()] and code[match.end() - 1]):
                    continue
                if pattern is REFUSE:
                    operator, start, end, new = "bash/RefuseToNoop", *match.span(), ":"
                elif pattern is TEST_WORD:
                    old = match.group(1)
                    new = TEST_SWAPS[old]
                    operator, start, end = f"bash/SwapTest_{old}_{new}", *match.span()
                else:
                    old = match.group(1)
                    new = "0" if old == "1" else "1"
                    operator, start, end = f"bash/FlipFlag_{old}_{new}", *match.span(1)
                found.append((number, operator, line[:start] + new + line[end:]))
        dropped = []
        for match in REGEX_VARIABLE.finditer(line):
            if code[match.start()]:
                start, end = match.span(match.lastindex)
                dropped += [
                    (branch, line[:start] + kept + line[end:])
                    for branch, kept in with_a_branch_dropped(line[start:end])
                ]
        for index, (branch, mutated) in enumerate(dropped, 1):
            found.append((number, f"bash/DropRegexBranch_{index}_{branch}", mutated))
    return found


def yaml_parents(rows: list[str], index: int) -> list[str | None]:
    """The keys of the mappings that hold line `index` of `rows`, innermost first.

    A parent is the nearest line above with less indentation, skipping blank
    lines and comments. One that does not open a mapping, such as a list item
    with a value or a `run: |` block, is None.
    """
    indent = len(rows[index]) - len(rows[index].lstrip(" "))
    keys = []
    for row in reversed(rows[:index]):
        stripped = row.strip()
        if not stripped or stripped.startswith("#"):
            continue
        level = len(row) - len(row.lstrip(" "))
        if level >= indent:
            continue
        match = MAPPING_KEY.match(row)
        keys.append(match.group(1) if match else None)
        indent = level
        if level == 0:
            break
    return keys


def yaml_mutants(source: str, lines: set[int]) -> list[tuple[int, str, str | None]]:
    """(line number, operator, mutated line or None to delete it) per YAML mutant.

    The operators are the ones #349 names, for a changed `<key>: ${{ <expr> }}`
    line directly inside a `with:`, `env:` or `outputs:` block, or a `value:`
    line of one output in an `outputs:` block: delete the line, and replace
    its value with "".
    """
    rows = source.splitlines()
    found = []
    for number in sorted(n for n in lines if 1 <= n <= len(rows)):
        match = WIRING.match(rows[number - 1])
        if not match:
            continue
        parents = yaml_parents(rows, number - 1)
        if not (
            (parents[:1] and parents[0] in WIRING_BLOCKS)
            or (match["key"] == "value" and parents[1:2] == ["outputs"])
        ):
            continue
        found.append((number, "yaml/DeleteLine", None))
        found.append((number, "yaml/EmptyValue", f'{match["indent"]}{match["key"]}: ""'))
    return found


def naming_pattern(target: str) -> re.Pattern:
    """A pattern for the text that names `target`, or for an action its directory.

    It matches the path written whole, `.github/workflows/build.yml`, or as
    quoted parts joined by `/`, `".github" / "workflows" / "build.yml"`.
    """
    parts = target.split("/")
    if parts[:2] == [".github", "actions"]:
        parts = parts[:3]
    joint = r"""(?:/|["'] */ *["'])"""
    return re.compile(joint.join(re.escape(part) for part in parts) + r"(?![\w.-])")


def names_target(text: str, target: str) -> bool:
    """Whether the text of a test file names the YAML file `target`.

    A workflow test may build the path from a constant for the directory,
    `WORKFLOW_DIR / "build.yml"`, so the directory and the quoted file name
    anywhere in the text also name a workflow.
    """
    if naming_pattern(target).search(text):
        return True
    directory, _, name = target.rpartition("/")
    return (
        directory == ".github/workflows"
        and re.search(rf"""["']{re.escape(name)}["']""", text) is not None
        and naming_pattern(directory).search(text) is not None
    )


def yaml_tests(target: str) -> tuple[str, ...]:
    """Every tracked test file whose text names the YAML file `target`."""
    names = git("ls-files", "tests/test_*.py", "tests/**/test_*.py").splitlines()
    return tuple(
        name
        for name in sorted(set(names))
        if names_target((ROOT / name).read_text(encoding="utf-8"), target)
    )


def annotation_spans(source: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """The (start, end) positions of every type annotation in `source`.

    A mutant inside an annotation is equivalent under `from __future__ import
    annotations`, which every measured module with code in it uses: the
    annotation is never evaluated. Without that import it fails at import
    time, which every test run notices, so skipping it there loses nothing.
    """
    spans = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            annotations = [node.returns]
        elif isinstance(node, (ast.arg, ast.AnnAssign)):
            annotations = [node.annotation]
        else:
            continue
        spans.extend(
            ((a.lineno, a.col_offset), (a.end_lineno, a.end_col_offset))
            for a in annotations
            if a is not None
        )
    return spans


def worth_running(mutation, lines: set[int], spans) -> bool:
    """Whether one cosmic-ray mutation touches a changed line and can matter."""
    start, end = tuple(mutation.start_pos), tuple(mutation.end_pos)
    return (
        kept_operator(mutation.operator_name)
        and not lines.isdisjoint(range(start[0], end[0] + 1))
        and not any(low <= start and end <= high for low, high in spans)
    )


def skip_unwanted(session: Path, lines: set[int], spans) -> None:
    """Mark every pending mutant that is not worth running as skipped."""
    from cosmic_ray.work_db import WorkDB, use_db
    from cosmic_ray.work_item import WorkerOutcome, WorkResult

    with use_db(str(session), WorkDB.Mode.open) as work_db:
        skipped = [
            item.job_id
            for item in work_db.pending_work_items
            if not all(worth_running(m, lines, spans) for m in item.mutations)
        ]
        if skipped:
            work_db.set_multiple_results(
                skipped,
                WorkResult(output="not worth running", worker_outcome=WorkerOutcome.SKIPPED),
            )


def imports_target(tree: ast.Module, target: str) -> bool:
    """Whether a parsed test file imports `target`, by module name or by file name.

    A module in a package is imported by its dotted name. A package's
    __init__.py runs on any import of the package or of a module in it, so
    each of those counts. A script outside one is loaded with
    spec_from_file_location from a path that names its file.
    """
    dotted = target.removesuffix(".py").replace("/", ".")
    is_init = dotted.endswith(".__init__")
    if is_init:
        dotted = dotted.removesuffix(".__init__")
    package, _, module = dotted.rpartition(".")

    def names_target(name: str) -> bool:
        return name == dotted or (is_init and name.startswith(dotted + "."))

    calls, constants = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(names_target(alias.name) for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if names_target(node.module):
                return True
            if node.module == package and any(alias.name == module for alias in node.names):
                return True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            calls.add(node.func.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            constants.add(node.value)
    return "spec_from_file_location" in calls and Path(target).name in constants


def importing_tests(target: str) -> tuple[str, ...]:
    """Every tracked test file that imports `target`, as a path from the root."""
    names = git("ls-files", "tests/test_*.py", "tests/**/test_*.py").splitlines()
    return tuple(
        name
        for name in sorted(set(names))
        if imports_target(ast.parse((ROOT / name).read_text(encoding="utf-8")), target)
    )


def test_command(tests: tuple[str, ...]) -> list[str]:
    """The pytest command that runs `tests`, against a mutant or the unmodified code."""
    # -x stops at the first failure: one is enough to kill the mutant. The
    # cache plugin is off so a run leaves no .pytest_cache behind.
    return [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *tests]


def config_text(target: str, tests: tuple[str, ...]) -> str:
    """A cosmic-ray config that mutates `target` and runs `tests` against it."""
    command = test_command(tests)
    return "\n".join(
        [
            "[cosmic-ray]",
            f"module-path = {json.dumps(target)}",
            f"timeout = {TIMEOUT_SECONDS}",
            "excluded-modules = []",
            f"test-command = {json.dumps(' '.join(command))}",
            "",
            "[cosmic-ray.distributor]",
            'name = "local"',
            "",
        ]
    )


def load_ledger(path: Path) -> set[tuple[str, str, str]]:
    """The (module, operator, stripped source line) keys a maintainer accepted."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return {(entry["module"], entry["operator"], entry["line"]) for entry in data["accepted"]}


def out_of_time() -> bool:
    """Whether the run's time budget is spent, so no new mutant may start."""
    return deadline is not None and time.monotonic() >= deadline


def unrun_count(results: dict[str, tuple[dict[str, int], list[dict]] | None]) -> int:
    """How many mutants the time budget kept from running or from finishing."""
    return sum(result[0].get("unrun", 0) for result in results.values() if result)


def not_started_count(results: dict[str, tuple[dict[str, int], list[dict]] | None]) -> int:
    """How many changed files the spent time budget kept from starting at all."""
    return sum(result[0].get("not started", 0) for result in results.values() if result)


def skipped_result(target: str, base: str) -> tuple[dict[str, int], list[dict]]:
    """The result for `target` when the budget is spent before it starts.

    A hook or YAML file counts its mutants without running any, which is cheap.
    A Python module has no cheap count (cosmic-ray has to be run to list them),
    so it is a file not started rather than a number of mutants.
    """
    lines = changed_lines(git("diff", "-U0", base, "--", target))
    source = lambda: (ROOT / target).read_bytes().decode("utf-8")
    if target == HOOK:
        return {"unrun": len(bash_mutants(source(), lines))}, []
    if target.startswith(".github/"):
        mutants = yaml_mutants(source(), lines)
        return ({"unrun": len(mutants)} if mutants else {}), []
    return {"not started": 1}, []


def never_killed(result: dict | None) -> bool:
    """Whether a `cosmic-ray dump` result leaves its mutant unprotected.

    A mutant the tests survived is, and so is one no test result exists for:
    not run, a worker that raised or died (cosmic-ray 8.7's ExceptionReplacer
    raises on a dotted name such as `http.client.HTTPException`), or a test
    command that could not start. Counting only "survived" would pass those
    silently, since nothing ever checked them. Skipped mutants were filtered
    out on purpose and a killed one was noticed.
    """
    if result is None:
        return True
    if result["worker_outcome"] == "skipped":
        return False
    return result["worker_outcome"] != "normal" or result["test_outcome"] != "killed"


def survivors(dump: str, root: Path) -> list[dict]:
    """Each mutant in `cosmic-ray dump` output no test killed, keyed for the ledger."""
    found = []
    sources = {}
    for row in dump.splitlines():
        item, result = json.loads(row)
        if not never_killed(result):
            continue
        for mutation in item["mutations"]:
            module = mutation["module_path"]
            if module not in sources:
                sources[module] = (root / module).read_text(encoding="utf-8").splitlines()
            line_number = mutation["start_pos"][0]
            found.append(
                {
                    "module": module,
                    "line_number": line_number,
                    "operator": mutation["operator_name"],
                    "line": sources[module][line_number - 1].strip(),
                }
            )
    return found


def outcomes(dump: str) -> dict[str, int]:
    """How many mutants were killed, survived, timed out, or were skipped."""
    counts = {}
    for row in dump.splitlines():
        _, result = json.loads(row)
        if result is None:
            outcome = "not run"
        elif result["worker_outcome"] == "normal":
            outcome = result["test_outcome"]
        else:
            outcome = result["worker_outcome"]
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def report(
    results: dict[str, tuple[dict[str, int], list[dict]] | None],
    accepted,
    budget: float | None = None,
) -> tuple[str, int]:
    """Markdown for every changed module, and how many findings are new.

    A result of None is a changed module no test file imports, or a changed
    workflow or action no test file names: every mutant in it would survive,
    so it counts as one finding without running any. Mutants the time `budget`
    left unrun, or a file it kept from starting, count as one more finding, and a line says how many.
    """
    out = ["## Mutation check", ""]
    if not results:
        out.append("No measured module changed.")
        return "\n".join(out) + "\n", 0
    new = []
    untested = []
    for target, result in results.items():
        if result is None:
            reader = "names" if target.startswith(".github/") else "imports"
            out.append(f"- `{target}`: no test file {reader} it")
            untested.append(target)
            continue
        counts, found = result
        summary = ", ".join(f"{counts[k]} {k}" for k in sorted(counts) if k != "skipped")
        out.append(f"- `{target}`: {summary or 'no mutant on a changed line'}")
        new.extend(s for s in found if (s["module"], s["operator"], s["line"]) not in accepted)
    out.append("")
    unrun = unrun_count(results)
    not_started = not_started_count(results)
    if unrun or not_started:
        what = []
        if unrun:
            what.append(f"{unrun} mutant(s) never ran")
        if not_started:
            what.append(f"{not_started} changed file(s) were not started")
        out += [
            (
                f"{' and '.join(what)}: the run reached its --budget-seconds budget "
                f"of {'the' if budget is None else format(budget, 'g')} seconds, so the list of survivors below may be incomplete "
                "and the run fails."
            ),
            "",
        ]
    if untested:
        out += [
            (
                f"{len(untested)} changed file(s) have no test file that imports or names "
                "them, so no test can notice a change to them breaking."
            ),
            "",
        ]
    if new:
        out += [
            (
                f"{len(new)} surviving mutant(s) are not in `.mutation-survivors.json`. "
                "Add a test that fails against each one, "
                "or add it to the ledger with the reason it cannot matter."
            ),
            "",
            "| Where | Operator | Line |",
            "|---|---|---|",
        ]
        for s in new:
            line = s["line"].replace("|", "\\|")
            operator = s["operator"].replace("|", "\\|")
            out.append(f"| `{s['module']}:{s['line_number']}` | `{operator}` | `{line}` |")
    elif not untested and not unrun and not not_started:
        out.append("No surviving mutant outside the ledger.")
    return "\n".join(out).rstrip("\n") + "\n", len(untested) + len(new) + bool(unrun or not_started)


def git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True
    ).stdout


def cosmic_ray(*args: str) -> str:
    return subprocess.run(
        [sys.executable, "-m", "cosmic_ray.cli", *args], check=True, capture_output=True, text=True
    ).stdout


def baseline(tests: tuple[str, ...], cwd: Path | None = None) -> None:
    """Run `tests` against the unmodified code; raise CalledProcessError when they fail.

    A test that fails without any mutant, at collection or because of the
    environment, fails against every mutant too, so each would count as killed.
    """
    subprocess.run(test_command(tests), check=True, capture_output=True, text=True, cwd=cwd)


def check(
    target: str, tests: tuple[str, ...], base: str, workdir: Path
) -> tuple[dict[str, int], list[dict]]:
    """Mutate the lines of `target` that differ from `base`; return the outcome."""
    baseline(tests)
    config = workdir / (target.replace("/", "_") + ".toml")
    session = config.with_suffix(".sqlite")
    config.write_text(config_text(target, tests), encoding="utf-8")
    cosmic_ray("init", str(config), str(session))
    lines = changed_lines(git("diff", "-U0", base, "--", target))
    skip_unwanted(session, lines, annotation_spans((ROOT / target).read_text(encoding="utf-8")))
    cosmic_ray("exec", str(config), str(session))
    dump = cosmic_ray("dump", str(session))
    return outcomes(dump), survivors(dump, ROOT)


def run_mutant(tests: tuple[str, ...], cwd: Path | None = None) -> str:
    """Run `tests` against the mutant on disk in `cwd`: killed, survived or timeout."""
    try:
        result = subprocess.run(
            test_command(tests),
            check=False,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    return "survived" if result.returncode == 0 else "killed"


# The signals that end a run with no traceback, and so with no `finally`,
# unless a handler turns them into an exception. SIGINT already raises
# KeyboardInterrupt; SIGKILL cannot be caught.
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def stop_on_signal(number: int, _frame) -> None:
    """Exit as the signal would have, but through the `finally` blocks on the way."""
    raise SystemExit(128 + number)


@contextlib.contextmanager
def stop_signals_raise():
    """Turn each of STOP_SIGNALS into SystemExit for the length of the block."""
    previous = {number: signal.signal(number, stop_on_signal) for number in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def with_mutant(rows: list[str], number: int, mutated: str | None) -> bytes:
    """The file made of `rows` with line `number` replaced, or deleted when `mutated` is None."""
    row = rows[number - 1]
    ending = row[len(row.rstrip("\r\n")) :]
    replacement = [] if mutated is None else [mutated + ending]
    return "".join([*rows[: number - 1], *replacement, *rows[number:]]).encode("utf-8")


def tally(
    target: str,
    rows: list[str],
    mutants: list[tuple[int, str, str | None]],
    verdicts: list[str],
) -> tuple[dict[str, int], list[dict]]:
    """Count the verdicts and key each survivor for the ledger, in the order of `mutants`."""
    counts, found = {}, []
    for (number, operator, _), outcome in zip(mutants, verdicts, strict=True):
        counts[outcome] = counts.get(outcome, 0) + 1
        if outcome == "survived":
            found.append(
                {
                    "module": target,
                    "line_number": number,
                    "operator": operator,
                    "line": rows[number - 1].strip(),
                }
            )
    return counts, found


def mutate_in_place(
    target: str, tests: tuple[str, ...], mutants: list[tuple[int, str, str | None]]
) -> tuple[dict[str, int], list[dict]]:
    """Write each mutant over `target` in turn and run `tests` against it.

    A mutated line of None deletes the line. The tests run the file they
    always run. The original bytes are written back however the run ends. Once
    the time budget is spent the rest are not run and count as "unrun".
    """
    path = ROOT / target
    original = path.read_bytes()
    rows = original.decode("utf-8").splitlines(keepends=True)
    verdicts = []
    # SIGTERM and SIGHUP end Python without running a `finally`, which would
    # leave a mutant in place: a timeout(1), a closed terminal or a cancelled
    # tool call sends one. Raising instead lets the `finally` below write the
    # original back (#332).
    with stop_signals_raise():
        try:
            for number, _, mutated in mutants:
                if out_of_time():
                    verdicts.append("unrun")
                    continue
                path.write_bytes(with_mutant(rows, number, mutated))
                verdicts.append(run_mutant(tests))
        finally:
            path.write_bytes(original)
    return tally(target, rows, mutants, verdicts)


def mutate_in_copies(
    target: str, tests: tuple[str, ...], mutants: list[tuple[int, str, str | None]]
) -> tuple[dict[str, int], list[dict]]:
    """Run `tests` against each mutant of `target`, one per processor at a time.

    Each worker has a copy of the checkout of its own: a mutant in a shared one
    would be seen by the other workers' tests. The unmodified tests first run in
    every copy at once, so a test that cannot share the machine with itself
    stops the run instead of killing every mutant. A mutant that timed out
    beside the others is run again alone, and that verdict stands: otherwise a
    busy machine could turn a survivor into a timeout, which does not fail the
    check. Once the time budget is spent no new mutant starts, the running ones
    finish or time out, and every mutant that did not get a verdict counts as
    "unrun": a timed out one is not run again alone, which could outlast the
    job's limit.
    """
    if not mutants:
        return {}, []
    original = (ROOT / target).read_bytes()
    rows = original.decode("utf-8").splitlines(keepends=True)
    workers = min(os.cpu_count() or 1, len(mutants))
    # The signals raise so that the copies are removed on the way out.
    with stop_signals_raise(), tempfile.TemporaryDirectory() as workdir:
        copies = [Path(workdir, str(index), ROOT.name) for index in range(workers)]
        free = queue.SimpleQueue()
        for copy in copies:
            ignore = shutil.ignore_patterns(*NOT_COPIED)
            shutil.copytree(ROOT, copy, symlinks=True, ignore=ignore)
            free.put(copy)

        def run_in(copy: Path, mutant: tuple[int, str, str | None]) -> str:
            number, _, mutated = mutant
            (copy / target).write_bytes(with_mutant(rows, number, mutated))
            try:
                return run_mutant(tests, copy)
            finally:
                (copy / target).write_bytes(original)

        def run_in_a_free_copy(mutant: tuple[int, str, str | None]) -> str:
            if out_of_time():
                return "unrun"
            copy = free.get()
            try:
                return run_in(copy, mutant)
            finally:
                free.put(copy)

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            list(pool.map(functools.partial(baseline, tests), copies))
            verdicts = list(pool.map(run_in_a_free_copy, mutants))
        finally:
            pool.shutdown(cancel_futures=True)
        verdicts = [
            ("unrun" if out_of_time() else run_in(copies[0], mutant))
            if verdict == "timeout"
            else verdict
            for mutant, verdict in zip(mutants, verdicts, strict=True)
        ]
    return tally(target, rows, mutants, verdicts)


def check_hook(base: str) -> tuple[dict[str, int], list[dict]]:
    """Mutate the lines of HOOK that differ from `base`; return the outcome."""
    baseline(HOOK_TESTS)
    source = (ROOT / HOOK).read_bytes().decode("utf-8")
    lines = changed_lines(git("diff", "-U0", base, "--", HOOK))
    return mutate_in_copies(HOOK, HOOK_TESTS, bash_mutants(source, lines))


def check_yaml(target: str, base: str) -> tuple[dict[str, int], list[dict]] | None:
    """Mutate the wiring lines of the YAML file `target` that differ from `base`.

    None when there is a mutant but no test file names `target`: every
    mutant would survive, so the report counts it as one finding.
    """
    source = (ROOT / target).read_bytes().decode("utf-8")
    mutants = yaml_mutants(source, changed_lines(git("diff", "-U0", base, "--", target)))
    if not mutants:
        return {}, []
    tests = yaml_tests(target)
    if not tests:
        return None
    baseline(tests)
    return mutate_in_place(target, tests, mutants)


def main(argv=None) -> int:
    global deadline
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--base", required=True, help="the git revision the change is compared against"
    )
    parser.add_argument(
        "--ledger", type=Path, default=LEDGER, help="the accepted-survivor ledger"
    )
    parser.add_argument(
        "--budget-seconds",
        type=float,
        default=BUDGET_SECONDS,
        help=(
            "stop starting hook and YAML mutants after this many seconds, report the "
            "finished ones and fail (default: %(default)g, so a run ends before the "
            "job's 60 minutes)"
        ),
    )
    args = parser.parse_args(argv)

    accepted = load_ledger(args.ledger)
    # --diff-filter=d leaves out a module the change deleted or renamed away:
    # it no longer exists to mutate.
    changed = git(
        "diff", "--name-only", "--diff-filter=d", args.base, "--",
        *(f"{directory}/*.py" for directory in MEASURED), HOOK, *WIRING_FILES,
    ).splitlines()
    results = {}
    os.chdir(ROOT)
    deadline = time.monotonic() + args.budget_seconds
    try:
        with tempfile.TemporaryDirectory() as workdir:
            for target in sorted(changed):
                if out_of_time():
                    # Spent: start nothing, not even a baseline or a cosmic-ray run.
                    results[target] = skipped_result(target, args.base)
                    continue
                if target == HOOK:
                    results[target] = check_hook(args.base)
                    continue
                if target.startswith(".github/"):
                    results[target] = check_yaml(target, args.base)
                    continue
                tests = importing_tests(target)
                results[target] = check(target, tests, args.base, Path(workdir)) if tests else None
    except subprocess.CalledProcessError as error:
        # pytest writes its failures to stdout, cosmic-ray to stderr.
        output = "".join(part for part in (error.stdout, error.stderr) if part)
        print(f"mutation check failed: {' '.join(error.cmd)}\n{output}", file=sys.stderr)
        return 2
    finally:
        deadline = None
    text, new = report(results, accepted, args.budget_seconds)
    print(text, end="", flush=True)
    if unrun_count(results) or not_started_count(results):
        print(
            f"mutation check: the run reached its --budget-seconds budget of "
            f"{args.budget_seconds:g} seconds with {unrun_count(results)} mutant(s) unrun "
            f"and {not_started_count(results)} file(s) not started, so it fails.",
            file=sys.stderr,
        )
    return 1 if new else 0


if __name__ == "__main__":
    sys.exit(main())
