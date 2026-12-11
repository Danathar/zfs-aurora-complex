"""
Script: tests/test_sibling_delta_doc.py
What: Joins docs/sibling-delta.md's tables to the `ci_tools/*.py` modules, the `.github/actions/*/action.yml` build steps, the `tests/*.py` test tools, the test modules `.github/labeler.yml` marks `area/safety-critical` and the image build files in the tree.
Doing: Reads each table's rows, set-compares their names to the files on disk (for the safety-critical test modules, to the list in `.github/labeler.yml`), and checks each status is one of the forms the page defines.
Why: Most of `ci_tools/`, every build step in `.github/actions/`, the test tools in `tests/` and the code that runs inside the image build are shared with the sister repository, and fixes made to one copy have repeatedly not reached the other. The page is the only record of which differences are meant, and a record that misses a file records nothing about it.
Goal: Make a new module, build step, test tool, safety-critical test module or image build file with no row, a row for a removed or unlisted one, or a `port pending` row that names no issue fail here.

Whether a difference really is deliberate is a review question. Whether a
`same` row is true is not: given a checkout of the sister repository in
SIBLING_DELTA_SISTER_CHECKOUT, SameRowsMatchSisterTests compares every `same`
row byte for byte. Without that variable it is skipped, so the suite still
runs offline; this file never fetches the sister itself. The `suite` job of
.github/workflows/nightly-compliance.yml checks out the sister and sets it.

Whether the issue a `port pending` row names is still open is not a review
question either: a row whose issue was closed points readers at finished work,
or at a port nobody is tracking any more. Given a JSON file in
SIBLING_DELTA_ISSUE_STATES holding `[{"number": N, "state": "OPEN"}, ...]`
(what `gh issue list --state all --limit 5000 --json number,state` prints),
PortPendingIssuesOpenTests fails on every such row. Without that variable it is
skipped, so the suite still runs offline; this file never calls GitHub itself.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
LEDGER = REPO_ROOT / "docs" / "sibling-delta.md"
CI_TOOLS = REPO_ROOT / "ci_tools"
ACTIONS = REPO_ROOT / ".github" / "actions"
TESTS = REPO_ROOT / "tests"
LABELER = REPO_ROOT / ".github" / "labeler.yml"
SAFETY_LABEL = "area/safety-critical"
# The code that runs inside the image build. Data files under files/usr/ are
# left out on purpose; docs/sibling-delta.md says why.
IMAGE_BUILD_GLOBS = (
    "Containerfile",
    "build_files/*",
    "containerfiles/*/*.py",
    "files/scripts/*.py",
    "shared/*.py",
)

ROW_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*([^|]*?)\s*\|")
# The issue a `port pending` row names, in this repository (`#N`). A port the
# sister repository owes is tracked from that issue, not named here.
ISSUE_RE = re.compile(r"^#\d+$")
SISTER_COMMIT_RE = re.compile(r"^Last sister commit reviewed: `([0-9a-f]{40})`$", re.MULTILINE)
# The prefixes a status may take; every form but `same` must give a reason.
REASON_PREFIXES = ("differs on purpose: ", "only here: ")
PORT_PREFIX = "port pending: "


def section_rows(heading: str) -> dict[str, str]:
    """{name: status} for each row of the table under `## <heading>`."""

    section = (
        LEDGER.read_text(encoding="utf-8").split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    )
    rows: dict[str, str] = {}
    for line in section.splitlines():
        match = ROW_RE.match(line)
        if match:
            name, status = match.groups()
            assert name not in rows, f"{name} has two rows"
            rows[name] = status
    return rows


def module_rows() -> dict[str, str]:
    """{module: status} for each row of the table under `## Modules`."""

    return section_rows("Modules")


def build_step_rows() -> dict[str, str]:
    """{action directory: status} for each row of the table under `## Shared build steps`."""

    return section_rows("Shared build steps")


def tool_rows() -> dict[str, str]:
    """{file name: status} for each row of the table under `## Test tools`."""

    return section_rows("Test tools")


def image_build_rows() -> dict[str, str]:
    """{repository-relative path: status} for each row under `## Image build files`."""

    return section_rows("Image build files")


def safety_critical_rows() -> dict[str, str]:
    """{file name: status} for each row of the table under `## Safety-critical tests`."""

    return section_rows("Safety-critical tests")


def labeler_globs(text: str, label: str = SAFETY_LABEL) -> list[str]:
    """The quoted globs under `label` in a labeler.yml's text, comments skipped.

    The file is read as text, as the sibling tests read workflows, so the check
    never skips for want of PyYAML. A label's block ends at the next line that
    starts in column 0.
    """

    globs: list[str] = []
    inside = False
    for line in text.splitlines():
        if line and not line[0].isspace() and not line.startswith("#"):
            inside = line.rstrip().rstrip(":").strip("'\"") == label
            continue
        if not inside:
            continue
        match = re.match(r"^\s*-\s+'([^']+)'\s*(?:#.*)?$", line)
        if match:
            globs.append(match.group(1))
    return globs


def safety_critical_tests(globs: list[str], tests_dir: Path) -> set[str]:
    """Names of the `test_*.py` modules in `tests_dir` that any of `globs` matches."""

    return {
        path.name
        for path in tests_dir.glob("test_*.py")
        if any(fnmatch.fnmatchcase(f"tests/{path.name}", glob) for glob in globs)
    }


def image_build_files() -> set[str]:
    """Repository-relative paths of the image build files in the tree."""

    return {
        path.relative_to(REPO_ROOT).as_posix()
        for pattern in IMAGE_BUILD_GLOBS
        for path in REPO_ROOT.glob(pattern)
        if path.is_file()
    }


def status_problem(status: str) -> str | None:
    """None when `status` is an allowed form, else what is wrong with it."""

    if status == "same":
        return None
    for prefix in REASON_PREFIXES:
        if status.startswith(prefix):
            return None if status[len(prefix) :].strip() else "gives no reason"
    if status.startswith(PORT_PREFIX):
        issues = [part.strip() for part in status[len(PORT_PREFIX) :].split(",")]
        if not issues or not all(ISSUE_RE.match(issue) for issue in issues):
            return "does not name the tracking issue as #N"
        return None
    return "is not `same`, `differs on purpose: ...`, `port pending: ...` or `only here: ...`"


# How each table's row name maps to a repository-relative path.
SECTION_PATHS = {
    "Modules": "ci_tools/{}",
    "Shared build steps": ".github/actions/{}/action.yml",
    "Test tools": "tests/{}",
    "Safety-critical tests": "tests/{}",
    "Image build files": "{}",
}
SISTER_ENV = "SIBLING_DELTA_SISTER_CHECKOUT"


def same_row_paths() -> list[str]:
    """Repository-relative paths of every row whose status is `same`."""

    return sorted(
        template.format(name)
        for heading, template in SECTION_PATHS.items()
        for name, status in section_rows(heading).items()
        if status == "same"
    )


def same_rows_that_differ(paths: list[str], here: Path, sister: Path) -> list[str]:
    """The paths among `paths` whose bytes differ between `here` and `sister`, or that the sister lacks."""

    return [
        path
        for path in paths
        if not (sister / path).is_file()
        or (here / path).read_bytes() != (sister / path).read_bytes()
    ]


ISSUE_STATES_ENV = "SIBLING_DELTA_ISSUE_STATES"


def port_pending_issues() -> dict[str, list[int]]:
    """{path: [issue numbers]} for every `port pending` row of every table."""

    return {
        template.format(name): [
            int(part.strip().lstrip("#")) for part in status[len(PORT_PREFIX) :].split(",")
        ]
        for heading, template in SECTION_PATHS.items()
        for name, status in section_rows(heading).items()
        if status.startswith(PORT_PREFIX) and status_problem(status) is None
    }


def port_rows_not_open(rows: dict[str, list[int]], states: list[dict]) -> list[str]:
    """`path: #N is <state>` for each issue in `rows` that `states` does not list as OPEN."""

    by_number = {item["number"]: item["state"] for item in states}
    return [
        f"{path}: #{number} is {by_number.get(number, 'not an issue here')}"
        for path, numbers in sorted(rows.items())
        for number in numbers
        if by_number.get(number) != "OPEN"
    ]


class SiblingDeltaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = module_rows()

    def test_the_table_parses_into_something_plausible(self) -> None:
        for expected in ("__init__.py", "common.py", "promote_stable.py"):
            self.assertIn(expected, self.rows)

    def test_the_zfs_release_row_says_the_meta_readers_are_ported(self) -> None:
        # The META readers came from the sister (#368). The row used to say the
        # sister's `Linux-Maximum` read was not here; a row that still said so
        # would record the opposite of the tree.
        line = next(
            line
            for line in LEDGER.read_text(encoding="utf-8").splitlines()
            if line.startswith("| `zfs_release.py` |")
        )
        self.assertIn("`fetch_openzfs_meta` and `resolve_linux_maximum` are ported", line)
        self.assertNotIn("already ships ZFS", LEDGER.read_text(encoding="utf-8"))

    def test_every_module_has_a_row_and_every_row_a_module(self) -> None:
        modules = {path.name for path in CI_TOOLS.glob("*.py")}
        self.assertEqual(
            sorted(modules - set(self.rows)),
            [],
            "ci_tools modules docs/sibling-delta.md has no row for",
        )
        self.assertEqual(
            sorted(set(self.rows) - modules),
            [],
            "docs/sibling-delta.md rows for modules ci_tools no longer has",
        )

    def test_every_status_is_an_allowed_form(self) -> None:
        for module, status in sorted(self.rows.items()):
            with self.subTest(module=module):
                problem = status_problem(status)
                self.assertIsNone(problem, f"{module}: status {status!r} {problem}")

    def test_every_build_step_has_a_row_and_every_row_a_build_step(self) -> None:
        steps = {path.parent.name for path in ACTIONS.glob("*/action.yml")}
        rows = build_step_rows()
        self.assertIn("publish-native-image", steps)
        self.assertEqual(
            sorted(steps - set(rows)),
            [],
            ".github/actions build steps docs/sibling-delta.md has no row for",
        )
        self.assertEqual(
            sorted(set(rows) - steps),
            [],
            "docs/sibling-delta.md rows for build steps .github/actions no longer has",
        )

    def test_every_build_step_status_is_an_allowed_form(self) -> None:
        for step, status in sorted(build_step_rows().items()):
            with self.subTest(step=step):
                problem = status_problem(status)
                self.assertIsNone(problem, f"{step}: status {status!r} {problem}")

    def test_every_test_tool_has_a_row_and_every_row_a_test_tool(self) -> None:
        tools = {path.name for path in TESTS.glob("*.py") if not path.name.startswith("test_")}
        rows = tool_rows()
        self.assertIn("run_tests.py", tools)
        self.assertEqual(
            sorted(tools - set(rows)),
            [],
            "tests/ test tools docs/sibling-delta.md has no row for",
        )
        self.assertEqual(
            sorted(set(rows) - tools),
            [],
            "docs/sibling-delta.md rows for test tools tests/ no longer has",
        )

    def test_every_test_tool_status_is_an_allowed_form(self) -> None:
        for tool, status in sorted(tool_rows().items()):
            with self.subTest(tool=tool):
                problem = status_problem(status)
                self.assertIsNone(problem, f"{tool}: status {status!r} {problem}")

    def test_every_safety_critical_test_has_a_row_and_every_row_a_listed_test(self) -> None:
        # The list is the labeler's, so a test newly marked safety-critical
        # needs a row with no further edit here.
        globs = labeler_globs(LABELER.read_text(encoding="utf-8"))
        listed = safety_critical_tests(globs, TESTS)
        rows = safety_critical_rows()
        self.assertIn("test_security_ai_doc.py", listed)
        self.assertEqual(
            sorted(listed - set(rows)),
            [],
            "tests/test_*.py modules .github/labeler.yml lists as area/safety-critical "
            "that docs/sibling-delta.md has no row for",
        )
        self.assertEqual(
            sorted(set(rows) - listed),
            [],
            "docs/sibling-delta.md safety-critical test rows for files .github/labeler.yml "
            "does not list as area/safety-critical",
        )

    def test_every_safety_critical_test_status_is_an_allowed_form(self) -> None:
        for name, status in sorted(safety_critical_rows().items()):
            with self.subTest(test=name):
                problem = status_problem(status)
                self.assertIsNone(problem, f"{name}: status {status!r} {problem}")

    def test_every_image_build_file_has_a_row_and_every_row_a_file(self) -> None:
        files = image_build_files()
        rows = image_build_rows()
        self.assertIn("build_files/build-image.sh", files)
        self.assertEqual(
            sorted(files - set(rows)),
            [],
            "image build files docs/sibling-delta.md has no row for",
        )
        self.assertEqual(
            sorted(set(rows) - files),
            [],
            "docs/sibling-delta.md rows for image build files the tree no longer has",
        )

    def test_every_image_build_file_status_is_an_allowed_form(self) -> None:
        for path, status in sorted(image_build_rows().items()):
            with self.subTest(path=path):
                problem = status_problem(status)
                self.assertIsNone(problem, f"{path}: status {status!r} {problem}")

    def test_the_last_sister_commit_reviewed_is_recorded(self) -> None:
        self.assertRegex(LEDGER.read_text(encoding="utf-8"), SISTER_COMMIT_RE)


@unittest.skipUnless(os.environ.get(SISTER_ENV), f"{SISTER_ENV} names no sister checkout")
class SameRowsMatchSisterTests(unittest.TestCase):
    def test_every_same_row_is_byte_identical_in_the_sister(self) -> None:
        sister = Path(os.environ[SISTER_ENV])
        self.assertTrue((sister / "ci_tools").is_dir(), f"{sister} is not a sister checkout")
        self.assertEqual(
            same_rows_that_differ(same_row_paths(), REPO_ROOT, sister),
            [],
            "docs/sibling-delta.md says `same` but the sister's copy differs",
        )


@unittest.skipUnless(os.environ.get(ISSUE_STATES_ENV), f"{ISSUE_STATES_ENV} names no issue list")
class PortPendingIssuesOpenTests(unittest.TestCase):
    def test_every_port_pending_row_names_an_open_issue(self) -> None:
        states = json.loads(Path(os.environ[ISSUE_STATES_ENV]).read_text(encoding="utf-8"))
        self.assertTrue(states, "the issue list is empty")
        self.assertEqual(
            port_rows_not_open(port_pending_issues(), states),
            [],
            "docs/sibling-delta.md says `port pending` but the issue it names is not open",
        )


class PortPendingReaderTests(unittest.TestCase):
    def test_reads_the_issue_numbers_of_each_port_pending_row(self) -> None:
        # A page of its own: the real one may rightly have no such row.
        text = "".join(f"\n## {heading}\n" for heading in SECTION_PATHS).replace(
            "\n## Modules\n",
            "\n## Modules\n| `a.py` | same |\n| `b.py` | port pending: #7, #12 |\n",
        )
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "sibling-delta.md"
            page.write_text(text, encoding="utf-8")
            with mock.patch(f"{__name__}.LEDGER", page):
                self.assertEqual(port_pending_issues(), {"ci_tools/b.py": [7, 12]})

    def test_a_closed_or_unknown_issue_is_reported(self) -> None:
        states = [
            {"number": 7, "state": "OPEN"},
            {"number": 8, "state": "CLOSED"},
        ]
        self.assertEqual(
            port_rows_not_open({"b.py": [7, 8], "a.py": [9], "c.py": [7]}, states),
            ["a.py: #9 is not an issue here", "b.py: #8 is CLOSED"],
        )


class SameRowCompareTests(unittest.TestCase):
    def test_every_section_contributes_same_rows(self) -> None:
        paths = same_row_paths()
        for prefix in ("ci_tools/", ".github/actions/", "shared/"):
            with self.subTest(prefix=prefix):
                self.assertTrue(any(path.startswith(prefix) for path in paths))
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue((REPO_ROOT / path).is_file(), path)

    def test_a_changed_or_missing_sister_copy_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as here, tempfile.TemporaryDirectory() as sister:
            here_root, sister_root = Path(here), Path(sister)
            for name, mine, theirs in (
                ("same.py", b"a", b"a"),
                ("changed.py", b"a", b"b"),
                ("missing.py", b"a", None),
            ):
                (here_root / name).write_bytes(mine)
                if theirs is not None:
                    (sister_root / name).write_bytes(theirs)
            self.assertEqual(
                same_rows_that_differ(
                    ["changed.py", "missing.py", "same.py"], here_root, sister_root
                ),
                ["changed.py", "missing.py"],
            )


class LabelerGlobTests(unittest.TestCase):
    """The labeler reader takes one label's globs and ignores the rest."""

    TEXT = """---
# header
'area/safety-critical':
  - changed-files:
      - any-glob-to-any-file:
          # a comment
          - 'ci/defaults.json'
          - 'tests/test_one.py'  # trailing
          - 'tests/test_dir/**'

'area/tests':
  - changed-files:
      - any-glob-to-any-file:
          - 'tests/test_other.py'
"""

    def test_reads_only_the_named_labels_globs(self) -> None:
        self.assertEqual(
            labeler_globs(self.TEXT),
            ["ci/defaults.json", "tests/test_one.py", "tests/test_dir/**"],
        )
        self.assertEqual(labeler_globs(self.TEXT, "area/tests"), ["tests/test_other.py"])
        self.assertEqual(labeler_globs(self.TEXT, "area/none"), [])

    def test_keeps_only_the_test_modules_a_glob_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = Path(tmp)
            for name in ("test_one.py", "test_other.py", "run_tests.py"):
                (tests_dir / name).write_text("", encoding="utf-8")
            self.assertEqual(
                safety_critical_tests(labeler_globs(self.TEXT), tests_dir), {"test_one.py"}
            )
            self.assertEqual(
                safety_critical_tests(["tests/**"], tests_dir), {"test_one.py", "test_other.py"}
            )


class StatusFormTests(unittest.TestCase):
    """The status reader accepts the documented forms and nothing else."""

    def test_allowed_forms(self) -> None:
        for status in (
            "same",
            "differs on purpose: the User-Agent names the repository",
            "only here: the sister has no copy",
            "port pending: #12",
            "port pending: #7, #12",
        ):
            with self.subTest(status=status):
                self.assertIsNone(status_problem(status))

    def test_rejected_forms(self) -> None:
        for status in (
            "",
            "Same",
            "differs",
            "differs on purpose: ",
            "only here: ",
            "port pending: ",
            "port pending: soon",
            "port pending: #12, later",
            "port pending: other/repo#3",
            "port pending: Danathar/zfs-kinoite-complex#7",
        ):
            with self.subTest(status=status):
                self.assertIsNotNone(status_problem(status))


if __name__ == "__main__":
    unittest.main()
