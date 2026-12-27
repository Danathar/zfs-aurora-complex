"""
Script: tests/test_renovate_config.py
What: Runs `renovate.json`'s own regexes against the tracked tree and joins every pin it claims to track to the file that actually holds the pin.
Doing: Compiles each custom manager's `managerFilePatterns` and `matchStrings`, requires exactly one match in the files they select, and cross-checks the captured values against the duplicate copies of the same pin elsewhere in the repository.
Why: Renovate reads this file; nothing in this repository did. A regex that stops matching is not an error to Renovate -- the dependency silently drops off the dashboard while the pin sits in the tree looking tracked.
Goal: Make a renamed key, a reindented value, a moved file, a deleted manager, a dropped group or a second uncoordinated copy of a pin fail here instead of quietly freezing an update.

`renovate.json` is configuration for a third-party service, so its failure mode
is not an exception anywhere: it is silence. Every one of the custom
managers below is a hand-written regex aimed at a hand-written literal in
another file. If `ci/defaults.json` gains two spaces of indentation, or
`DEFAULT_BUILD_CONTAINER_IMAGE` is renamed, or the Chunkah default moves out of
the action input block, the regex matches nothing, Renovate finds no
dependency, and the pin stops being offered for update. The tree still contains
the pin. The dashboard just stops mentioning it, and nobody notices until the
pinned digest is a year old.

So the checks here never restate what the pins are. They execute the config:

  * Each `managerFilePatterns` entry is compiled and resolved against
    `git ls-files`. A pattern that selects no tracked file is a dead manager.
  * Each `matchStrings` regex is run over every file its manager selects and
    must match exactly once. "Exactly" is the load-bearing part in both
    directions: zero means the regex stopped matching, and two means the file
    grew a second copy that Renovate would rewrite together with the first.
  * The captured `currentValue`/`currentDigest` are then joined to the other
    places the same literal is written by hand. The devcontainer digest is in
    two files; Renovate's built-in `github-actions` manager updates the
    workflow copy and the custom manager here updates `ci/defaults.json`. Those
    are two different Renovate updates for one digest, so the package rule that
    groups them into one pull request is held here too (#133): without it each
    half fails tests/test_workflow_build_container.py on its own and neither
    pull request can merge, which is what happened with #76 and #77.

Renovate's regexes are JavaScript-flavoured, so named groups are spelled
`(?<name>...)` rather than Python's `(?P<name>...)`. `js_regex` rewrites just
that spelling and nothing else -- the point is to run the operator's regex, not
a paraphrase of it, so anything beyond the named-group syntax is left alone and
compiles as written or fails the test.

No PyYAML: nothing here needs a YAML parser -- the joins are over literal image
refs and version pins, which are exactly the text these files are grepped for.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import unittest
from pathlib import Path

from tests.test_labeler_config import AUTHORITY_LABELS, AUTHORITY_PREFIXES

REPO_ROOT = Path(__file__).resolve().parent.parent
RENOVATE_JSON = REPO_ROOT / "renovate.json"
DEFAULTS_JSON = REPO_ROOT / "ci" / "defaults.json"
RECHUNK_ACTION = REPO_ROOT / ".github" / "actions" / "rechunk-native-image" / "action.yml"
ARCHITECTURE_DOC = REPO_ROOT / "docs" / "architecture-overview.md"

# Files that write `ruff==<version>` by hand. All of them say what CI installs
# today, so the custom manager must select every one.
RUFF_PIN_FILES = {
    ".github/workflows/test.yml",
    ".github/workflows/nightly-compliance.yml",
    "CONTRIBUTING.md",
}

# Files that write the privileged build container's digest by hand. Renovate's
# built-in github-actions manager owns the workflow copy; the custom
# manager in renovate.json owns the ci/defaults.json copy.
DEVCONTAINER_DIGEST_FILES = {
    ".github/workflows/build.yml",
    "ci/defaults.json",
}

# Every custom manager, keyed by the dependency it declares, mapped to the
# tracked files its managerFilePatterns must select. Set equality against this
# table is what makes deleting a manager fail: a manager that is simply gone
# breaks no regex and matches no file, so nothing else here would notice.
EXPECTED_MANAGERS = {
    "quay.io/coreos/chunkah": {
        ".github/actions/rechunk-native-image/action.yml",
        "docs/architecture-overview.md",
    },
    "openzfs/zfs": {"ci/defaults.json"},
    "ghcr.io/ublue-os/devcontainer": {"ci/defaults.json"},
    "ruff": RUFF_PIN_FILES,
    "sigstore/cosign": {
        ".github/actions/install-signing-tools/action.yml",
        "docs/architecture-overview.md",
    },
    "bootc-dev/bcvk": {".github/workflows/boot-test.yml"},
    "casey/just": {".github/actions/prepare-main-akmods/action.yml"},
    "cosmic-ray": {".github/workflows/test.yml", "CONTRIBUTING.md"},
}


# The two dependencies Renovate produces for the build container digest, as
# packageRules see them. The workflow copy comes from the built-in
# github-actions manager, which reads a job's `container: image:` as a docker
# dependency of depType "container"; a digest-only reference has no tag, so it
# has no currentValue. The ci/defaults.json copy comes from the custom regex
# manager, which has no depType and takes its currentValue from
# currentValueTemplate. A digest bump is updateType "digest" for both.
# Same shapes as in zfs-kinoite-complex's copy of this file.
DEVCONTAINER_DEPENDENCIES = (
    {
        "manager": "github-actions",
        "fileName": ".github/workflows/build.yml",
        "packageName": "ghcr.io/ublue-os/devcontainer",
        "depName": "ghcr.io/ublue-os/devcontainer",
        "datasource": "docker",
        "depType": "container",
        "currentValue": None,
        "updateType": "digest",
    },
    {
        "manager": "custom.regex",
        "fileName": "ci/defaults.json",
        "packageName": "ghcr.io/ublue-os/devcontainer",
        "depName": "ghcr.io/ublue-os/devcontainer",
        "datasource": "docker",
        "depType": None,
        "currentValue": "latest",
        "updateType": "digest",
    },
)

# The one group every minor, patch and digest update goes into, so there is
# one Renovate PR a week, which merges itself once CI is green. The
# dependencies below are the shapes Renovate offered in the week of 2026-10-26,
# as packageRules see them, plus the updates the group must leave alone. The
# devcontainer copies above belong to the group too.
WEEKLY_GROUP = "weekly dependency updates"

WEEKLY_DEPENDENCIES = (
    {
        "manager": "github-actions",
        "fileName": ".github/workflows/build.yml",
        "packageName": "actions/checkout",
        "depName": "actions/checkout",
        "datasource": "github-tags",
        "depType": "action",
        "currentValue": "v7.0.1",
        "updateType": "minor",
    },
    *(
        {
            "manager": "custom.regex",
            "fileName": name,
            "packageName": "ruff",
            "depName": "ruff",
            "datasource": "pypi",
            "depType": None,
            "currentValue": "0.17.1",
            "updateType": "patch",
        }
        for name in sorted(RUFF_PIN_FILES)
    ),
)

# A cosign minor or major bump waits for the owner and a patch bump goes to the hive (owner decision,
# 2026-11-30). Renovate automerges a group only when every update in it may automerge, so cosign
# gets its own PR instead of holding back the week's group. It comes from
# the github-actions manager reading cosign-installer's `cosign-release` input, which it reports as
# depType "uses-with".
COSIGN_DEPENDENCIES = (
    {
        "manager": "github-actions",
        "fileName": ".github/actions/install-signing-tools/action.yml",
        "packageName": "sigstore/cosign",
        "depName": "sigstore/cosign",
        "datasource": "github-releases",
        "depType": "uses-with",
        "currentValue": "v3.1.3",
        "updateType": "patch",
    },
)

# The cosign update types that have their own rule: minor and major wait for the owner, patch goes
# to the hive.
COSIGN_UPDATE_TYPES = ("major", "minor", "patch")

UNGROUPED_DEPENDENCIES = (
    *COSIGN_DEPENDENCIES,
    {
        "manager": "custom.regex",
        "fileName": "ci/defaults.json",
        "packageName": "openzfs/zfs",
        "depName": "openzfs/zfs",
        "datasource": "github-releases",
        "depType": None,
        "currentValue": "2.4",
        "updateType": "minor",
    },
    {
        "manager": "custom.regex",
        "fileName": ".github/actions/rechunk-native-image/action.yml",
        "packageName": "quay.io/coreos/chunkah",
        "depName": "quay.io/coreos/chunkah",
        "datasource": "docker",
        "depType": None,
        "currentValue": "v0.7.0",
        "updateType": "patch",
    },
    {
        "manager": "github-actions",
        "fileName": ".github/workflows/build.yml",
        "packageName": "actions/checkout",
        "depName": "actions/checkout",
        "datasource": "github-tags",
        "depType": "action",
        "currentValue": "v7.0.1",
        "updateType": "major",
    },
)

# packageRules match keys this file knows how to evaluate, mapped to the
# dependency field each one reads.
RULE_MATCH_FIELDS = {
    "matchPackageNames": "packageName",
    "matchDepNames": "depName",
    "matchManagers": "manager",
    "matchFileNames": "fileName",
    "matchDatasources": "datasource",
    "matchDepTypes": "depType",
    "matchUpdateTypes": "updateType",
    "matchCurrentValue": "currentValue",
}


def pattern_matches(pattern: str, value: str | None) -> bool:
    """One Renovate match pattern: `/regex/`, a glob, or an exact string."""
    if value is None:
        return False
    if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
        return js_regex(pattern[1:-1]).search(value) is not None
    return fnmatch.fnmatchcase(value, pattern)


def patterns_match(patterns: list[str] | str, value: str | None) -> bool:
    """A list of patterns: any positive one matches and no `!` one does."""
    if isinstance(patterns, str):
        patterns = [patterns]
    positive = [pattern for pattern in patterns if not pattern.startswith("!")]
    negative = [pattern[1:] for pattern in patterns if pattern.startswith("!")]
    if positive and not any(pattern_matches(pattern, value) for pattern in positive):
        return False
    return not any(pattern_matches(pattern, value) for pattern in negative)


def resolve_package_rules(rules: list[dict], dependency: dict) -> dict:
    """Apply every rule whose match keys all match, in order; later values win."""
    settings: dict = {}
    for rule in rules:
        keys = [key for key in rule if key.startswith(("match", "exclude"))]
        unknown = sorted(set(keys) - set(RULE_MATCH_FIELDS))
        if unknown:
            raise AssertionError(f"packageRule uses unmodelled match keys {unknown}: {rule}")
        if all(patterns_match(rule[key], dependency[RULE_MATCH_FIELDS[key]]) for key in keys):
            settings.update({key: value for key, value in rule.items() if key not in keys})
    return settings


def js_regex(pattern: str) -> re.Pattern[str]:
    """Compile a Renovate (JavaScript) regex under Python's `re`.

    Only the named-group spelling differs for the patterns this repository
    uses: JavaScript writes `(?<name>...)`, Python writes `(?P<name>...)`.
    Lookbehind (`(?<=`, `(?<!`) shares the prefix and must not be rewritten.
    """
    return re.compile(re.sub(r"\(\?<(?![=!])", "(?P<", pattern))


def file_pattern(pattern: str) -> re.Pattern[str]:
    """Compile one `managerFilePatterns` entry.

    Renovate accepts either a glob or a `/regex/` string here. Every entry in
    this repository uses the regex form, and that is asserted rather than
    guessed: a glob silently reaching a different set of files is precisely the
    drift these tests exist to catch.
    """
    if not (pattern.startswith("/") and pattern.endswith("/") and len(pattern) > 2):
        raise AssertionError(f"managerFilePatterns entry is not in /regex/ form: {pattern!r}")
    return js_regex(pattern[1:-1])


def tracked_files() -> list[str]:
    result = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [name for name in result.stdout.split("\n") if name]


def read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def load_config() -> dict:
    return json.loads(RENOVATE_JSON.read_text(encoding="utf-8"))


def managers_by_dep(config: dict) -> dict[str, dict]:
    by_dep: dict[str, dict] = {}
    for manager in config["customManagers"]:
        dep = manager["depNameTemplate"]
        if dep in by_dep:
            raise AssertionError(f"two custom managers declare depNameTemplate {dep!r}")
        by_dep[dep] = manager
    return by_dep


def selected_files(manager: dict, tracked: list[str]) -> set[str]:
    patterns = [file_pattern(entry) for entry in manager["managerFilePatterns"]]
    return {name for name in tracked if any(pattern.search(name) for pattern in patterns)}


def captures(manager: dict, name: str) -> list[dict[str, str | None]]:
    """Every match of every matchString of `manager` in tracked file `name`."""
    found: list[dict[str, str | None]] = []
    text = read(name)
    for match_string in manager["matchStrings"]:
        found.extend(match.groupdict() for match in js_regex(match_string).finditer(text))
    return found


def sole_capture(manager: dict, name: str) -> dict[str, str | None]:
    found = captures(manager, name)
    if len(found) != 1:
        raise AssertionError(
            f"{manager['depNameTemplate']}: expected exactly one match in {name}, got {len(found)}"
        )
    return found[0]


class CustomManagerTests(unittest.TestCase):
    """The regex managers must select real files and match them exactly once."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.tracked = tracked_files()
        cls.managers = managers_by_dep(cls.config)

    def test_the_set_of_tracked_dependencies_is_the_expected_one(self) -> None:
        """A deleted manager breaks nothing and matches nothing, so name them all here."""
        self.assertEqual(set(self.managers), set(EXPECTED_MANAGERS))

    def test_every_manager_selects_the_tracked_files_it_is_aimed_at(self) -> None:
        """A pattern that resolves to no tracked file is a manager that does nothing."""
        for dep, expected in EXPECTED_MANAGERS.items():
            with self.subTest(dep=dep):
                self.assertEqual(selected_files(self.managers[dep], self.tracked), expected)

    def test_every_manager_declares_a_regex_type_and_a_datasource(self) -> None:
        for dep, manager in self.managers.items():
            with self.subTest(dep=dep):
                self.assertEqual(manager["customType"], "regex")
                self.assertTrue(manager["datasourceTemplate"])
                self.assertTrue(manager["description"].strip())

    def test_every_matchstring_matches_its_file_exactly_once(self) -> None:
        """Zero matches means the pin went untracked; two means one bump would rewrite both."""
        for dep, expected in EXPECTED_MANAGERS.items():
            for name in expected:
                with self.subTest(dep=dep, file=name):
                    self.assertEqual(len(captures(self.managers[dep], name)), 1)

    def test_every_manager_captures_a_version_or_a_digest(self) -> None:
        """Renovate has nothing to compare against if neither group is captured."""
        for dep, expected in EXPECTED_MANAGERS.items():
            for name in expected:
                with self.subTest(dep=dep, file=name):
                    groups = sole_capture(self.managers[dep], name)
                    self.assertTrue(
                        groups.get("currentValue") or groups.get("currentDigest"),
                        f"{dep} in {name} captured neither currentValue nor currentDigest",
                    )

    def test_a_digest_only_manager_names_the_tag_whose_digest_it_follows(self) -> None:
        """Renovate needs currentValueTemplate when the ref carries no version to read."""
        for dep, expected in EXPECTED_MANAGERS.items():
            for name in expected:
                groups = sole_capture(self.managers[dep], name)
                if groups.get("currentValue"):
                    continue
                with self.subTest(dep=dep, file=name):
                    self.assertTrue(
                        self.managers[dep].get("currentValueTemplate"),
                        f"{dep} captures only a digest but names no currentValueTemplate",
                    )


