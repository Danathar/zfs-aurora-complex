"""
Script: tests/test_workflow_akmods_triage_payload.py
What: Tests which failure payload .github/workflows/akmods-failure-triage.yml picks up.
Doing: Takes the script of the "Download failure payload if present" step out of the workflow and
runs it with node against a fake artifact listing.
Why: A re-run keeps its run id, and the listing still holds what the earlier attempts uploaded. A
payload from an attempt that failed in akmods would describe a later attempt that failed elsewhere.
Goal: Make the step read only a payload the finished attempt uploaded.

This runs the workflow's own text. Copying the script into the test would assert that the copy works.

PyYAML is guarded for the reason tests/test_workflow_boot_test.py gives.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only where PyYAML is absent
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "akmods-failure-triage.yml"
STEP = "Download failure payload if present"
NODE = shutil.which("node")

# Runs the step body the way actions/github-script does, with a file system that only records.
HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const outputs = {};
const downloaded = [];
const github = {
  rest: {
    actions: {
      listWorkflowRunArtifacts: async () => ({ data: { artifacts: input.artifacts } }),
      downloadArtifact: async (params) => {
        downloaded.push(params.artifact_id);
        return { data: new ArrayBuffer(0) };
      },
    },
  },
};
const context = { repo: { owner: 'o', repo: 'r' }, payload: { workflow_run: input.run } };
const core = { setOutput: (name, value) => { outputs[name] = value; }, warning: () => {} };
const fakeRequire = () => ({ mkdirSync: () => {}, writeFileSync: () => {} });
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('github', 'context', 'core', 'require', input.script)(
  github, context, core, fakeRequire,
).then(
  () => process.stdout.write(JSON.stringify({ outputs, downloaded })),
  (error) => { console.error(error); process.exit(1); },
);
"""


@unittest.skipIf(yaml is None, "PyYAML is not installed")
@unittest.skipIf(NODE is None, "node is not installed")
class FailurePayloadLookupTests(unittest.TestCase):
    def _run(self, artifacts: list[tuple[int, str, str]]) -> dict:
        """Run the step for attempt 2 of run 42, which started at 09:00."""
        workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        step = next(s for s in workflow["jobs"]["triage"]["steps"] if s.get("name") == STEP)
        payload = {
            "script": step["with"]["script"],
            "run": {"id": 42, "run_attempt": 2, "run_started_at": "2026-11-14T09:00:00Z"},
            "artifacts": [
                {"id": artifact_id, "name": name, "created_at": created_at}
                for artifact_id, name, created_at in artifacts
            ],
        }
        result = subprocess.run(
            [str(NODE), "-e", HARNESS],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_a_payload_from_an_earlier_attempt_is_ignored(self) -> None:
        result = self._run(
            [
                (2, "build-inputs-42", "2026-11-14T09:05:00Z"),
                (1, "akmods-failure-42", "2026-11-14T06:20:00Z"),
            ]
        )
        self.assertEqual(result["outputs"], {"build_ran": "true", "has_payload": "false"})
        self.assertEqual(result["downloaded"], [2])

    def test_the_finished_attempts_own_payload_is_read(self) -> None:
        result = self._run(
            [
                (1, "akmods-failure-42", "2026-11-14T06:20:00Z"),
                (3, "akmods-failure-42", "2026-11-14T09:20:00Z"),
            ]
        )
        self.assertEqual(result["outputs"], {"build_ran": "false", "has_payload": "true"})
        self.assertEqual(result["downloaded"], [3])

    def test_a_first_attempts_build_inputs_still_count_as_a_build(self) -> None:
        # "Re-run failed jobs" does not build again, so `build-inputs-*` is attempt 1's.
        result = self._run([(1, "build-inputs-42", "2026-11-14T06:05:00Z")])
        self.assertEqual(result["outputs"], {"build_ran": "true", "has_payload": "false"})


if __name__ == "__main__":
    unittest.main()
