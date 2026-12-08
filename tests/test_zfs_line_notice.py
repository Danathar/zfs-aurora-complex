"""
Script: tests/test_zfs_line_notice.py
What: Tests for the OpenZFS line notice the failure-triage workflow opens.
Doing: Feeds build-inputs manifests and promote results to `line_move` and `main`, and checks
the outputs and the step summary.
Why: The notice must appear exactly when a promoted build moved `:latest` to a newer OpenZFS
line: a missing notice hides a change to what new pools get, and a false one trains the owner
to ignore it.
Goal: Pin the trigger and the three things the notice says.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ci_tools.zfs_line_notice import line_move, main, notice_body
from tests.test_common import parse_github_file


class LineMoveTests(unittest.TestCase):
    def test_a_promoted_move_to_a_newer_line_is_reported(self) -> None:
        inputs = {"latest_zfs_minor_version": "2.4", "zfs_minor_version": "2.5"}
        self.assertEqual(line_move(inputs, promoted=True), ("2.4", "2.5"))

    def test_nothing_is_reported_without_a_line_change(self) -> None:
        for previous, selected in (("2.4", "2.4"), ("2.5", "2.4"), ("2.10", "2.9")):
            with self.subTest(previous=previous, selected=selected):
                inputs = {"latest_zfs_minor_version": previous, "zfs_minor_version": selected}
                self.assertIsNone(line_move(inputs, promoted=True))

    def test_nothing_is_reported_for_a_run_that_did_not_promote(self) -> None:
        inputs = {"latest_zfs_minor_version": "2.4", "zfs_minor_version": "2.5"}
        self.assertIsNone(line_move(inputs, promoted=False))

    def test_an_unknown_previous_line_is_no_move(self) -> None:
        for previous in ("", None, "garbage", "2.4.4"):
            with self.subTest(previous=previous):
                inputs = {"latest_zfs_minor_version": previous, "zfs_minor_version": "2.5"}
                self.assertIsNone(line_move(inputs, promoted=True))

    def test_lines_compare_numerically(self) -> None:
        inputs = {"latest_zfs_minor_version": "2.9", "zfs_minor_version": "2.10"}
        self.assertEqual(line_move(inputs, promoted=True), ("2.9", "2.10"))


    def test_promoted_can_only_be_passed_by_name(self) -> None:
        with self.assertRaises(TypeError):
            line_move({"latest_zfs_minor_version": "2.4", "zfs_minor_version": "2.5"}, True)


class NoticeBodyDefaultTests(unittest.TestCase):
    def test_a_lock_replay_is_not_said_to_have_pinned_the_version_unless_told_so(self) -> None:
        common = {
            "previous": "2.4",
            "selected": "2.5",
            "zfs_version": "2.5.1",
            "kernel_release": "7.3.4-300.fc45.x86_64",
            "replayed_lock": True,
            "run_url": "https://example.invalid/run/1",
        }
        unspecified = notice_body(**common)
        self.assertEqual(unspecified, notice_body(**common, locked_zfs_version=False))
        self.assertNotEqual(unspecified, notice_body(**common, locked_zfs_version=True))


class ZfsLineNoticeMainTests(unittest.TestCase):
    def run_main(self, *, inputs: dict | None, promoted: str) -> tuple[dict, str]:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            manifest = root / "build-inputs.json"
            if inputs is not None:
                manifest.write_text(json.dumps({"inputs": inputs}), encoding="utf-8")
            output = root / "github-output"
            output.touch()
            summary = root / "summary.md"
            summary.touch()
            env = {
                "BUILD_INPUTS_PATH": str(manifest),
                "PROMOTED": promoted,
                "RUN_URL": "https://github.com/o/r/actions/runs/7",
                "GITHUB_OUTPUT": str(output),
                "GITHUB_STEP_SUMMARY": str(summary),
            }
            with patch.dict(os.environ, env, clear=False), redirect_stdout(io.StringIO()):
                main()
            return parse_github_file(output), summary.read_text(encoding="utf-8")

    def test_the_notice_is_opened_only_when_the_line_changed(self) -> None:
        moved = {
            "latest_zfs_minor_version": "2.4",
            "zfs_minor_version": "2.5",
            "zfs_version": "2.5.1",
            "kernel_release": "7.3.1-100.fc45.x86_64",
            "use_input_lock": False,
        }
        outputs, summary = self.run_main(inputs=moved, promoted="true")
        self.assertEqual(outputs["notify"], "true")
        self.assertEqual(outputs["title"], "OpenZFS moved from 2.4 to 2.5")
        body = outputs["body"]
        self.assertIn("`2.5.1`", body)
        self.assertIn("Existing pools are untouched", body)
        self.assertIn("Do not run `zpool upgrade` while you want to be able to roll back", body)
        self.assertIn("A pool *created* from now on gets the 2.5 line's features", body)
        self.assertIn("Nothing needs to be done", body)
        self.assertIn("kernel `7.3.1-100.fc45.x86_64`", body)
        self.assertIn("or a change to the configured line was merged", body)
        self.assertNotIn("replayed a lock file", body)
        self.assertIn("https://github.com/o/r/actions/runs/7", body)
        self.assertIn("## OpenZFS moved from 2.4 to 2.5", summary)

        replay_outputs, _summary = self.run_main(
            inputs={**moved, "use_input_lock": True, "zfs_version_locked": True},
            promoted="true",
        )
        self.assertIn("the OpenZFS version came from the lock", replay_outputs["body"])
        self.assertNotIn("moved on its own", replay_outputs["body"])

        # A replay whose lock named no OpenZFS version selected it live, so the notice must
        # not say the version came from the lock.
        for locked in (False, None):
            with self.subTest(zfs_version_locked=locked):
                inputs = {**moved, "use_input_lock": True}
                if locked is not None:
                    inputs["zfs_version_locked"] = locked
                empty_outputs, _summary = self.run_main(inputs=inputs, promoted="true")
                body = empty_outputs["body"]
                self.assertIn("replayed a lock file that names no OpenZFS version", body)
                self.assertIn("not taken from the lock", body)
                self.assertNotIn("came from the lock", body)
                self.assertNotIn("not from a new choice", body)

        unchanged = {"latest_zfs_minor_version": "2.4", "zfs_minor_version": "2.4", "zfs_version": "2.4.5"}
        for inputs, promoted in ((unchanged, "true"), (moved, "false"), (None, "true")):
            with self.subTest(inputs=inputs, promoted=promoted):
                outputs, summary = self.run_main(inputs=inputs, promoted=promoted)
                self.assertEqual(outputs, {"notify": "false", "title": "", "body": ""})
                self.assertEqual(summary, "")

    def test_a_manifest_value_cannot_break_out_of_its_code_span(self) -> None:
        outputs, _summary = self.run_main(
            inputs={
                "latest_zfs_minor_version": "2.4",
                "zfs_minor_version": "2.5",
                "zfs_version": "2.5.1`\r\n# injected",
                "kernel_release": "",
            },
            promoted="true",
        )
        body = outputs["body"]
        self.assertIn("OpenZFS `2.5.1# injected`", body)
        self.assertNotIn("\n# injected", body)
        self.assertIn("kernel `unknown`", body)

    def test_without_a_step_summary_the_outputs_are_still_written(self) -> None:
        # Outside Actions there is no GITHUB_STEP_SUMMARY. The notice must still
        # reach the step outputs, and no summary file is invented.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            manifest = root / "build-inputs.json"
            manifest.write_text(
                json.dumps(
                    {
                        "inputs": {
                            "latest_zfs_minor_version": "2.4",
                            "zfs_minor_version": "2.5",
                            "zfs_version": "2.5.1",
                        }
                    }
                ),
                encoding="utf-8",
            )
            output = root / "github-output"
            output.touch()
            env = {
                "BUILD_INPUTS_PATH": str(manifest),
                "PROMOTED": "true",
                "RUN_URL": "https://github.com/o/r/actions/runs/7",
                "GITHUB_OUTPUT": str(output),
                "GITHUB_STEP_SUMMARY": "",
            }
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=False), redirect_stdout(stdout):
                main()
            outputs = parse_github_file(output)
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["build-inputs.json", "github-output"])

        self.assertEqual(outputs["notify"], "true")
        self.assertEqual(outputs["title"], "OpenZFS moved from 2.4 to 2.5")
        self.assertEqual(stdout.getvalue(), "OpenZFS moved from 2.4 to 2.5\n")


if __name__ == "__main__":
    unittest.main()