class PinJoinTests(unittest.TestCase):
    """What each manager captures, joined to the other hand-written copies of it."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.tracked = tracked_files()
        cls.managers = managers_by_dep(cls.config)
        cls.defaults = json.loads(DEFAULTS_JSON.read_text(encoding="utf-8"))

    def test_the_devcontainer_digest_is_one_digest_in_both_files(self) -> None:
        """Two different mechanisms update these copies; they must land on one digest."""
        found: dict[str, set[str]] = {}
        for name in self.tracked:
            digests = set(
                re.findall(
                    r"ghcr\.io/ublue-os/devcontainer@(sha256:[0-9a-f]{64})",
                    read(name),
                )
            )
            if digests:
                found[name] = digests
        self.assertEqual(set(found), DEVCONTAINER_DIGEST_FILES)
        self.assertEqual(
            {digest for digests in found.values() for digest in digests},
            {self.defaults["DEFAULT_BUILD_CONTAINER_IMAGE"].split("@", 1)[1]},
        )

    def test_the_devcontainer_manager_captures_the_digest_defaults_json_holds(self) -> None:
        groups = sole_capture(self.managers["ghcr.io/ublue-os/devcontainer"], "ci/defaults.json")
        self.assertEqual(
            groups["currentDigest"],
            self.defaults["DEFAULT_BUILD_CONTAINER_IMAGE"].split("@", 1)[1],
        )

    def test_the_build_container_is_digest_pinned_not_tag_pinned(self) -> None:
        """The manager captures a digest, which is only meaningful if the ref has one."""
        self.assertRegex(self.defaults["DEFAULT_BUILD_CONTAINER_IMAGE"], r"@sha256:[0-9a-f]{64}$")

    def test_the_chunkah_manager_captures_the_action_input_default(self) -> None:
        groups = sole_capture(
            self.managers["quay.io/coreos/chunkah"],
            RECHUNK_ACTION.relative_to(REPO_ROOT).as_posix(),
        )
        default = re.search(
            r"default:\s*(quay\.io/coreos/chunkah:\S+)",
            RECHUNK_ACTION.read_text(encoding="utf-8"),
        )
        self.assertIsNotNone(default, "the rechunk action declares no chunkah default")
        self.assertEqual(
            default.group(1),
            f"quay.io/coreos/chunkah:{groups['currentValue']}@{groups['currentDigest']}",
        )

    def test_the_zfs_manager_captures_the_configured_minor_line(self) -> None:
        groups = sole_capture(self.managers["openzfs/zfs"], "ci/defaults.json")
        self.assertEqual(groups["currentValue"], self.defaults["DEFAULT_ZFS_MINOR_VERSION"])

    def test_the_zfs_extract_template_reads_the_tags_this_repo_parses(self) -> None:
        """Two hand-written regexes over one upstream naming scheme, run against it.

        `ci_tools/zfs_release.py` decides which upstream tags are releases;
        `extractVersionTemplate` decides which part of a tag Renovate compares.
        A template narrowed to three components would extract nothing from the
        real tags and the minor line would stop being offered.
        """
        from ci_tools.zfs_release import RELEASE_TAG_RE

        template = js_regex(self.managers["openzfs/zfs"]["extractVersionTemplate"])
        minor = self.defaults["DEFAULT_ZFS_MINOR_VERSION"]
        for patch in ("0", "3", "11"):
            tag = f"zfs-{minor}.{patch}"
            with self.subTest(tag=tag):
                self.assertIsNotNone(RELEASE_TAG_RE.match(tag))
                extracted = template.search(tag)
                self.assertIsNotNone(extracted, f"extractVersionTemplate misses {tag}")
                self.assertEqual(extracted.group("version"), minor)

    def test_every_ruff_pin_in_the_tree_is_a_known_copy(self) -> None:
        """A new copy has to be added to the manager, not silently left to go stale."""
        found = {name for name in self.tracked if re.search(r"ruff==\d+\.\d+\.\d+", read(name))}
        self.assertEqual(found, RUFF_PIN_FILES)

    def test_the_ruff_pins_all_name_one_version(self) -> None:
        """Renovate updates these copies together, and they must name one version."""
        versions = {
            name: set(re.findall(r"ruff==(\d+\.\d+\.\d+)", read(name)))
            for name in sorted(RUFF_PIN_FILES)
        }
        self.assertEqual(len({v for values in versions.values() for v in values}), 1, versions)

    def test_the_ruff_manager_captures_the_version_test_yml_installs(self) -> None:
        groups = sole_capture(self.managers["ruff"], ".github/workflows/test.yml")
        installed = set(re.findall(r"ruff==(\d+\.\d+\.\d+)", read(".github/workflows/test.yml")))
        self.assertEqual({groups["currentValue"]}, installed)

    def test_every_cosmic_ray_copy_names_one_version(self) -> None:
        """Renovate updates these copies together, and they must name one version."""
        versions = {
            name: sole_capture(self.managers["cosmic-ray"], name)["currentValue"]
            for name in sorted(EXPECTED_MANAGERS["cosmic-ray"])
        }
        self.assertEqual(len(set(versions.values())), 1, versions)


# A release download in a workflow or composite action. `repo` and `tag` are
# optional so that a URL built from variables, or one following `latest`, is
# still found and then refused rather than skipped.
RELEASE_DOWNLOAD_RE = re.compile(
    r"(?:github\.com/(?P<repo>[\w.-]+/[\w.-]+)/)?releases/(?:latest/)?"
    r"download(?:/(?P<tag>[^/\s\"']+))?|gh release download"
)


def unread_downloads(managers: dict[str, dict], name: str, text: str) -> list[str]:
    """The release downloads in `text` whose version and checksum no manager reads.

    A download is read when the manager named for its repository selects the
    file, matches once per download of that repository, and captures a checksum
    and the version the URL asks for, written out or through a variable.
    """
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    downloads = list(RELEASE_DOWNLOAD_RE.finditer(code))
    repos = [download.group("repo") for download in downloads]
    unread = []
    for download in downloads:
        repo, tag = download.group("repo"), download.group("tag")
        manager = managers.get(repo)
        pins = []
        if (
            manager
            and manager["datasourceTemplate"] == "github-release-attachments"
            and selected_files(manager, [name])
        ):
            pins = [
                match.groupdict()
                for match_string in manager["matchStrings"]
                for match in js_regex(match_string).finditer(code)
            ]
        spellings = set()
        for pin in pins:
            version = pin.get("currentValue")
            if not (version and pin.get("currentDigest")):
                continue
            spellings.add(version)
            for variable in re.findall(rf'(\w+): "{re.escape(version)}"', code):
                spellings.add(f"${{{variable}}}")
        if len(pins) != repos.count(repo) or tag not in spellings:
            unread.append(f"{name}: {download.group(0)}")
    return unread


class ReleaseDownloadTests(unittest.TestCase):
    """A downloaded release that no manager reads stays at its version until someone remembers."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.managers = managers_by_dep(load_config())

    def test_every_release_download_has_a_manager_for_its_version_and_checksum(self) -> None:
        unread = []
        for name in tracked_files():
            if name.startswith((".github/workflows/", ".github/actions/")):
                unread.extend(unread_downloads(self.managers, name, read(name)))
        self.assertEqual(unread, [], "no renovate.json manager reads these downloads")

    def test_a_download_no_manager_reads_is_reported(self) -> None:
        name = ".github/workflows/boot-test.yml"
        url = "https://github.com/bootc-dev/bcvk/releases/download"
        digest = "a" * 64
        pinned = f'{url}/v1.2.3/bcvk-x86_64-unknown-linux-gnu.tar.gz\n echo "{digest}  f"\n'
        self.assertEqual(unread_downloads(self.managers, name, pinned), [])
        cases = {
            "another repository": "https://github.com/o/r/releases/download/v1.2.3/r.tar.gz\n",
            "no checksum": f"{url}/v1.2.3/bcvk-x86_64-unknown-linux-gnu.tar.gz\n",
            "second, unpinned copy": pinned + f"{url}/v1.2.3/other.tar.gz\n",
            "latest": "https://github.com/o/r/releases/latest/download/r.tar.gz\n",
            "variable repository": "https://github.com/${REPO}/releases/download/v1/r\n",
            "gh": "gh release download v1.2.3 --repo o/r\n",
        }
        for label, text in cases.items():
            with self.subTest(label):
                self.assertNotEqual(unread_downloads(self.managers, name, text), [])
        with self.subTest("a file the manager does not select"):
            self.assertNotEqual(
                unread_downloads(self.managers, ".github/workflows/test.yml", pinned), []
            )


