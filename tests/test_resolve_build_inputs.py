"""
Script: tests/test_resolve_build_inputs.py
What: Tests for build-input resolution.
Doing: Checks immutable-tag reuse, candidate-tag derivation, lock-file replay guards,
    registry and kernel-probe guards, and what `main()` exports and logs.
Why: Protects the logic that pins run inputs and avoids moving-tag drift.
Goal: Keep input resolution predictable and explainable.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from ci_tools.common import (
    REGISTRY_RETRY_ATTEMPTS,
    REGISTRY_TRANSFER_TIMEOUT,
    CiToolError,
    sort_kernel_releases,
)
from ci_tools.resolve_build_inputs import (
    BASE_IMAGE_PUBLIC_KEY,
    BuildInputResolution,
    ResolvedBuildInputs,
    _load_lock_file,
    _resolve_default_akmods_ref,
    choose_base_image_tag,
    detect_base_image_kernel_releases,
    extract_source_tag,
    main,
    read_latest_zfs_version_label,
    resolve_build_inputs,
    resolve_configured_inputs,
    write_resolved_build_outputs,
)
from tests.test_common import parse_github_file


class ChooseBaseImageTagTests(unittest.TestCase):
    def test_keeps_existing_date_stamped_source_tag(self) -> None:
        tag, checked = choose_base_image_tag(
            source_tag="latest-20260227",
            version_label="43.20260227.1",
            fedora_version="43",
            expected_digest="sha256:abc",
            digest_lookup=lambda _tag: "sha256:abc",
        )
        self.assertEqual(tag, "latest-20260227")
        self.assertEqual(checked, ["latest-20260227"])

    def test_rejects_date_stamped_source_tag_when_digest_moved(self) -> None:
        with self.assertRaises(CiToolError):
            choose_base_image_tag(
                source_tag="latest-20260227",
                version_label="43.20260227.1",
                fedora_version="43",
                expected_digest="sha256:abc",
                digest_lookup=lambda _tag: "sha256:moved",
            )

    def test_derives_tag_from_version_label_and_digest_match(self) -> None:
        digests = {
            "latest-20260227.1": "sha256:match",
            "43-20260227.1": "sha256:other",
        }

        tag, checked = choose_base_image_tag(
            source_tag="latest",
            version_label="43.20260227.1",
            fedora_version="43",
            expected_digest="sha256:match",
            digest_lookup=lambda t: digests.get(t, ""),
        )
        self.assertEqual(tag, "latest-20260227.1")
        self.assertEqual(checked, ["43.20260227.1", "latest-20260227.1", "43-20260227.1"])

    def test_derives_tag_from_bare_version_label_when_only_it_matches(self) -> None:
        # Some ublue images publish a tag equal to org.opencontainers.image.version
        # verbatim, with none of the other derived candidate forms present.
        digests = {"43.20260610.3": "sha256:match"}

        tag, checked = choose_base_image_tag(
            source_tag="latest",
            version_label="43.20260610.3",
            fedora_version="43",
            expected_digest="sha256:match",
            digest_lookup=lambda t: digests.get(t, ""),
        )
        self.assertEqual(tag, "43.20260610.3")
        self.assertEqual(checked[0], "43.20260610.3")

    def test_derives_tag_from_prefixed_version_label_and_digest_match(self) -> None:
        digests = {
            "latest-43.20260324": "sha256:match",
            "latest-20260324.1": "sha256:other",
            "43-20260324.1": "sha256:other",
            "43-43.20260324": "sha256:other",
        }

        tag, checked = choose_base_image_tag(
            source_tag="latest",
            version_label="latest-43.20260324.1",
            fedora_version="43",
            expected_digest="sha256:match",
            digest_lookup=lambda t: digests.get(t, ""),
        )
        self.assertEqual(tag, "latest-43.20260324")
        self.assertIn("latest-43.20260324", checked)
        self.assertIn("latest-20260324", checked)
        self.assertIn("43-43.20260324", checked)

    def test_prefixed_label_without_a_build_number_adds_no_normalized_candidates(self) -> None:
        # "latest-43.20260324" has no ".N" build number, so stripping it changes
        # nothing and the normalized variants would only repeat the same tags.
        tag, checked = choose_base_image_tag(
            source_tag="latest",
            version_label="latest-43.20260324",
            fedora_version="43",
            expected_digest="sha256:match",
            digest_lookup=lambda t: "sha256:match" if t == "43-43.20260324" else "sha256:other",
        )
        self.assertEqual(tag, "43-43.20260324")
        self.assertEqual(
            checked,
            ["latest-43.20260324", "latest-20260324", "43-20260324", "43-43.20260324"],
        )

    def test_rejects_unexpected_version_label(self) -> None:
        with self.assertRaises(CiToolError):
            choose_base_image_tag(
                source_tag="latest",
                version_label="bad-version",
                fedora_version="43",
                expected_digest="sha256:abc",
                digest_lookup=lambda _tag: "",
            )


    def test_refuses_when_no_derived_tag_resolves_to_the_expected_digest(self) -> None:
        # The digest match is the safety check: a tag whose text looks right but
        # resolves to another image must never be returned as the stable base.
        # Every candidate here resolves to some other digest, so the build must
        # stop with the full list of tags it tried rather than pick one.
        looked_up: list[str] = []

        def lookup(tag: str) -> str:
            looked_up.append(tag)
            return "sha256:other"

        with self.assertRaisesRegex(
            CiToolError,
            "^Failed to map digest sha256:match to an immutable tag\\. "
            "Tried candidate tags: 43\\.20260227\\.1 latest-20260227\\.1 "
            "43-20260227\\.1$",
        ):
            choose_base_image_tag(
                source_tag="latest",
                version_label="43.20260227.1",
                fedora_version="43",
                expected_digest="sha256:match",
                digest_lookup=lookup,
            )
        self.assertEqual(looked_up, ["43.20260227.1", "latest-20260227.1", "43-20260227.1"])


class SortKernelReleasesTests(unittest.TestCase):
    def test_sorts_kernel_releases_naturally(self) -> None:
        releases = sort_kernel_releases(
            [
                "6.18.10-200.fc43.x86_64",
                "6.18.9-200.fc43.x86_64",
                "6.18.12-200.fc43.x86_64",
            ]
        )
        self.assertEqual(
            releases,
            [
                "6.18.9-200.fc43.x86_64",
                "6.18.10-200.fc43.x86_64",
                "6.18.12-200.fc43.x86_64",
            ],
        )

    def test_deduplicates_kernel_releases_while_preserving_order(self) -> None:
        releases = sort_kernel_releases(
            [
                "6.18.12-200.fc43.x86_64",
                "6.18.10-200.fc43.x86_64",
                "6.18.12-200.fc43.x86_64",
            ]
        )
        self.assertEqual(
            releases,
            [
                "6.18.10-200.fc43.x86_64",
                "6.18.12-200.fc43.x86_64",
            ],
        )


class ExtractSourceTagTests(unittest.TestCase):
    def test_extract_source_tag_from_standard_tagged_ref(self) -> None:
        self.assertEqual(extract_source_tag("ghcr.io/x/y:latest"), "latest")

    def test_extract_source_tag_returns_empty_for_untagged_ref(self) -> None:
        self.assertEqual(extract_source_tag("ghcr.io/x/y"), "")

    def test_extract_source_tag_rejects_host_port_only_ref(self) -> None:
        self.assertEqual(extract_source_tag("localhost:5000/x/y"), "")

    def test_extract_source_tag_accepts_tag_after_host_port(self) -> None:
        self.assertEqual(extract_source_tag("localhost:5000/x/y:latest"), "latest")

    def test_extract_source_tag_rejects_digest_ref(self) -> None:
        self.assertEqual(extract_source_tag("ghcr.io/x/y@sha256:abc"), "")


class ResolveDefaultAkmodsRefTests(unittest.TestCase):
    """Cascade: explicit env > defaults-file pin > git ls-remote against tracking ref."""

    def _env(self, **overrides: str) -> dict:
        wipe = {
            "DEFAULT_AKMODS_REF": "",
            "AKMODS_UPSTREAM_REF": "",
            "AKMODS_UPSTREAM_TRACK": "",
            "AKMODS_UPSTREAM_REPO": "",
        }
        wipe.update(overrides)
        return wipe

    def test_env_sha_ref_wins_over_everything(self) -> None:
        defaults = {
            "AKMODS_UPSTREAM_REF": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            "AKMODS_UPSTREAM_TRACK": "main",
            "AKMODS_UPSTREAM_REPO": "https://example.invalid/akmods.git",
        }
        with (
            patch.dict(os.environ, self._env(AKMODS_UPSTREAM_REF="cafef00d" * 5), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch("ci_tools.resolve_build_inputs.git_ls_remote_resolve") as ls_remote,
        ):
            resolved = _resolve_default_akmods_ref()
        self.assertEqual(resolved, "cafef00d" * 5)
        ls_remote.assert_not_called()

    def test_env_branch_ref_resolves_with_ls_remote(self) -> None:
        defaults = {
            "AKMODS_UPSTREAM_REF": "",
            "AKMODS_UPSTREAM_TRACK": "main",
            "AKMODS_UPSTREAM_REPO": "https://example.invalid/akmods.git",
        }
        with (
            patch.dict(os.environ, self._env(AKMODS_UPSTREAM_REF="main"), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch(
                "ci_tools.resolve_build_inputs.git_ls_remote_resolve",
                return_value="b" * 40,
            ) as ls_remote,
        ):
            resolved = _resolve_default_akmods_ref()
        self.assertEqual(resolved, "b" * 40)
        ls_remote.assert_called_once_with("https://example.invalid/akmods.git", "main")

    def test_env_tag_ref_resolves_with_ls_remote(self) -> None:
        defaults = {
            "AKMODS_UPSTREAM_REF": "",
            "AKMODS_UPSTREAM_TRACK": "main",
            "AKMODS_UPSTREAM_REPO": "https://example.invalid/akmods.git",
        }
        with (
            patch.dict(os.environ, self._env(AKMODS_UPSTREAM_REF="v2.4.0"), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch(
                "ci_tools.resolve_build_inputs.git_ls_remote_resolve",
                return_value="c" * 40,
            ) as ls_remote,
        ):
            resolved = _resolve_default_akmods_ref()
        self.assertEqual(resolved, "c" * 40)
        ls_remote.assert_called_once_with("https://example.invalid/akmods.git", "v2.4.0")

    def test_defaults_file_sha_pin_used_when_env_empty(self) -> None:
        defaults = {
            "AKMODS_UPSTREAM_REF": "0e06cd70879aa5063c4193710d8c7e37bbc2ab57",
            "AKMODS_UPSTREAM_TRACK": "main",
            "AKMODS_UPSTREAM_REPO": "https://example.invalid/akmods.git",
        }
        with (
            patch.dict(os.environ, self._env(), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch("ci_tools.resolve_build_inputs.git_ls_remote_resolve") as ls_remote,
        ):
            resolved = _resolve_default_akmods_ref()
        self.assertEqual(resolved, "0e06cd70879aa5063c4193710d8c7e37bbc2ab57")
        ls_remote.assert_not_called()

    def test_defaults_file_branch_pin_resolves_with_ls_remote(self) -> None:
        defaults = {
            "AKMODS_UPSTREAM_REF": "main",
            "AKMODS_UPSTREAM_TRACK": "stable",
            "AKMODS_UPSTREAM_REPO": "https://example.invalid/akmods.git",
        }
        with (
            patch.dict(os.environ, self._env(), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch(
                "ci_tools.resolve_build_inputs.git_ls_remote_resolve",
                return_value="d" * 40,
            ) as ls_remote,
        ):
            resolved = _resolve_default_akmods_ref()
        self.assertEqual(resolved, "d" * 40)
        ls_remote.assert_called_once_with("https://example.invalid/akmods.git", "main")

    def test_floats_to_tracking_ref_when_nothing_pinned(self) -> None:
        defaults = {
            "AKMODS_UPSTREAM_REF": "",
            "AKMODS_UPSTREAM_TRACK": "main",
            "AKMODS_UPSTREAM_REPO": "https://example.invalid/akmods.git",
        }
        with (
            patch.dict(os.environ, self._env(), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch(
                "ci_tools.resolve_build_inputs.git_ls_remote_resolve",
                return_value="a" * 40,
            ) as ls_remote,
        ):
            resolved = _resolve_default_akmods_ref()
        self.assertEqual(resolved, "a" * 40)
        ls_remote.assert_called_once_with("https://example.invalid/akmods.git", "main")

    def test_env_repo_and_track_win_over_the_defaults_file(self) -> None:
        defaults = {
            "AKMODS_UPSTREAM_REF": "",
            "AKMODS_UPSTREAM_TRACK": "main",
            "AKMODS_UPSTREAM_REPO": "https://example.invalid/akmods.git",
        }
        env = self._env(
            AKMODS_UPSTREAM_REPO="https://example.invalid/other.git",
            AKMODS_UPSTREAM_TRACK="testing",
        )
        with (
            patch.dict(os.environ, env, clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch(
                "ci_tools.resolve_build_inputs.git_ls_remote_resolve",
                return_value="e" * 40,
            ) as ls_remote,
        ):
            resolved = _resolve_default_akmods_ref()
        self.assertEqual(resolved, "e" * 40)
        ls_remote.assert_called_once_with("https://example.invalid/other.git", "testing")

    def test_raises_when_nothing_is_configured(self) -> None:
        defaults = {"AKMODS_UPSTREAM_REF": "", "AKMODS_UPSTREAM_TRACK": "", "AKMODS_UPSTREAM_REPO": ""}
        with (
            patch.dict(os.environ, self._env(), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            self.assertRaisesRegex(CiToolError, "No akmods source commit is configured"),
        ):
            _resolve_default_akmods_ref()


class LockFileAkmodsRefInvariantTests(unittest.TestCase):
    """
    The checked-in ci/inputs.lock.json must not carry its own akmods_upstream_ref.
    ci/defaults.json is the one source of truth for the pinned akmods commit, and
    a divergent value in the lock file would silently win during replay runs.
    """

    def test_repo_lock_file_does_not_pin_akmods_upstream_ref(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        lock_path = repo_root / "ci" / "inputs.lock.json"
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        self.assertNotIn(
            "akmods_upstream_ref",
            data,
            "ci/inputs.lock.json must not pin akmods_upstream_ref; it comes from ci/defaults.json",
        )

    def test_lock_replay_without_akmods_ref_falls_back_to_defaults(self) -> None:
        lock_payload = {
            "version": 1,
            "base_image": "ghcr.io/example/base@sha256:deadbeef",
            "build_container": "ghcr.io/example/build@sha256:cafef00d",
            "zfs_minor_version": "2.4",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "inputs.lock.json"
            lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")
            env = {
                "USE_INPUT_LOCK": "true",
                "LOCK_FILE": str(lock_path),
                "BUILD_CONTAINER_REF": "ghcr.io/example/build@sha256:cafef00d",
                "DEFAULT_AKMODS_REF": "a" * 40,
            }
            with patch.dict(os.environ, env, clear=False):
                configured = resolve_configured_inputs()

        self.assertTrue(configured.use_input_lock)
        self.assertEqual(configured.base_image_ref, "ghcr.io/example/base@sha256:deadbeef")
        self.assertEqual(configured.zfs_minor_version, "2.4")
        self.assertEqual(configured.akmods_upstream_ref, "a" * 40)

    def test_lock_replay_pins_the_exact_zfs_patch_version(self) -> None:
        # Replay must reuse the locked patch version. Re-resolving it live
        # would make a replay build a different ZFS than the run it reproduces,
        # because the cache check now requires an exact version match.
        lock_payload = {
            "version": 1,
            "base_image": "ghcr.io/example/base@sha256:deadbeef",
            "build_container": "ghcr.io/example/build@sha256:cafef00d",
            "zfs_minor_version": "2.4",
            "zfs_version": "2.4.1",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "inputs.lock.json"
            lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")
            env = {
                "USE_INPUT_LOCK": "true",
                "LOCK_FILE": str(lock_path),
                "BUILD_CONTAINER_REF": "ghcr.io/example/build@sha256:cafef00d",
                "DEFAULT_AKMODS_REF": "a" * 40,
            }
            with patch.dict(os.environ, env, clear=False):
                configured = resolve_configured_inputs()

        self.assertEqual(configured.locked_zfs_version, "2.4.1")

    def test_non_lock_runs_do_not_pin_a_zfs_patch_version(self) -> None:
        env = {
            "USE_INPUT_LOCK": "false",
            "LOCK_FILE": "ci/inputs.lock.json",
            "BUILD_CONTAINER_REF": "ghcr.io/example/build@sha256:cafef00d",
            "DEFAULT_AKMODS_REF": "a" * 40,
            "DEFAULT_ZFS_MINOR_VERSION": "2.4",
        }
        with patch.dict(os.environ, env, clear=False):
            configured = resolve_configured_inputs()

        # Empty means "resolve the newest patch live", which is what a normal
        # (non-replay) build should do.
        self.assertEqual(configured.locked_zfs_version, "")


class LockFileReplayValidationTests(unittest.TestCase):
    """
    Replay mode (`workflow_dispatch` with `use_input_lock=true`) is not part of
    the normal schedule/push run path, and no dispatch of `build.yml` so far has
    set it, so a stale or malformed `ci/inputs.lock.json` is only ever caught by
    these guards on the rare run that actually replays it. Each one fails closed
    instead of silently proceeding with an unverified or mismatched input.
    """

    BUILD_REF = "ghcr.io/example/build@sha256:cafef00d"

    def _configure(self, lock_payload: dict, **env_overrides: str):
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "inputs.lock.json"
            lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")
            env = {
                "USE_INPUT_LOCK": "true",
                "LOCK_FILE": str(lock_path),
                "BUILD_CONTAINER_REF": self.BUILD_REF,
                "DEFAULT_AKMODS_REF": "a" * 40,
                "DEFAULT_ZFS_MINOR_VERSION": "2.3",
            }
            env.update(env_overrides)
            with patch.dict(os.environ, env, clear=False):
                return resolve_configured_inputs()

    def _refusal(self, lock_payload: dict) -> str:
        with self.assertRaises(CiToolError) as caught:
            self._configure(lock_payload)
        return str(caught.exception)

    def test_load_lock_file_missing_path_names_the_path(self) -> None:
        with self.assertRaises(CiToolError) as caught:
            _load_lock_file("/nonexistent/inputs.lock.json")

        self.assertEqual(
            str(caught.exception),
            "Replay lock file not found: /nonexistent/inputs.lock.json",
        )

    def test_replay_of_a_missing_lock_file_refuses_before_reading_defaults(self) -> None:
        env = {
            "USE_INPUT_LOCK": "TRUE",
            "LOCK_FILE": "/nonexistent/inputs.lock.json",
            "BUILD_CONTAINER_REF": self.BUILD_REF,
            "DEFAULT_AKMODS_REF": "a" * 40,
        }
        with (
            patch.dict(os.environ, env, clear=False),
            self.assertRaises(CiToolError) as caught,
        ):
            resolve_configured_inputs()

        # Upper-case TRUE still selects replay: the dispatch input is a string
        # and the comparison is case-insensitive.
        self.assertEqual(
            str(caught.exception),
            "Replay lock file not found: /nonexistent/inputs.lock.json",
        )

    def test_lock_replay_missing_base_image_raises(self) -> None:
        message = self._refusal(
            {"version": 1, "build_container": self.BUILD_REF, "zfs_minor_version": "2.4"}
        )

        self.assertEqual(message, "Lock file missing required field: base_image")

    def test_lock_replay_base_image_placeholder_raises(self) -> None:
        message = self._refusal(
            {
                "version": 1,
                "base_image": "ghcr.io/example/base@REPLACE_ME",
                "build_container": self.BUILD_REF,
                "zfs_minor_version": "2.4",
            }
        )

        self.assertEqual(message, "Lock file base_image still contains placeholder value")

    def test_lock_replay_build_container_placeholder_raises(self) -> None:
        message = self._refusal(
            {
                "version": 1,
                "base_image": "ghcr.io/example/base@sha256:deadbeef",
                "build_container": "ghcr.io/example/build@REPLACE_ME",
                "zfs_minor_version": "2.4",
            }
        )

        # The placeholder check comes before the mismatch check, so the message
        # names the template problem rather than a confusing mismatch.
        self.assertEqual(message, "Lock file build_container still contains placeholder value")

    def test_lock_replay_build_container_mismatch_raises(self) -> None:
        # The build container is no longer settable per run (it selects the
        # image for a privileged job), so a lock file pinned to a different
        # one than the current BUILD_CONTAINER_REF must fail the replay
        # instead of silently building with today's container.
        message = self._refusal(
            {
                "version": 1,
                "base_image": "ghcr.io/example/base@sha256:deadbeef",
                "build_container": "ghcr.io/example/build@sha256:other",
                "zfs_minor_version": "2.4",
            }
        )

        self.assertTrue(
            message.startswith(
                "Replay mismatch: build container "
                f"({self.BUILD_REF}) does not match lock file "
                "(ghcr.io/example/build@sha256:other)."
            ),
            message,
        )
        self.assertIn(
            "set DEFAULT_BUILD_CONTAINER_IMAGE in ci/defaults.json to "
            "ghcr.io/example/build@sha256:other",
            message,
        )

    def test_lock_replay_without_build_container_uses_the_current_one(self) -> None:
        # build_container is optional in the lock file. Leaving it out is not a
        # mismatch: the replay runs on the current, reviewed build container.
        configured = self._configure(
            {"version": 1, "base_image": "ghcr.io/example/base@sha256:deadbeef"}
        )

        self.assertEqual(configured.build_container_ref, self.BUILD_REF)

    def test_lock_replay_without_zfs_minor_falls_back_to_the_default(self) -> None:
        configured = self._configure(
            {"version": 1, "base_image": "ghcr.io/example/base@sha256:deadbeef"}
        )

        self.assertEqual(configured.zfs_minor_version, "2.3")
        self.assertEqual(configured.locked_zfs_version, "")

    def test_lock_replay_uses_the_locked_akmods_ref_over_the_default(self) -> None:
        configured = self._configure(
            {
                "version": 1,
                "base_image": "ghcr.io/example/base@sha256:deadbeef",
                "akmods_upstream_ref": "b" * 40,
            }
        )

        self.assertEqual(configured.akmods_upstream_ref, "b" * 40)


class DetectBaseImageKernelReleasesTests(unittest.TestCase):
    """
    The `/lib/modules` probe runs on every scheduled build, but only its happy
    path does. The empty-result guard fails closed so a base image that carries
    no kernel directory can never be pinned as "the supported primary kernel",
    and nothing else in the pipeline re-checks that.
    """

    def test_returns_kernel_releases_in_natural_sort_order(self) -> None:
        with (
            patch("ci_tools.resolve_build_inputs.run_cmd_with_retries"),
            patch(
                "ci_tools.resolve_build_inputs.run_cmd",
                return_value="6.16.4-200.fc43.x86_64\n6.16.10-200.fc43.x86_64\n",
            ) as run_cmd_mock,
        ):
            detected = detect_base_image_kernel_releases("ghcr.io/example/base@sha256:deadbeef")

        self.assertEqual(
            detected,
            ["6.16.4-200.fc43.x86_64", "6.16.10-200.fc43.x86_64"],
        )
        argv = run_cmd_mock.call_args.args[0]
        # The probe must read the image's own filesystem, not a metadata label:
        # installonly kernels can leave more than one kernel in the merged root.
        self.assertEqual(argv[:2], ["podman", "run"])
        self.assertIn("ghcr.io/example/base@sha256:deadbeef", argv)
        # Only the directories directly under it: each one is a kernel release, and
        # anything deeper (`build`, `kernel`) would be read as one.
        self.assertEqual(argv[:5], ["podman", "run", "--rm", "--entrypoint", "/bin/sh"])
        self.assertEqual(
            argv[-2:],
            ["-lc", "find /lib/modules -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'"],
        )

    def test_empty_module_directory_listing_raises_with_image_ref(self) -> None:
        with (
            patch("ci_tools.resolve_build_inputs.run_cmd_with_retries"),
            # `find ... -printf '%f\n'` prints nothing when no directory matches.
            patch("ci_tools.resolve_build_inputs.run_cmd", return_value=""),
            self.assertRaises(CiToolError) as caught,
        ):
            detect_base_image_kernel_releases("ghcr.io/example/base@sha256:deadbeef")

        self.assertEqual(
            str(caught.exception),
            "No installed kernel directories found in ghcr.io/example/base@sha256:deadbeef",
        )

    def test_the_image_is_pulled_through_the_retrying_wrapper_before_the_probe(self) -> None:
        # The regression this guards: `podman run` pulling the image implicitly,
        # with nothing retrying the transfer. One truncated blob from a registry
        # CDN then ends the build at its first step.
        with (
            patch(
                "ci_tools.resolve_build_inputs.run_cmd_with_retries",
                return_value="",
            ) as pull_mock,
            patch(
                "ci_tools.resolve_build_inputs.run_cmd",
                return_value="6.16.4-200.fc43.x86_64\n",
            ) as run_cmd_mock,
        ):
            detect_base_image_kernel_releases("ghcr.io/example/base@sha256:deadbeef")

        pull_argv = pull_mock.call_args.args[0]
        self.assertEqual(pull_argv[:2], ["podman", "pull"])
        # Pinned by digest, and the same reference the probe then runs against,
        # so the retried transfer cannot fetch one image and the probe read
        # another.
        self.assertEqual(pull_argv[-1], "ghcr.io/example/base@sha256:deadbeef")
        self.assertIn("ghcr.io/example/base@sha256:deadbeef", run_cmd_mock.call_args.args[0])
        self.assertEqual(
            pull_mock.call_args.kwargs,
            {
                "capture_output": False,
                "timeout": REGISTRY_TRANSFER_TIMEOUT / REGISTRY_RETRY_ATTEMPTS,
            },
        )
        # Belt and braces: podman retries within the invocation as well.
        self.assertEqual(
            pull_argv[pull_argv.index("--retry") + 1],
            str(REGISTRY_RETRY_ATTEMPTS),
        )

    def test_a_pull_that_exhausts_its_retries_raises_without_probing(self) -> None:
        # A failed transfer must not fall through to `podman run` against an
        # image that is not there: that turns a clear transfer error into an
        # obscure one.
        with (
            patch(
                "ci_tools.resolve_build_inputs.run_cmd_with_retries",
                side_effect=CiToolError("Command failed after 3 attempts: unexpected EOF"),
            ),
            patch("ci_tools.resolve_build_inputs.run_cmd") as run_cmd_mock,
            self.assertRaises(CiToolError) as caught,
        ):
            detect_base_image_kernel_releases("ghcr.io/example/base@sha256:deadbeef")

        self.assertIn("unexpected EOF", str(caught.exception))
        run_cmd_mock.assert_not_called()


class ResolveBuildInputsRegistryGuardTests(unittest.TestCase):
    """
    `resolve_build_inputs()` runs on every scheduled build, so its happy path is
    exercised in production daily. Its registry guards are not: they only fire
    when skopeo returns a manifest missing a name, digest, or the
    `ostree.linux` label, which a green build never produces. Each one refuses
    to continue rather than pin an image by a value it could not read.
    """

    BASE_REF = "ghcr.io/example/aurora:43"
    BUILD_REF = "ghcr.io/example/build:latest"
    BASE_DIGEST = "sha256:deadbeef"
    VERSION_LABEL = "43.20260901.1"

    def _env(self, **overrides: str) -> dict:
        env = {
            "USE_INPUT_LOCK": "false",
            "LOCK_FILE": "ci/inputs.lock.json",
            "BUILD_CONTAINER_REF": self.BUILD_REF,
            "DEFAULT_BASE_IMAGE": self.BASE_REF,
            "DEFAULT_ZFS_MINOR_VERSION": "2.4",
            "DEFAULT_AKMODS_REF": "a" * 40,
            "AKMODS_UPSTREAM_REF": "",
            "AKMODS_UPSTREAM_TRACK": "",
            "AKMODS_UPSTREAM_REPO": "",
        }
        env.update(overrides)
        return env

    def _base_inspect(self, **overrides) -> dict:
        payload = {
            "Name": "ghcr.io/example/aurora",
            "Digest": self.BASE_DIGEST,
            "Labels": {
                "ostree.linux": "6.16.10-200.fc43.x86_64",
                "org.opencontainers.image.version": self.VERSION_LABEL,
            },
        }
        payload.update(overrides)
        return payload

    def _build_inspect(self) -> dict:
        return {"Name": "ghcr.io/example/build", "Digest": "sha256:cafef00d"}

    def _resolve(
        self,
        *,
        base_inspect: dict,
        build_inspect: dict,
        digest_lookup=None,
        env=None,
        latest_label: str = "2.4.0",
        selected: str = "2.4.1",
        verify_error: Exception | None = None,
    ):
        def inspect_json(ref: str) -> dict:
            if "aurora" in ref:
                return base_inspect
            return build_inspect

        if digest_lookup is None:

            def digest_lookup(ref: str) -> str:
                return self.BASE_DIGEST if ref.endswith(f":{self.VERSION_LABEL}") else "sha256:other"

        with (
            patch.dict(os.environ, self._env(**(env or {})), clear=False),
            patch("ci_tools.resolve_build_inputs.skopeo_inspect_json", side_effect=inspect_json),
            patch("ci_tools.resolve_build_inputs.skopeo_inspect_digest", side_effect=digest_lookup),
            # The base-image pull is a real registry transfer, stubbed here for
            # the same reason skopeo is: these cases are about the guards, not
            # about the network.
            patch(
                "ci_tools.resolve_build_inputs.run_cmd_with_retries", return_value=""
            ) as self.base_pull,
            patch(
                "ci_tools.resolve_build_inputs.cosign_verify", side_effect=verify_error
            ) as self.base_verify,
            patch(
                "ci_tools.resolve_build_inputs.run_cmd",
                return_value="6.16.4-200.fc43.x86_64\n6.16.10-200.fc43.x86_64\n",
            ) as self.base_run,
            patch(
                "ci_tools.resolve_build_inputs.read_latest_zfs_version_label",
                return_value=latest_label,
            ),
            patch(
                "ci_tools.resolve_build_inputs.select_zfs_version",
                return_value=selected,
            ) as latest_zfs,
        ):
            return resolve_build_inputs(), latest_zfs

    def test_resolves_pinned_refs_and_newest_kernel_on_the_happy_path(self) -> None:
        resolution, latest_zfs = self._resolve(
            base_inspect=self._base_inspect(),
            build_inspect=self._build_inspect(),
        )
        inputs = resolution.inputs

        self.assertEqual(inputs.base_image_pinned, f"ghcr.io/example/aurora@{self.BASE_DIGEST}")
        self.assertEqual(inputs.base_image_tag, self.VERSION_LABEL)
        self.assertEqual(inputs.build_container_pinned, "ghcr.io/example/build@sha256:cafef00d")
        self.assertEqual(inputs.build_container_digest, "sha256:cafef00d")
        # The newest installed kernel wins, not the label, and not list order.
        self.assertEqual(inputs.kernel_release, "6.16.10-200.fc43.x86_64")
        self.assertEqual(
            inputs.detected_kernel_releases,
            ("6.16.4-200.fc43.x86_64", "6.16.10-200.fc43.x86_64"),
        )
        self.assertEqual(inputs.version, "43")
        self.assertEqual(inputs.zfs_version, "2.4.1")
        self.assertEqual(inputs.zfs_minor_version, "2.4")
        self.assertEqual(inputs.latest_zfs_minor_version, "2.4")
        # The selection reads the base image's own kernel label and the floor
        # `:latest` sets.
        latest_zfs.assert_called_once_with(
            configured_line="2.4",
            latest_zfs_version="2.4.0",
            kernel_release="6.16.10-200.fc43.x86_64",
        )
        self.assertEqual(resolution.label_kernel_release, "6.16.10-200.fc43.x86_64")

    def test_the_pinned_base_image_is_verified_against_the_upstream_key(self) -> None:
        self._resolve(base_inspect=self._base_inspect(), build_inspect=self._build_inspect())
        # The digest, not the tag: a tag could move between the check and the pull.
        self.base_verify.assert_called_once_with(
            f"ghcr.io/example/aurora@{self.BASE_DIGEST}", key_path=str(BASE_IMAGE_PUBLIC_KEY)
        )
        self.assertTrue(
            BASE_IMAGE_PUBLIC_KEY.read_text(encoding="utf-8").startswith("-----BEGIN PUBLIC KEY-----")
        )

    def test_an_unverified_base_image_is_never_pulled_or_run(self) -> None:
        with self.assertRaisesRegex(CiToolError, "no signatures found"):
            self._resolve(
                base_inspect=self._base_inspect(),
                build_inspect=self._build_inspect(),
                verify_error=CiToolError("no signatures found"),
            )
        self.base_pull.assert_not_called()
        self.base_run.assert_not_called()

    def test_a_move_to_a_newer_line_is_what_the_outputs_name(self) -> None:
        resolution, _latest_zfs = self._resolve(
            base_inspect=self._base_inspect(),
            build_inspect=self._build_inspect(),
            selected="2.5.1",
        )
        self.assertEqual(resolution.inputs.zfs_version, "2.5.1")
        self.assertEqual(resolution.inputs.zfs_minor_version, "2.5")
        self.assertEqual(resolution.inputs.latest_zfs_minor_version, "2.4")

    def test_an_unknown_latest_line_is_recorded_as_empty(self) -> None:
        for label in ("", "garbage"):
            with self.subTest(label=label):
                resolution, latest_zfs = self._resolve(
                    base_inspect=self._base_inspect(),
                    build_inspect=self._build_inspect(),
                    latest_label=label,
                )
                self.assertEqual(resolution.inputs.latest_zfs_minor_version, "")
                self.assertEqual(latest_zfs.call_args.kwargs["latest_zfs_version"], label)

    def test_a_candidate_tag_the_registry_cannot_resolve_is_skipped(self) -> None:
        # lookup_digest turns a failed skopeo lookup into "no match" so the
        # search moves on to the next candidate instead of ending the run.
        def digest_lookup(ref: str) -> str:
            if ref.endswith(f":{self.VERSION_LABEL}"):
                raise CiToolError("manifest unknown")
            if ref.endswith(":43-20260901.1"):
                return self.BASE_DIGEST
            return "sha256:other"

        resolution, _latest_zfs = self._resolve(
            base_inspect=self._base_inspect(),
            build_inspect=self._build_inspect(),
            digest_lookup=digest_lookup,
        )

        self.assertEqual(resolution.inputs.base_image_tag, "43-20260901.1")
        self.assertEqual(resolution.candidate_tags[0], self.VERSION_LABEL)

    def test_base_image_without_digest_raises_before_any_pinning(self) -> None:
        with self.assertRaises(CiToolError) as caught:
            self._resolve(
                base_inspect=self._base_inspect(Digest=""),
                build_inspect=self._build_inspect(),
            )

        self.assertEqual(
            str(caught.exception),
            f"Failed to resolve base image digest for {self.BASE_REF}",
        )

    def test_base_image_without_name_raises_before_any_pinning(self) -> None:
        with self.assertRaises(CiToolError) as caught:
            self._resolve(
                base_inspect=self._base_inspect(Name=""),
                build_inspect=self._build_inspect(),
            )

        self.assertEqual(
            str(caught.exception),
            f"Failed to resolve base image digest for {self.BASE_REF}",
        )

    def test_base_image_without_ostree_linux_label_raises(self) -> None:
        # Without this label there is no declared kernel to compare the
        # detected ones against, so the run cannot report a label/directory
        # mismatch at all.
        with self.assertRaises(CiToolError) as caught:
            self._resolve(
                base_inspect=self._base_inspect(
                    Labels={"org.opencontainers.image.version": self.VERSION_LABEL}
                ),
                build_inspect=self._build_inspect(),
            )

        self.assertEqual(
            str(caught.exception),
            f"Failed to read ostree.linux label from {self.BASE_REF}",
        )

    def test_build_container_without_digest_raises(self) -> None:
        with self.assertRaises(CiToolError) as caught:
            self._resolve(
                base_inspect=self._base_inspect(),
                build_inspect={"Name": "ghcr.io/example/build", "Digest": ""},
            )

        self.assertEqual(
            str(caught.exception),
            f"Failed to resolve build container digest for {self.BUILD_REF}",
        )

    def test_build_container_without_name_raises(self) -> None:
        with self.assertRaises(CiToolError) as caught:
            self._resolve(
                base_inspect=self._base_inspect(),
                build_inspect={"Name": "", "Digest": "sha256:cafef00d"},
            )

        self.assertEqual(
            str(caught.exception),
            f"Failed to resolve build container digest for {self.BUILD_REF}",
        )

    def test_a_lock_replay_reuses_the_locked_zfs_patch_without_a_live_lookup(self) -> None:
        # The replay half of resolve_build_inputs(): the locked patch version is
        # what ships, and nothing asks OpenZFS for a newer one.
        lock_payload = {
            "version": 1,
            "base_image": self.BASE_REF,
            "build_container": self.BUILD_REF,
            "zfs_minor_version": "2.4",
            "zfs_version": "2.4.0",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "inputs.lock.json"
            lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")
            resolution, latest_zfs = self._resolve(
                base_inspect=self._base_inspect(),
                build_inspect=self._build_inspect(),
                env={"USE_INPUT_LOCK": "true", "LOCK_FILE": str(lock_path)},
            )

        self.assertTrue(resolution.inputs.use_input_lock)
        self.assertEqual(resolution.inputs.zfs_version, "2.4.0")
        self.assertEqual(resolution.inputs.zfs_minor_version, "2.4")
        latest_zfs.assert_not_called()

    def _replay_by_digest(self, published: dict[str, str]):
        """Resolve a lock whose base image is a digest, against a registry holding `published` tags."""

        def digest_lookup(ref: str) -> str:
            tag = ref.rsplit(":", 1)[1]
            if tag not in published:
                raise CiToolError(f"manifest unknown: {tag}")
            return published[tag]

        lock_payload = {
            "version": 1,
            "base_image": f"ghcr.io/example/aurora@{self.BASE_DIGEST}",
            "build_container": self.BUILD_REF,
            "zfs_minor_version": "2.4",
            "zfs_version": "2.4.0",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "inputs.lock.json"
            lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")
            resolution, _latest_zfs = self._resolve(
                base_inspect=self._base_inspect(),
                build_inspect=self._build_inspect(),
                digest_lookup=digest_lookup,
                env={
                    "USE_INPUT_LOCK": "true",
                    "LOCK_FILE": str(lock_path),
                    "DEFAULT_BASE_IMAGE": "ghcr.io/example/aurora:stable",
                },
            )
        return resolution

    def test_a_lock_replay_of_a_digest_pinned_stable_base_finds_its_tag(self) -> None:
        # The tags Aurora publishes for one `stable` build. None equals the
        # version label `43.20260901.1`: the bare form has no build number.
        resolution = self._replay_by_digest(
            {
                "stable": "sha256:newer",
                "stable-43.20260901": self.BASE_DIGEST,
                "stable-20260901": self.BASE_DIGEST,
                "stable-43.20260901.1": self.BASE_DIGEST,
                "stable-20260901.1": self.BASE_DIGEST,
                "43.20260901": self.BASE_DIGEST,
                # The separate `latest` build of the same day.
                "latest-20260901.1": "sha256:latest-stream",
                "43-20260901.1": "sha256:latest-stream",
            }
        )

        self.assertEqual(
            resolution.inputs.base_image_pinned, f"ghcr.io/example/aurora@{self.BASE_DIGEST}"
        )
        self.assertEqual(resolution.inputs.base_image_tag, "stable-20260901.1")

    def test_a_digest_pinned_replay_no_tag_resolves_to_still_fails(self) -> None:
        with self.assertRaisesRegex(CiToolError, "Failed to map digest sha256:deadbeef"):
            self._replay_by_digest(
                {
                    "stable-20260901.1": "sha256:rebuilt",
                    "latest-20260901.1": "sha256:latest-stream",
                    "43-20260901.1": "sha256:latest-stream",
                }
            )

    def test_a_lock_replay_derives_the_line_from_the_locked_zfs_version(self) -> None:
        # A lock whose two fields disagree must not mislabel the build: the line
        # is the one the locked version belongs to.
        lock_payload = {
            "version": 1,
            "base_image": self.BASE_REF,
            "build_container": self.BUILD_REF,
            "zfs_minor_version": "2.4",
            "zfs_version": "2.5.1",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "inputs.lock.json"
            lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")
            resolution, _latest_zfs = self._resolve(
                base_inspect=self._base_inspect(),
                build_inspect=self._build_inspect(),
                env={"USE_INPUT_LOCK": "true", "LOCK_FILE": str(lock_path)},
            )

        self.assertEqual(resolution.inputs.zfs_version, "2.5.1")
        self.assertEqual(resolution.inputs.zfs_minor_version, "2.5")

    def test_a_locked_zfs_version_that_is_not_an_exact_release_keeps_the_locked_line(
        self,
    ) -> None:
        # "2.5" names no X.Y.Z release, so it says nothing about a line and the
        # lock's own zfs_minor_version is left as it is rather than rewritten.
        lock_payload = {
            "version": 1,
            "base_image": self.BASE_REF,
            "build_container": self.BUILD_REF,
            "zfs_minor_version": "2.4",
            "zfs_version": "2.5",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "inputs.lock.json"
            lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")
            resolution, latest_zfs = self._resolve(
                base_inspect=self._base_inspect(),
                build_inspect=self._build_inspect(),
                env={"USE_INPUT_LOCK": "true", "LOCK_FILE": str(lock_path)},
            )

        self.assertEqual(resolution.inputs.zfs_version, "2.5")
        self.assertEqual(resolution.inputs.zfs_minor_version, "2.4")
        latest_zfs.assert_not_called()

    def test_zfs_version_locked_defaults_to_false_and_is_written_as_a_bool_string(self) -> None:
        def build(**extra: bool) -> ResolvedBuildInputs:
            return ResolvedBuildInputs(
                **{
                    field.name: (
                        False
                        if field.type == "bool"
                        else ("a",)
                        if field.name == "detected_kernel_releases"
                        else f"{field.name}-value"
                    )
                    for field in dataclasses.fields(ResolvedBuildInputs)
                    if field.default is dataclasses.MISSING
                },
                **extra,
            )

        self.assertIs(build().zfs_version_locked, False)
        for locked, expected in ((True, "true"), (False, "false")):
            with self.subTest(zfs_version_locked=locked):
                with tempfile.TemporaryDirectory() as temp_dir:
                    output_path = Path(temp_dir) / "github-output"
                    output_path.touch()
                    with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output_path)}):
                        write_resolved_build_outputs(build(zfs_version_locked=locked))
                    written = parse_github_file(output_path)
                self.assertEqual(written["zfs_version_locked"], expected)

    def test_zfs_version_locked_is_true_only_when_a_lock_pinned_the_version(self) -> None:
        fresh, _latest_zfs = self._resolve(
            base_inspect=self._base_inspect(), build_inspect=self._build_inspect()
        )
        self.assertFalse(fresh.inputs.zfs_version_locked)

        for pinned, expected in (("2.4.0", True), ("", False)):
            with self.subTest(locked_zfs_version=pinned):
                lock_payload = {
                    "version": 1,
                    "base_image": self.BASE_REF,
                    "build_container": self.BUILD_REF,
                    "zfs_minor_version": "2.4",
                    "zfs_version": pinned,
                }
                with tempfile.TemporaryDirectory() as temp_dir:
                    lock_path = Path(temp_dir) / "inputs.lock.json"
                    lock_path.write_text(json.dumps(lock_payload), encoding="utf-8")
                    resolution, latest_zfs = self._resolve(
                        base_inspect=self._base_inspect(),
                        build_inspect=self._build_inspect(),
                        env={"USE_INPUT_LOCK": "true", "LOCK_FILE": str(lock_path)},
                    )
                self.assertTrue(resolution.inputs.use_input_lock)
                self.assertIs(resolution.inputs.zfs_version_locked, expected)
                # An empty lock version is selected live, as for a fresh run.
                self.assertEqual(latest_zfs.called, not expected)


class ReadLatestZfsVersionLabelTests(unittest.TestCase):
    ENV: ClassVar[dict[str, str]] = {
        "GITHUB_REPOSITORY_OWNER": "Danathar",
        "IMAGE_NAME": "zfs-aurora-complex",
        "REGISTRY_ACTOR": "actor",
        "REGISTRY_TOKEN": "token",
    }

    def test_reads_the_label_of_latest_with_the_registry_login(self) -> None:
        with patch.dict(os.environ, self.ENV, clear=False), patch(
            "ci_tools.resolve_build_inputs.skopeo_inspect_json_optional",
            return_value={"Labels": {"org.zfs-aurora-complex.zfs-version": "2.5.1"}},
        ) as inspect:
            self.assertEqual(read_latest_zfs_version_label(), "2.5.1")
        inspect.assert_called_once_with(
            "docker://ghcr.io/danathar/zfs-aurora-complex:latest", creds="actor:token"
        )

    def test_no_latest_or_no_label_is_empty(self) -> None:
        for result in (None, {"Labels": {}}, {}):
            with self.subTest(result=result), patch.dict(os.environ, self.ENV, clear=False), patch(
                "ci_tools.resolve_build_inputs.skopeo_inspect_json_optional", return_value=result
            ):
                self.assertEqual(read_latest_zfs_version_label(), "")

    def test_a_registry_error_is_not_read_as_no_floor(self) -> None:
        with patch.dict(os.environ, self.ENV, clear=False), patch(
            "ci_tools.resolve_build_inputs.skopeo_inspect_json_optional",
            side_effect=CiToolError("unauthorized: authentication required"),
        ), self.assertRaisesRegex(CiToolError, "unauthorized"):
            read_latest_zfs_version_label()


class AkmodsRepoUrlRequiredTests(unittest.TestCase):
    """
    A non-SHA akmods ref has to be resolved through `git ls-remote`, which needs
    a repository URL. Both guards keep an unresolvable ref from reaching the
    build as if it were a commit.
    """

    def _env(self, **overrides: str) -> dict:
        wipe = {
            "DEFAULT_AKMODS_REF": "",
            "AKMODS_UPSTREAM_REF": "",
            "AKMODS_UPSTREAM_TRACK": "",
            "AKMODS_UPSTREAM_REPO": "",
        }
        wipe.update(overrides)
        return wipe

    def test_non_sha_ref_without_repo_url_raises(self) -> None:
        defaults = {"AKMODS_UPSTREAM_REF": "", "AKMODS_UPSTREAM_TRACK": "", "AKMODS_UPSTREAM_REPO": ""}
        with (
            patch.dict(os.environ, self._env(AKMODS_UPSTREAM_REF="main"), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch("ci_tools.resolve_build_inputs.git_ls_remote_resolve") as ls_remote,
            self.assertRaises(CiToolError) as caught,
        ):
            _resolve_default_akmods_ref()

        self.assertEqual(
            str(caught.exception),
            "AKMODS_UPSTREAM_REPO is required to resolve non-SHA AKMODS_UPSTREAM_REF",
        )
        ls_remote.assert_not_called()

    def test_tracking_ref_without_repo_url_raises(self) -> None:
        defaults = {"AKMODS_UPSTREAM_REF": "", "AKMODS_UPSTREAM_TRACK": "main", "AKMODS_UPSTREAM_REPO": ""}
        with (
            patch.dict(os.environ, self._env(), clear=False),
            patch("ci_tools.resolve_build_inputs.load_repo_defaults", return_value=defaults),
            patch("ci_tools.resolve_build_inputs.git_ls_remote_resolve") as ls_remote,
            self.assertRaises(CiToolError) as caught,
        ):
            _resolve_default_akmods_ref()

        self.assertEqual(
            str(caught.exception),
            "AKMODS_UPSTREAM_REPO is required to resolve AKMODS_UPSTREAM_TRACK",
        )
        ls_remote.assert_not_called()


class ResolveBuildInputsMainTests(unittest.TestCase):
    """
    Cover `main()`, the command the `prepare-main-akmods` composite action runs.

    The tests above call `resolve_build_inputs()` and inspect the returned
    dataclass. Nothing in them reaches `main()`, and `tests/e2e/` never invokes
    `resolve-build-inputs` (it needs a registry), so the step body that hands
    the resolution to `write_resolved_build_outputs` and reports it was covered
    by neither tier. Everything downstream in that workflow reads those step
    outputs, so a resolution that is computed correctly and then exported wrong
    is indistinguishable from one that was resolved wrong.
    """

    @staticmethod
    def _resolution(
        *,
        label_kernel_release: str = "6.17.4-200.fc43.x86_64",
        candidate_tags: tuple[str, ...] = ("latest-20260906", "latest"),
    ) -> BuildInputResolution:
        # Every field gets a value distinguishable from every other field, so a
        # print or an export that reads the neighbouring attribute is visible
        # rather than matching by coincidence.
        inputs = ResolvedBuildInputs(
            version="43.20260906.1",
            kernel_release="6.17.4-200.fc43.x86_64",
            detected_kernel_releases=("6.17.3-200.fc43.x86_64", "6.17.4-200.fc43.x86_64"),
            base_image_ref="ghcr.io/ublue-os/aurora-main:latest-20260906",
            base_image_name="aurora-main",
            base_image_tag="latest-20260906",
            base_image_pinned="ghcr.io/ublue-os/aurora-main@sha256:base",
            base_image_digest="sha256:base",
            build_container_ref="quay.io/fedora/fedora:43",
            build_container_pinned="quay.io/fedora/fedora@sha256:builder",
            build_container_digest="sha256:builder",
            zfs_minor_version="2.4",
            zfs_version="2.4.1",
            akmods_upstream_ref="0123456789abcdef0123456789abcdef01234567",
            use_input_lock=True,
            lock_file_path="ci/input-lock.json",
        )
        return BuildInputResolution(
            inputs=inputs,
            label_kernel_release=label_kernel_release,
            candidate_tags=candidate_tags,
        )

    def _run_main(self, resolution: BuildInputResolution) -> tuple[str, list]:
        """Run `main()` against `resolution`; return its stdout and export calls."""

        exported: list = []

        with (
            patch(
                "ci_tools.resolve_build_inputs.resolve_build_inputs",
                return_value=resolution,
            ),
            patch(
                "ci_tools.resolve_build_inputs.write_resolved_build_outputs",
                side_effect=lambda inputs: exported.append(inputs),
            ),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            main()

        return stdout.getvalue(), exported

    def test_the_resolved_inputs_are_the_object_handed_to_the_exporter(self) -> None:
        resolution = self._resolution()

        _stdout, exported = self._run_main(resolution)

        # Identity, not equality: this pins that `resolution.inputs` is what
        # gets exported, rather than some re-derived or default-constructed
        # object that happens to compare equal today.
        self.assertEqual(len(exported), 1)
        self.assertIs(exported[0], resolution.inputs)

    def test_the_log_names_the_pinned_refs_the_build_will_actually_use(self) -> None:
        stdout, _exported = self._run_main(self._resolution())

        # The pinned (digest) refs, not the floating ones: a reviewer reading
        # the job log has to be able to tell which image content was built
        # against, and `base_image_ref` sitting next to `base_image_pinned` in
        # the dataclass is an easy line to print by mistake.
        self.assertIn(
            "Resolved base image: ghcr.io/ublue-os/aurora-main@sha256:base\n", stdout
        )
        self.assertIn("Resolved base image tag: aurora-main:latest-20260906\n", stdout)
        self.assertIn(
            "Resolved build container: quay.io/fedora/fedora@sha256:builder\n", stdout
        )
        self.assertIn("Supported primary kernel release: 6.17.4-200.fc43.x86_64\n", stdout)
        self.assertIn(
            "Detected kernel releases in base image: "
            "6.17.3-200.fc43.x86_64 6.17.4-200.fc43.x86_64\n",
            stdout,
        )
        self.assertIn("Fedora version: 43.20260906.1\n", stdout)
        self.assertIn("ZFS minor version: 2.4\n", stdout)
        self.assertIn("Resolved ZFS version: 2.4.1\n", stdout)

    def test_a_label_that_disagrees_with_the_newest_module_directory_is_reported(
        self,
    ) -> None:
        # The base image's own kernel label and the newest directory under
        # /lib/modules can disagree after an upstream rebuild. The build
        # proceeds on the directory, so the mismatch has to be stated or the
        # akmods are silently built against a kernel the label does not name.
        stdout, _exported = self._run_main(
            self._resolution(label_kernel_release="6.17.3-200.fc43.x86_64")
        )

        self.assertIn(
            "Base image label/kernel directory mismatch: "
            "label=6.17.3-200.fc43.x86_64 newest_dir=6.17.4-200.fc43.x86_64\n",
            stdout,
        )

    def test_no_mismatch_is_reported_when_the_label_and_the_directory_agree(self) -> None:
        # The other half of the branch. Without this a mismatch warning printed
        # unconditionally would still pass the test above, and the warning would
        # stop meaning anything.
        stdout, _exported = self._run_main(self._resolution())

        self.assertNotIn("mismatch", stdout)

    def test_the_line_of_latest_before_this_build_is_logged_or_called_unknown(self) -> None:
        # The notice for a line move compares this value with the selected line, so a reader of
        # the log needs to see it, and to see "unknown" rather than an empty value when
        # `:latest` carried no readable label.
        for known, shown in (("2.3", "2.3"), ("", "unknown")):
            with self.subTest(known=known):
                resolution = self._resolution()
                resolution = BuildInputResolution(
                    inputs=dataclasses.replace(resolution.inputs, latest_zfs_minor_version=known),
                    label_kernel_release=resolution.label_kernel_release,
                    candidate_tags=resolution.candidate_tags,
                )
                stdout, _exported = self._run_main(resolution)
                self.assertIn(
                    f"ZFS minor version of :latest before this build: {shown}\n", stdout
                )

    def test_the_candidate_tags_that_were_checked_are_listed(self) -> None:
        stdout, _exported = self._run_main(self._resolution())

        self.assertIn("Base-tag candidates checked: latest-20260906 latest\n", stdout)

    def test_no_candidate_line_is_printed_when_no_tag_had_to_be_searched(self) -> None:
        # An explicitly pinned base image resolves without a search. Printing an
        # empty "candidates checked:" line there reads as "nothing matched".
        stdout, _exported = self._run_main(self._resolution(candidate_tags=()))

        self.assertNotIn("Base-tag candidates checked", stdout)


if __name__ == "__main__":
    unittest.main()
