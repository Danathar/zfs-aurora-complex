"""
Script: tests/test_workflow_zfs_selection_failure.py
What: Tests that a failed OpenZFS `META` read in the preflight gate or the resolve step still reaches
the sticky failure issue, and that the run stays red.
Doing: Runs the real shell of the gate step (build.yml) and of the resolve step
(.github/actions/prepare-main-akmods/action.yml) with a stubbed `python3` that fails with a `META`
error, runs the real classifier with the classify step's own `env:`, checks the payload it wrote,
and evaluates the triage workflow's own `if:` for the sticky-issue step against that run.
Why: `select_zfs_version` fetches `META` for newer lines when the floor line cannot support the
kernel. If that read keeps failing, the nightly dies in the gate or in resolve, before the akmods
build that is the only place a failure payload was ever uploaded. `akmods-failure-triage.yml` then
saw no payload and left the sticky issue the owner watches (#354) silent while Actions was red.
Goal: Keep that failure reported, fail closed, and never reported for an unrelated gate failure.

PyYAML is guarded for the reason tests/test_workflow_boot_test.py gives.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only where PyYAML is absent
    yaml = None

import ci_tools.classify_akmods_failure as classifier
from tests.test_workflow_akmods_triage_guards import WORKFLOW_PATH as TRIAGE_PATH
from tests.test_workflow_akmods_triage_guards import evaluate

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build.yml"
PREPARE_ACTION = REPO_ROOT / ".github" / "actions" / "prepare-main-akmods" / "action.yml"

RUNNER_SHELL = ["bash", "--noprofile", "--norc", "-eo", "pipefail"]

STICKY_STEP = "Open or update sticky issue on failed run"
META_PARSE_ERROR = "OpenZFS 2.5.1 META has no Linux-Maximum line"
META_FETCH_ERROR = (
    "Failed to fetch OpenZFS META from "
    "https://api.github.com/repos/openzfs/zfs/contents/META?ref=zfs-2.5.1: "
    "<urlopen error timed out>"
)
UNRELATED_ERROR = "Failed to resolve base image digest for ghcr.io/example/aurora:latest"

# Fails the way ci_tools/cli.py does for a CiToolError: the message on stderr, status 1.
PYTHON_STUB = """#!/bin/sh
printf 'progress on stdout\\n'
printf '%s\\n' "${STUB_ERROR}" >&2
exit 1
"""

# The two places that run `select_zfs_version` before any akmods build starts.
SITES = (
    {
        "label": "preflight gate",
        "load": lambda: _preflight_steps(),
        "run_step": "Evaluate stable signal gate",
        "command": "check-stable-signal",
        "classify": "Classify OpenZFS release selection failure",
        "upload": "Upload OpenZFS selection failure payload",
        "step_id": "gate",
    },
    {
        "label": "resolve step",
        "load": lambda: _action_steps(),
        "run_step": "Resolve build inputs for this run",
        "command": "resolve-build-inputs",
        "classify": "Classify OpenZFS release selection failure",
        "upload": "Upload OpenZFS selection failure payload",
        "step_id": "resolve",
    },
)


def _preflight_steps() -> list[dict]:
    workflow = yaml.safe_load(BUILD_WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["preflight"]["steps"]


def _action_steps() -> list[dict]:
    return yaml.safe_load(PREPARE_ACTION.read_text(encoding="utf-8"))["runs"]["steps"]


def _named(steps: list[dict], name: str) -> dict:
    for step in steps:
        if step.get("name") == name:
            return step
    raise AssertionError(f"no step named {name!r}; this test runs that step's shell")


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class SelectionFailureReachesTheStickyIssueTests(unittest.TestCase):
    def _fail_the_step(self, site: dict, error: str, root: Path) -> subprocess.CompletedProcess:
        steps = site["load"]()
        step = _named(steps, site["run_step"])
        bindir = root / "bin"
        bindir.mkdir()
        stub = bindir / "python3"
        stub.write_text(PYTHON_STUB, encoding="utf-8")
        stub.chmod(0o755)
        script = root / "step.sh"
        script.write_text(step["run"], encoding="utf-8")
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(root),
            "STUB_ERROR": error,
        }
        return subprocess.run(
            RUNNER_SHELL + [str(script)],
            env=env,
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def _classify(self, site: dict, root: Path) -> dict | None:
        """Run the real classifier with the classify step's own env; return its payload."""
        step = _named(site["load"](), site["classify"])
        self.assertEqual(step["run"].strip(), "python3 -m ci_tools.cli classify-akmods-failure")
        env = {
            **{key: str(value) for key, value in step["env"].items()},
            "GITHUB_RUN_ID": "77",
            "GITHUB_REPOSITORY": "Danathar/zfs-aurora-complex",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            contextlib.chdir(root),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            classifier.main()
        payload_path = root / env["AKMODS_FAILURE_PAYLOAD_PATH"]
        if not payload_path.is_file():
            return None
        return json.loads(payload_path.read_text(encoding="utf-8"))

    def test_a_meta_error_fails_the_step_and_updates_the_sticky_issue(self) -> None:
        for site in SITES:
            for error in (META_PARSE_ERROR, META_FETCH_ERROR):
                with (
                    self.subTest(site=site["label"], error=error),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    root = Path(tmp)
                    completed = self._fail_the_step(site, error, root)
                    # Fail closed: the gate or resolve step is still red.
                    self.assertEqual(completed.returncode, 1, completed.stderr)
                    log = root / "artifacts" / "zfs-selection.log"
                    self.assertIn(error, log.read_text(encoding="utf-8"))

                    payload = self._classify(site, root)
                    self.assertIsNotNone(payload, "a META error left no failure payload")
                    self.assertEqual(payload["failure_kind"], classifier.FAILURE_KIND_ZFS_METADATA)
                    self.assertIn(error, payload["body"])
                    self.assertTrue(payload["key"] and payload["title"])

                    # No build ran, so there is no build-inputs artifact: the triage step must
                    # still open or update the issue for this payload.
                    triage = yaml.safe_load(TRIAGE_PATH.read_text(encoding="utf-8"))
                    sticky = _named(triage["jobs"]["triage"]["steps"], STICKY_STEP)
                    self.assertTrue(
                        evaluate(
                            sticky["if"],
                            conclusion="failure",
                            has_payload="true",
                            build_ran="false",
                        )
                    )

    def test_an_unrelated_failure_of_the_same_step_is_not_reported_as_a_meta_error(self) -> None:
        for site in SITES:
            with self.subTest(site=site["label"]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                completed = self._fail_the_step(site, UNRELATED_ERROR, root)
                self.assertEqual(completed.returncode, 1, completed.stderr)
                self.assertIsNone(self._classify(site, root))

    def test_the_step_that_fails_keeps_the_run_red_when_the_pipe_succeeds(self) -> None:
        # `tee` succeeds whatever the command did; only `pipefail` keeps the gate red.
        for site in SITES:
            with self.subTest(site=site["label"]):
                step = _named(site["load"](), site["run_step"])
                self.assertIn("set -o pipefail", step["run"])
                self.assertIn(f"ci_tools.cli {site['command']} 2>&1 | tee ", step["run"])

    def test_the_payload_is_uploaded_where_the_triage_workflow_looks(self) -> None:
        triage_text = TRIAGE_PATH.read_text(encoding="utf-8")
        self.assertIn("const prefix = 'akmods-failure-';", triage_text)
        self.assertIn("artifacts/akmods-failure.json", triage_text)
        for site in SITES:
            with self.subTest(site=site["label"]):
                steps = site["load"]()
                upload = _named(steps, site["upload"])
                self.assertTrue(upload["uses"].startswith("actions/upload-artifact@"))
                self.assertEqual(upload["with"]["name"], "akmods-failure-${{ github.run_id }}")
                self.assertEqual(upload["with"]["path"], "artifacts/akmods-failure.json")
                # A failure that is not a META error writes no file; that must not add a
                # warning or a second failure.
                self.assertEqual(upload["with"]["if-no-files-found"], "ignore")
                classify = _named(steps, site["classify"])
                self.assertEqual(
                    classify["env"]["AKMODS_FAILURE_PAYLOAD_PATH"], upload["with"]["path"]
                )
                self.assertEqual(
                    classify["env"]["AKMODS_FAILURE_ONLY_KIND"],
                    classifier.FAILURE_KIND_ZFS_METADATA,
                )
                run_step = _named(steps, site["run_step"])
                self.assertIn(classify["env"]["AKMODS_FAILURE_LOG"], run_step["run"])
                for step in (classify, upload):
                    self.assertEqual(
                        step["if"], f"failure() && steps.{site['step_id']}.outcome == 'failure'"
                    )


if __name__ == "__main__":
    unittest.main()