class PackageRuleTests(unittest.TestCase):
    """The rules that decide what may merge itself, what moves together, and what is untracked."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.rules = cls.config["packageRules"]
        cls.managers = managers_by_dep(cls.config)

    def test_automerge_is_on_only_for_non_major_updates_in_one_rule(self) -> None:
        """AGENTS.md section 9 pre-approves patch, minor, digest and pin updates; majors stay manual."""
        self.assertNotIn("automerge", self.config)
        on = [rule for rule in self.rules if rule.get("automerge") is True]
        self.assertEqual(len(on), 1, on)
        self.assertEqual(
            set(on[0]["matchUpdateTypes"]), {"minor", "patch", "digest", "pin", "pinDigest"}
        )
        # No narrowing key: every dependency's non-major update is covered, and later rules
        # are what turn it back off.
        self.assertEqual(set(on[0]), {"description", "automerge", "matchUpdateTypes"})
        self.assertIs(self.rules[0], on[0], "a later rule must be able to turn automerge back off")

    def test_renovate_merges_through_its_own_pr_merge_not_githubs_auto_merge(self) -> None:
        """GitHub's native auto-merge was ruled out: it waited for code owner review (off since 2026-11-23) and ignored the bypass."""
        self.assertIs(self.config["platformAutomerge"], False)
        self.assertEqual(self.config["automergeType"], "pr")
        for rule in self.rules:
            with self.subTest(rule=rule["description"][:60]):
                self.assertNotIn("platformAutomerge", rule)
                self.assertNotIn("automergeType", rule)

    def test_a_major_update_never_automerges(self) -> None:
        for dependency in (*WEEKLY_DEPENDENCIES, *DEVCONTAINER_DEPENDENCIES, *UNGROUPED_DEPENDENCIES):
            major = {**dependency, "updateType": "major"}
            with self.subTest(dependency=dependency["packageName"]):
                self.assertIsNot(resolve_package_rules(self.rules, major).get("automerge"), True)

    def test_openzfs_and_cosign_updates_never_automerge(self) -> None:
        """Renovate itself never merges these; cosign patch goes to the hive by label instead."""
        openzfs = [dep for dep in UNGROUPED_DEPENDENCIES if dep["packageName"] == "openzfs/zfs"]
        self.assertEqual(len(openzfs), 1)
        for dependency in openzfs:
            for update_type in ("minor", "patch", "digest", "pin", "pinDigest"):
                with self.subTest(dependency=dependency["packageName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertIs(settings.get("automerge"), False)
        for dependency in COSIGN_DEPENDENCIES:
            for update_type in COSIGN_UPDATE_TYPES:
                with self.subTest(dependency=dependency["packageName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertIs(settings.get("automerge"), False)

    def test_github_actions_releases_wait_three_days(self) -> None:
        """Non-major action updates merge without the owner; the wait is the window to catch a bad release."""
        ages = [
            rule
            for rule in self.rules
            if "minimumReleaseAge" in rule and "matchManagers" in rule
        ]
        self.assertEqual(len(ages), 1)
        self.assertEqual(ages[0].get("matchManagers"), ["github-actions"])
        self.assertEqual(ages[0]["minimumReleaseAge"], "3 days")
        self.assertNotIn("minimumReleaseAge", self.config)

    def test_downloaded_tool_releases_wait_three_days(self) -> None:
        """No pull request run executes these binaries, so green CI says nothing about them."""
        for name in ("casey/just", "bootc-dev/bcvk"):
            manager = managers_by_dep(self.config)[name]
            for update_type in ("major", "minor", "patch", "digest"):
                with self.subTest(dependency=name, update_type=update_type):
                    dependency = {
                        "manager": "custom.regex",
                        "fileName": min(EXPECTED_MANAGERS[name]),
                        "packageName": name,
                        "depName": name,
                        "datasource": manager["datasourceTemplate"],
                        "updateType": update_type,
                    }
                    settings = resolve_package_rules(self.rules, dependency)
                    self.assertEqual(settings.get("minimumReleaseAge"), "3 days")

    def test_cosign_and_its_installer_wait_seven_days(self) -> None:
        """Aurora is production and takes a new cosign release a week after it ships.

        zfs-kinoite-complex is the test box and takes it sooner, so a bad release shows up there
        first (owner decision, 2026-11-30). The rule comes after the three-day GitHub Actions
        rule so it wins for the installer action, which that rule also matches.
        """
        installer = {
            "manager": "github-actions",
            "fileName": ".github/actions/install-signing-tools/action.yml",
            "packageName": "sigstore/cosign-installer",
            "depName": "sigstore/cosign-installer",
            "datasource": "github-tags",
            "depType": "action",
            "currentValue": "v4.1.2",
            "updateType": "patch",
        }
        for dependency in (*COSIGN_DEPENDENCIES, installer):
            for update_type in ("major", "minor", "patch", "digest", "pin", "pinDigest"):
                with self.subTest(dependency=dependency["packageName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertEqual(settings.get("minimumReleaseAge"), "7 days")

    def test_the_build_container_has_no_release_age_wait(self) -> None:
        """Its digest updates have no release date, so a wait would stop the PR ever opening."""
        for dependency in DEVCONTAINER_DEPENDENCIES:
            with self.subTest(fileName=dependency["fileName"]):
                settings = resolve_package_rules(self.rules, dependency)
                self.assertNotIn("minimumReleaseAge", settings)

    def test_no_other_identity_can_ride_renovates_bypass(self) -> None:
        """A commit listed here would merge under Renovate's bypass without owner review."""
        self.assertNotIn("gitIgnoredAuthors", self.config)

    def test_every_rule_says_why_it_exists(self) -> None:
        for index, rule in enumerate(self.rules):
            with self.subTest(index=index):
                self.assertTrue(rule.get("description", "").strip())

    def test_pin_and_pindigest_updates_automerge(self) -> None:
        matching = [
            rule
            for rule in self.rules
            if {"pin", "pinDigest"} <= set(rule.get("matchUpdateTypes", [])) and "automerge" in rule
        ]
        self.assertEqual(len(matching), 1, "no single rule covers both pin and pinDigest")
        self.assertIs(matching[0]["automerge"], True)

    def test_every_matchpackagenames_rule_names_a_dependency_a_manager_actually_produces(
        self,
    ) -> None:
        """`matchPackageNames` is matched exactly; a near-miss name silences the rule."""
        matching = [
            rule
            for rule in self.rules
            if "matchPackageNames" in rule
            and rule.get("groupName") != WEEKLY_GROUP
            and "minimumReleaseAge" not in rule
        ]
        expected = {
            "openzfs/zfs",
            "sigstore/cosign",
            "ghcr.io/ublue-os/devcontainer",
            "bootc-dev/bcvk",
            "cosmic-ray",
        }
        seen = {tuple(rule["matchPackageNames"]) for rule in matching}
        self.assertEqual(seen, {(name,) for name in expected})
        for rule in matching:
            with self.subTest(rule=rule["description"][:60]):
                self.assertIn(rule["matchPackageNames"][0], self.managers)

    def test_an_openzfs_minor_line_bump_is_never_automerged(self) -> None:
        """A new line can activate pool features the previous image cannot import."""
        matching = [rule for rule in self.rules if rule.get("matchPackageNames") == ["openzfs/zfs"]]
        self.assertEqual(len(matching), 1)
        self.assertIn("automerge", matching[0])
        self.assertIs(matching[0]["automerge"], False)

    def test_a_cosign_bump_is_never_automerged(self) -> None:
        """The doc's compatibility claims were checked against the pinned version.

        Renovate never merges a cosign bump of any size. A minor or major bump waits for the
        owner (`hold`); a patch bump goes to the hive (`hive-review`).
        """
        matching = [
            rule
            for rule in self.rules
            if rule.get("matchPackageNames") == ["sigstore/cosign"] and "automerge" in rule
        ]
        self.assertEqual(len(matching), 2)
        for rule in matching:
            self.assertIs(rule["automerge"], False)
        self.assertEqual(
            [(rule["matchUpdateTypes"], rule["labels"]) for rule in matching],
            [(["minor", "major"], ["hold"]), (["patch"], ["hive-review"])],
        )

    def test_every_rule_that_turns_automerge_off_also_holds_the_pr(self) -> None:
        """`automerge: false` only governs Renovate; the hive's own merge path never reads it.

        The hive merges a green Renovate PR itself unless the PR carries a hold label, and
        `hold` is the one it never merges and never removes. A rule that stops Renovate
        without also setting that label leaves the hive free to merge what the rule meant to
        keep for the owner.
        """
        off = [rule for rule in self.rules if rule.get("automerge") is False]
        self.assertEqual(
            {tuple(rule["matchPackageNames"]) for rule in off},
            {("openzfs/zfs",), ("sigstore/cosign",), ("cosmic-ray",)},
        )
        # The exceptions are a cosign patch bump (owner decision, 2026-11-30) and a
        # cosmic-ray bump: `hive-review` lets the hive merge it once CI is green.
        for rule in off:
            with self.subTest(rule=rule["description"][:60]):
                if rule.get("labels") == ["hive-review"]:
                    self.assertIn(
                        rule["matchPackageNames"], (["sigstore/cosign"], ["cosmic-ray"])
                    )
                    self.assertEqual(rule.get("labels"), ["hive-review"])
                    self.assertIn("hive", rule["description"])
                else:
                    self.assertEqual(rule.get("labels"), ["hold"])
                    self.assertIn("hold", rule["description"])

    def test_openzfs_prs_carry_hold_and_never_hive_review(self) -> None:
        """Every update type, major included: only the owner lifts the hold."""
        dependencies = [dep for dep in UNGROUPED_DEPENDENCIES if dep["packageName"] == "openzfs/zfs"]
        self.assertEqual(len(dependencies), 1)
        for dependency in dependencies:
            for update_type in ("major", "minor", "patch", "digest", "pin", "pinDigest"):
                with self.subTest(dependency=dependency["packageName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertEqual(settings.get("labels"), ["hold"])

    def test_cosign_minor_and_major_prs_carry_hold_and_never_hive_review(self) -> None:
        """Only the owner lifts the hold on a cosign minor or major bump."""
        for dependency in COSIGN_DEPENDENCIES:
            for update_type in ("minor", "major"):
                with self.subTest(update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertIs(settings.get("automerge"), False)
                    self.assertEqual(settings.get("labels"), ["hold"])

    def test_a_cosign_patch_pr_goes_to_the_hive_and_carries_no_hold(self) -> None:
        """Owner decision, 2026-11-30: Renovate does not merge it, the hive does once CI is green."""
        for dependency in COSIGN_DEPENDENCIES:
            settings = resolve_package_rules(self.rules, {**dependency, "updateType": "patch"})
            self.assertIs(settings.get("automerge"), False)
            self.assertEqual(settings.get("labels"), ["hive-review"])
            self.assertNotIn("hold", settings.get("labels", []))
            self.assertNotEqual(settings.get("groupName"), WEEKLY_GROUP)

    def test_a_cosmic_ray_update_goes_to_the_hive_in_its_own_pr(self) -> None:
        """CI on the update's own PR does not run the new release, so Renovate must not merge it."""
        for name in sorted(EXPECTED_MANAGERS["cosmic-ray"]):
            dependency = {
                "manager": "custom.regex",
                "fileName": name,
                "packageName": "cosmic-ray",
                "depName": "cosmic-ray",
                "datasource": "pypi",
                "depType": None,
                "currentValue": "8.7.0",
            }
            for update_type in ("minor", "patch"):
                with self.subTest(file=name, update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertIs(settings.get("automerge"), False)
                    self.assertEqual(settings.get("labels"), ["hive-review"])
                    self.assertNotEqual(settings.get("groupName"), WEEKLY_GROUP)

    def test_routine_updates_carry_hive_review(self) -> None:
        """The hive's opt-in label, so it merges a green routine update right away."""
        every = (
            *WEEKLY_DEPENDENCIES,
            *DEVCONTAINER_DEPENDENCIES,
            *(dep for dep in UNGROUPED_DEPENDENCIES if dep["updateType"] != "major"),
        )
        held = {"openzfs/zfs", "sigstore/cosign"}
        checked = 0
        for dependency in every:
            if dependency["packageName"] in held:
                continue
            for update_type in ("minor", "patch", "digest", "pin", "pinDigest"):
                with self.subTest(dependency=dependency["packageName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertEqual(settings.get("labels"), ["hive-review"])
                    checked += 1
        self.assertGreater(checked, 0)

    def test_a_major_update_never_carries_hive_review(self) -> None:
        for dependency in (*WEEKLY_DEPENDENCIES, *DEVCONTAINER_DEPENDENCIES, *UNGROUPED_DEPENDENCIES):
            major = {**dependency, "updateType": "major"}
            with self.subTest(dependency=dependency["packageName"]):
                labels = resolve_package_rules(self.rules, major).get("labels") or []
                self.assertNotIn("hive-review", labels)

    def test_labels_are_set_only_by_the_routine_openzfs_cosign_and_cosmic_ray_rules(self) -> None:
        """`labels` replaces, so the routine rule must come first for `hold` to win."""
        labelled = [(index, rule) for index, rule in enumerate(self.rules) if "labels" in rule]
        self.assertNotIn("labels", self.config)
        self.assertNotIn("addLabels", self.config)
        self.assertEqual(
            [rule["labels"] for _, rule in labelled],
            [["hive-review"], ["hold"], ["hold"], ["hive-review"], ["hive-review"]],
        )
        routine = labelled[0][1]
        self.assertEqual(
            set(routine), {"description", "labels", "matchUpdateTypes"}, "no narrowing key"
        )
        self.assertEqual(
            set(routine["matchUpdateTypes"]), {"minor", "patch", "digest", "pin", "pinDigest"}
        )
        self.assertEqual(
            [rule.get("matchPackageNames") for _, rule in labelled[1:]],
            [["openzfs/zfs"], ["sigstore/cosign"], ["sigstore/cosign"], ["cosmic-ray"]],
        )
        for rule in self.rules:
            self.assertNotIn("addLabels", rule, "addLabels would stack a label onto hold")

    def test_both_kinds_of_devcontainer_digest_update_move_in_one_pr(self) -> None:
        """Two managers update the two copies; only a shared group puts them in one PR.

        Each half alone fails test_container_literals_match_the_checked_in_default,
        so two PRs for one bump could never merge (#76 and #77). The rule must
        reach both managers, so it may not narrow itself to one manager or file.
        """
        matching = [
            rule
            for rule in self.rules
            if rule.get("matchPackageNames") == ["ghcr.io/ublue-os/devcontainer"]
        ]
        self.assertEqual(len(matching), 1)
        self.assertTrue(matching[0].get("groupName", "").strip())
        for narrowing in ("matchManagers", "matchFileNames", "matchDepTypes", "matchUpdateTypes"):
            with self.subTest(key=narrowing):
                self.assertNotIn(narrowing, matching[0])
        # A shared group is not enough: a setting only one copy gets, such as a release-age
        # wait, holds that copy back while the other moves, and the group's PR splits the pin.
        resolved = [resolve_package_rules(self.rules, copy) for copy in DEVCONTAINER_DEPENDENCIES]
        for settings in resolved:
            settings.pop("description", None)
        self.assertEqual(resolved[0], resolved[1])

    def test_the_weekly_group_gathers_every_minor_patch_and_digest_update(self) -> None:
        """One Renovate PR a week, instead of one per dependency, and it merges itself.

        Renovate automerges a group only when every update in it may automerge, so one update
        in the group with automerge off would hold the whole week's PR for the owner.
        """
        for dependency in (*WEEKLY_DEPENDENCIES, *DEVCONTAINER_DEPENDENCIES):
            with self.subTest(dependency=f"{dependency['packageName']} in {dependency['fileName']}"):
                settings = resolve_package_rules(self.rules, dependency)
                self.assertEqual(settings.get("groupName"), WEEKLY_GROUP)
                self.assertIsNot(settings.get("enabled"), False)
                self.assertIs(settings.get("automerge"), True)

    def test_the_weekly_group_leaves_out_the_updates_that_stay_on_their_own(self) -> None:
        """An OpenZFS line is a decision, a cosign bump gets its own PR (the owner for minor and
        major, the hive for patch), Chunkah needs no owner, and a major stays apart."""
        for dependency in UNGROUPED_DEPENDENCIES:
            with self.subTest(dependency=f"{dependency['packageName']} {dependency['updateType']}"):
                settings = resolve_package_rules(self.rules, dependency)
                self.assertNotEqual(settings.get("groupName"), WEEKLY_GROUP)

    def test_the_weekly_group_leaves_out_only_dependencies_a_manager_produces(self) -> None:
        """A near-miss name after `!` would quietly pull that dependency into the group."""
        matching = [rule for rule in self.rules if rule.get("groupName") == WEEKLY_GROUP]
        self.assertEqual(len(matching), 1)
        names = matching[0]["matchPackageNames"]
        self.assertTrue(all(name.startswith("!") for name in names), names)
        self.assertEqual(
            {name[1:] for name in names},
            {"openzfs/zfs", "quay.io/coreos/chunkah", "sigstore/cosign", "cosmic-ray"},
        )
        for name in names:
            with self.subTest(name=name):
                self.assertIn(name[1:], self.managers)

    def test_the_rule_resolver_refuses_a_match_key_it_does_not_model(self) -> None:
        """A rule keyed on something new must be modelled, not read as matching."""
        rule = {"matchJsonata": ["true"], "groupName": "x"}
        with self.assertRaises(AssertionError):
            resolve_package_rules([rule], DEVCONTAINER_DEPENDENCIES[0])

    def test_the_dockerfile_manager_is_disabled_outright(self) -> None:
        """`enabled` must be present and false -- an absent key is not a disabled manager."""
        matching = [rule for rule in self.rules if rule.get("matchManagers") == ["dockerfile"]]
        self.assertEqual(len(matching), 1)
        self.assertIn("enabled", matching[0])
        self.assertIs(matching[0]["enabled"], False)

    def test_the_disabled_dockerfile_rule_describes_a_containerfile_that_exists(self) -> None:
        """The rule's reason is that this repo's own resolver supplies the base image."""
        args = set(re.findall(r"^ARG\s+([A-Z_]+)=", read("Containerfile"), re.MULTILINE))
        self.assertIn("BASE_IMAGE", args)
        self.assertIn("DEFAULT_BASE_IMAGE", read("ci_tools/resolve_build_inputs.py"))

    def test_a_docker_match_with_no_digest_is_exempt_from_digest_pinning(self) -> None:
        """`config:best-practices` digest-pins every docker dependency a manager reports.

        A match that captures no `currentDigest` has nowhere to write one, so
        Renovate queues a pinDigest update that can never apply (#173). Every
        such file must be named by a `pinDigests: false` rule, and every file a
        rule exempts must still hold a digest-less match, so the exemption cannot
        outlive its reason or spread to a real digest pin.
        """
        tracked = tracked_files()
        digestless: set[str] = set()
        for manager in self.managers.values():
            if manager["datasourceTemplate"] != "docker":
                continue
            for name in selected_files(manager, tracked):
                if any(not found.get("currentDigest") for found in captures(manager, name)):
                    digestless.add(name)
        exemptions = [rule for rule in self.rules if rule.get("pinDigests") is False]
        exempt = {name for rule in exemptions for name in rule.get("matchFileNames", [])}
        self.assertEqual(digestless, exempt)
        for rule in exemptions:
            with self.subTest(rule=rule["description"][:60]):
                self.assertEqual(set(rule), {"description", "matchFileNames", "pinDigests"})


class PresetTests(unittest.TestCase):
    """The inherited presets, and the property in the tree that proves one is applied."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.tracked = tracked_files()

    def test_the_inherited_presets_are_the_expected_ones(self) -> None:
        self.assertEqual(
            self.config["extends"],
            ["config:best-practices", "schedule:weekly"],
        )

    def test_every_third_party_action_is_pinned_to_a_full_commit(self) -> None:
        """`config:best-practices` pins action digests; this is that rule's visible effect.

        Local (`./`) actions have no upstream to pin. Everything else must carry
        a 40-character commit SHA -- a moved tag is the one way an unreviewed
        change reaches a job that builds and signs an image.
        """
        unpinned: list[str] = []
        for name in self.tracked:
            if not name.startswith((".github/workflows/", ".github/actions/")):
                continue
            for number, line in enumerate(read(name).splitlines(), start=1):
                match = re.search(r"^\s*(?:-\s*)?uses:\s*(\S+)", line)
                if not match:
                    continue
                ref = match.group(1)
                if ref.startswith("./"):
                    continue
                if not re.search(r"@[0-9a-f]{40}$", ref):
                    unpinned.append(f"{name}:{number}: {ref}")
        self.assertEqual(unpinned, [])


class DocumentationJoinTests(unittest.TestCase):
    """docs/architecture-overview.md restates these pins in prose; hold it to them."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.managers = managers_by_dep(cls.config)
        cls.doc = ARCHITECTURE_DOC.read_text(encoding="utf-8")

    def test_every_chunkah_version_the_doc_names_is_the_pinned_one(self) -> None:
        """The paragraph names the version once, where Renovate's manager rewrites it.

        Renovate's chunkah update (#78) moved the action to v0.7.0 and left
        this paragraph saying v0.6.0. The paragraph used to name the version
        twice; it now names it once, inside the manager's doc matchString, so
        a Renovate bump rewrites the doc in the same pull request.
        """
        start = self.doc.find("The Chunkah container image (currently `")
        self.assertNotEqual(start, -1, "the architecture overview stopped naming a Chunkah version")
        end = self.doc.find("\n\n", start)
        paragraph = self.doc[start : end if end != -1 else len(self.doc)]
        stated = re.findall(r"`(v\d+\.\d+\.\d+)`", paragraph)
        manager = self.managers["quay.io/coreos/chunkah"]
        action = sole_capture(manager, ".github/actions/rechunk-native-image/action.yml")
        doc = sole_capture(manager, "docs/architecture-overview.md")
        self.assertEqual(stated, [doc["currentValue"]], paragraph)
        self.assertEqual(doc["currentValue"], action["currentValue"])

    def test_the_dependencies_the_doc_claims_are_tracked_have_managers(self) -> None:
        """The doc tells a reader ruff and the OpenZFS line are Renovate's job."""
        self.assertIn("`ruff` version pinned for CI", self.doc)
        self.assertIn("OpenZFS minor release line", self.doc)
        for dep in ("ruff", "openzfs/zfs"):
            with self.subTest(dep=dep):
                self.assertIn(dep, self.managers)

    def test_the_documented_untracked_pin_is_still_untracked(self) -> None:
        """The doc forbids annotating this pin with a version Renovate would chase."""
        action = read(".github/actions/prepare-rechunk-host/action.yml")
        uses = [
            line
            for line in action.splitlines()
            if "ublue-os/remove-unwanted-software" in line and "uses:" in line
        ]
        self.assertEqual(len(uses), 1)
        self.assertRegex(uses[0].strip(), r"^uses: ublue-os/remove-unwanted-software@[0-9a-f]{40}$")
        self.assertIn("remove-unwanted-software", self.doc)


# Lines outside the cosign manager's captures that may name the pinned cosign
# version, keyed by file. Each one records the version a claim was checked
# against, not the version the repo pins today, so a Renovate bump correctly
# leaves it alone. A line that restates the live pin belongs in a matchString
# instead; anything else naming the version fails the scan below.
COSIGN_VERIFICATION_RECORDS = {
    ".claude/hooks/gate-git-diff.sh": ("# (observed with cosign v3.1.3).",),
    "tests/test_git_diff_gate.py": ("# cosign v3.1.3). Unlike the ruff rows",),
}
COSIGN_ACTION = ".github/actions/install-signing-tools/action.yml"
SELF = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()


class CosignPinTests(unittest.TestCase):
    """The cosign-release pin, the doc sentence Renovate moves with it, and every other copy."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.tracked = tracked_files()
        cls.manager = managers_by_dep(cls.config)["sigstore/cosign"]
        cls.pinned = sole_capture(cls.manager, COSIGN_ACTION)["currentValue"]

    def captured_offsets(self, name: str) -> set[int]:
        text = read(name)
        return {
            match.start("currentValue")
            for match_string in self.manager["matchStrings"]
            for match in js_regex(match_string).finditer(text)
        }

    def test_the_action_and_the_doc_name_one_cosign_version(self) -> None:
        """Renovate rewrites both in one PR, so a hand edit to either one is drift."""
        stated = sole_capture(self.manager, "docs/architecture-overview.md")["currentValue"]
        self.assertEqual(stated, self.pinned)

    def test_the_captured_version_is_the_one_the_action_installs(self) -> None:
        installs = re.findall(r"^\s*cosign-release:\s*(\S+)\s*$", read(COSIGN_ACTION), re.MULTILINE)
        self.assertEqual(installs, [self.pinned])

    def test_every_other_copy_of_the_pinned_version_is_a_verification_record(self) -> None:
        """A copy no matchString captures keeps the old version after the next bump."""
        version = re.compile(r"(?<![\w.])" + re.escape(self.pinned) + r"(?!\d)")
        stray = []
        for name in self.tracked:
            if name == SELF:  # the ledger above quotes every record
                continue
            try:
                text = read(name)
            except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
                continue
            captured = self.captured_offsets(name)
            records = COSIGN_VERIFICATION_RECORDS.get(name, ())
            for match in version.finditer(text):
                if match.start() in captured:
                    continue
                start = text.rfind("\n", 0, match.start()) + 1
                end = text.find("\n", match.end())
                line = text[start : end if end != -1 else len(text)]
                if not any(record in line for record in records):
                    stray.append(f"{name}: {line.strip()}")
        self.assertEqual(stray, [], "restates the cosign pin outside renovate.json's reach")

    def test_every_verification_record_is_still_in_its_file(self) -> None:
        """A stale ledger entry would let a later copy on that line pass unexamined."""
        for name, records in COSIGN_VERIFICATION_RECORDS.items():
            text = read(name)
            for record in records:
                with self.subTest(file=name, record=record):
                    self.assertEqual(text.count(record), 1)

    def test_the_action_comment_says_renovate_owns_the_input(self) -> None:
        """The comment above the installer must not send a reader to bump it by hand."""
        lines = read(COSIGN_ACTION).splitlines()
        uses = [i for i, line in enumerate(lines) if "uses: sigstore/cosign-installer@" in line]
        self.assertEqual(len(uses), 1)
        comment = []
        for line in reversed(lines[: uses[0]]):
            if not line.strip().startswith("#"):
                break
            comment.append(line.strip().lstrip("#").strip())
        text = " ".join(reversed(comment))
        self.assertIn("renovate.json", text)
        self.assertIn("`cosign-release`", text)
        self.assertNotRegex(text.lower(), r"manual|by hand")


# Labels that let the hive merge a pull request.
HIVE_MERGE_LABELS = {"hive-review"}
SECURITY_DOC = REPO_ROOT / "docs" / "SECURITY-AI.md"
FENCED_BLOCK_RE = re.compile(r"^[ \t]*```.*?^[ \t]*```", re.MULTILINE | re.DOTALL)


def applied_labels(node: object) -> set[str]:
    """Every label any `labels` or `addLabels` key in the config applies, at any depth."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            found |= set(value) if key in ("labels", "addLabels") else applied_labels(value)
    elif isinstance(node, list):
        for value in node:
            found |= applied_labels(value)
    return found


class SecurityPageLabelTests(unittest.TestCase):
    """docs/SECURITY-AI.md says automation must never apply a label that means approval.

    renovate.json applies a label that lets the hive merge, so the "Labels carry authority"
    section has to name it, and no other label renovate.json applies may be an approval label.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.applied = applied_labels(load_config())
        page = SECURITY_DOC.read_text(encoding="utf-8")
        section = page.split("\n## Labels carry authority", 1)[1].split("\n## ", 1)[0]
        cls.prose = FENCED_BLOCK_RE.sub("", section)

    def test_renovate_applies_the_label_that_lets_the_hive_merge(self) -> None:
        """Without this the two checks below could pass on an empty scan."""
        self.assertLessEqual(HIVE_MERGE_LABELS, self.applied)

    def test_the_label_section_names_every_applied_label_that_lets_the_hive_merge(self) -> None:
        unnamed = sorted(
            label for label in self.applied & HIVE_MERGE_LABELS if f"`{label}`" not in self.prose
        )
        self.assertEqual(unnamed, [], "docs/SECURITY-AI.md, 'Labels carry authority', omits these")

    def test_no_other_applied_label_is_an_approval_label(self) -> None:
        approval = sorted(
            label
            for label in self.applied - HIVE_MERGE_LABELS
            if label in AUTHORITY_LABELS or label.startswith(AUTHORITY_PREFIXES)
        )
        self.assertEqual(approval, [])


if __name__ == "__main__":
    unittest.main()
