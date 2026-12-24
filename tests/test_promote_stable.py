"""
Script: tests/test_promote_stable.py
What: Tests for candidate-to-stable promotion in the single-repository flow.
Doing: Verifies the candidate tag naming rule, copy order, digest-preserving flags, the
refusal to promote a candidate tag another run moved, and the refusal to move `latest` backwards.
Why: Promotion is the safety gate that advances `latest`, so it should be covered directly.
Goal: Keep the promotion contract explicit while the workflow evolves.
"""

from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from ci_tools.common import COSIGN_TIMEOUT, REGISTRY_METADATA_TIMEOUT, CiToolError
from ci_tools.promote_stable import (
    list_repository_tags,
    main,
    refuse_moved_candidate_tag,
    refuse_older_than_published,
    refuse_older_zfs_line,
    zfs_version_label,
)


def _env() -> dict[str, str]:
    return {
        "GITHUB_REPOSITORY_OWNER": "Danathar",
        "REGISTRY_ACTOR": "actor",
        "REGISTRY_TOKEN": "token",
        "FEDORA_VERSION": "43",
        "IMAGE_NAME": "zfs-aurora-complex",
        "GITHUB_RUN_NUMBER": "12",
        "GITHUB_SHA": "deadbeefcafefeed",
        "CANDIDATE_DIGEST": "sha256:abc",
    }


class ZfsVersionLabelSignatureTests(unittest.TestCase):
    def test_the_credential_can_only_be_passed_by_name(self) -> None:
        with self.assertRaises(TypeError):
            zfs_version_label("docker://example/image:latest", "actor:token")


class PromoteStableTests(unittest.TestCase):
    def setUp(self) -> None:
        # Run 12 is promoting; the newest published audit tag is from run 11.
        tags = patch(
            "ci_tools.promote_stable.list_repository_tags",
            return_value=["latest", "stable-11-c0ffee1", "candidate-deadbee-43"],
        )
        self.list_tags = tags.start()
        self.addCleanup(tags.stop)
        # The candidate and `latest` both run OpenZFS 2.4 unless a test says otherwise.
        self.zfs_labels = {"latest": "2.4.3", "candidate": "2.4.4"}

        def label(image_ref: str, *, creds: str) -> str | None:
            self.assertEqual(creds, "actor:token")
            key = "latest" if image_ref.endswith(":latest") else "candidate"
            return self.zfs_labels[key]

        labels = patch("ci_tools.promote_stable.zfs_version_label", side_effect=label)
        self.zfs_version_label = labels.start()
        self.addCleanup(labels.stop)

    def test_promotes_audit_tag_before_latest_with_digest_preserving_flags(self) -> None:
        with patch.dict(os.environ, _env(), clear=True):
            with patch(
                "ci_tools.promote_stable.skopeo_inspect_digest",
                return_value="sha256:abc",
            ) as digest_lookup, patch(
                "ci_tools.promote_stable.skopeo_copy"
            ) as skopeo_copy, patch("ci_tools.promote_stable.run_cmd"):
                main()

            digest_lookup.assert_any_call(
                "docker://ghcr.io/danathar/zfs-aurora-complex:candidate-deadbee-43",
                creds="actor:token",
            )
            self.assertEqual(skopeo_copy.call_count, 2)

            # Audit tag is copied first.
            self.assertEqual(
                skopeo_copy.call_args_list[0].args[:2],
                (
                    "docker://ghcr.io/danathar/zfs-aurora-complex@sha256:abc",
                    "docker://ghcr.io/danathar/zfs-aurora-complex:stable-12-deadbee",
                ),
            )
            # `latest` is copied second.
            self.assertEqual(
                skopeo_copy.call_args_list[1].args[:2],
                (
                    "docker://ghcr.io/danathar/zfs-aurora-complex@sha256:abc",
                    "docker://ghcr.io/danathar/zfs-aurora-complex:latest",
                ),
            )
            for call in skopeo_copy.call_args_list:
                self.assertEqual(call.kwargs.get("creds"), "actor:token")
                self.assertTrue(call.kwargs.get("preserve_digests"))
                self.assertEqual(call.kwargs.get("multi_arch"), "all")

    def test_fails_before_copy_when_candidate_digest_lookup_fails(self) -> None:
        def fail_digest_lookup(image_ref: str, *, creds: str) -> str:
            del creds
            raise CiToolError(f"Missing digest in skopeo inspect output for {image_ref}")

        with (
            patch.dict(os.environ, _env(), clear=True),
            patch(
                "ci_tools.promote_stable.skopeo_inspect_digest",
                side_effect=fail_digest_lookup,
            ),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            self.assertRaises(CiToolError) as context,
        ):
            main()

        self.assertIn("candidate-deadbee-43", str(context.exception))
        skopeo_copy.assert_not_called()

    def test_fails_when_audit_copy_fails_before_latest_copy(self) -> None:
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.run_cmd"),
            patch(
                "ci_tools.promote_stable.skopeo_copy",
                side_effect=CiToolError("copy audit failed"),
            ) as skopeo_copy,
            self.assertRaises(CiToolError) as context,
        ):
            main()

        self.assertIn("copy audit failed", str(context.exception))
        self.assertEqual(skopeo_copy.call_count, 1)
        self.assertEqual(
            skopeo_copy.call_args.args[:2],
            (
                "docker://ghcr.io/danathar/zfs-aurora-complex@sha256:abc",
                "docker://ghcr.io/danathar/zfs-aurora-complex:stable-12-deadbee",
            ),
        )

    def test_fails_when_latest_copy_fails_after_audit_copy(self) -> None:
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.run_cmd"),
            patch(
                "ci_tools.promote_stable.skopeo_copy",
                side_effect=[None, CiToolError("copy latest failed")],
            ) as skopeo_copy,
            self.assertRaises(CiToolError) as context,
        ):
            main()

        self.assertIn("copy latest failed", str(context.exception))
        self.assertEqual(skopeo_copy.call_count, 2)
        self.assertEqual(
            skopeo_copy.call_args_list[1].args[:2],
            (
                "docker://ghcr.io/danathar/zfs-aurora-complex@sha256:abc",
                "docker://ghcr.io/danathar/zfs-aurora-complex:latest",
            ),
        )

    def test_fails_when_destination_digest_does_not_match_candidate(self) -> None:
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch(
                "ci_tools.promote_stable.skopeo_inspect_digest",
                # First call resolves the candidate digest; second call (the
                # post-audit-copy verification) returns a different digest.
                side_effect=["sha256:abc", "sha256:different"],
            ),
            patch("ci_tools.promote_stable.run_cmd"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            self.assertRaises(CiToolError) as context,
        ):
            main()

        self.assertIn("Promoted digest mismatch", str(context.exception))
        self.assertIn("sha256:different", str(context.exception))
        self.assertIn("sha256:abc", str(context.exception))
        skopeo_copy.assert_called_once()

    def test_verifies_candidate_signature_by_digest_before_any_tag_moves(self) -> None:
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch("ci_tools.promote_stable.run_cmd") as run_cmd,
        ):
            main()

        run_cmd.assert_called_once()
        verify_args = run_cmd.call_args.args[0]
        self.assertEqual(verify_args[0], "cosign")
        self.assertEqual(verify_args[1], "verify")
        # Verification must name the immutable digest, never a movable tag.
        self.assertEqual(
            verify_args[-1], "ghcr.io/danathar/zfs-aurora-complex@sha256:abc"
        )
        self.assertIn("--new-bundle-format=false", verify_args)
        self.assertEqual(run_cmd.call_args.kwargs.get("timeout"), COSIGN_TIMEOUT)
        self.assertEqual(skopeo_copy.call_count, 2)

    def test_unsigned_candidate_is_never_promoted(self) -> None:
        # If the candidate digest cannot be verified against the committed
        # public key, `latest` and the audit tag must both stay where they are.
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch(
                "ci_tools.promote_stable.run_cmd",
                side_effect=CiToolError("no matching signatures"),
            ),
            self.assertRaises(CiToolError) as context,
        ):
            main()

        self.assertIn("no matching signatures", str(context.exception))
        skopeo_copy.assert_not_called()

    def test_missing_verification_key_is_refused_before_cosign_or_any_tag_moves(self) -> None:
        # Without the public key there is nothing to verify against, so the
        # promotion must stop before cosign runs and before either tag moves.
        missing = "/nonexistent/zfs-aurora-complex-test/cosign.pub"
        env = _env() | {"COSIGN_PUBLIC_KEY_PATH": missing}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch("ci_tools.promote_stable.run_cmd") as run_cmd,
            self.assertRaises(CiToolError) as context,
        ):
            main()

        self.assertEqual(
            str(context.exception), f"Missing required verification key file: {missing}"
        )
        run_cmd.assert_not_called()
        skopeo_copy.assert_not_called()

    def test_lists_tags_of_the_image_repository_with_credentials(self) -> None:
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy"),
            patch("ci_tools.promote_stable.run_cmd"),
        ):
            main()

        self.list_tags.assert_called_once_with(
            "docker://ghcr.io/danathar/zfs-aurora-complex", creds="actor:token"
        )

    def test_rerun_of_older_build_never_moves_any_tag(self) -> None:
        # Run 12 re-run after run 13 promoted: `latest` would move backwards.
        self.list_tags.return_value = ["latest", "stable-11-c0ffee1", "stable-13-feedfac"]
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch("ci_tools.promote_stable.run_cmd"),
            self.assertRaises(CiToolError) as context,
        ):
            main()

        self.assertIn("run 13", str(context.exception))
        skopeo_copy.assert_not_called()

    def _promote_against(self, published: dict[str, str]) -> None:
        """Run `main()` against a registry whose tags are `published`, updating it on each copy."""
        self.list_tags.return_value = list(published)

        def digest_of(image_ref: str, *, creds: str) -> str:
            self.assertEqual(creds, "actor:token")
            return published[image_ref.rsplit(":", 1)[1]]

        def copy(source: str, destination: str, **_kwargs: object) -> None:
            published[destination.rsplit(":", 1)[1]] = source.split("@", 1)[1]

        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", side_effect=digest_of),
            patch("ci_tools.promote_stable.skopeo_copy", side_effect=copy),
            patch("ci_tools.promote_stable.run_cmd"),
        ):
            main()

    def test_a_rerun_that_built_a_new_image_never_moves_the_audit_tag(self) -> None:
        # Run 12 promoted sha256:first. "Re-run all jobs" then built and signed
        # sha256:abc under the same run number and commit.
        published = {
            "candidate-deadbee-43": "sha256:abc",
            "stable-12-deadbee": "sha256:first",
            "latest": "sha256:first",
        }
        with self.assertRaisesRegex(
            CiToolError,
            "audit tag stable-12-deadbee already holds sha256:first, but this run signed sha256:abc",
        ):
            self._promote_against(published)

        self.assertEqual(published["stable-12-deadbee"], "sha256:first")
        self.assertEqual(published["latest"], "sha256:first")

    def test_a_rerun_finishes_a_promotion_that_stopped_before_latest(self) -> None:
        # The audit copy landed and the `latest` copy did not. "Re-run failed
        # jobs" keeps the digest, so the audit tag already holds it.
        published = {
            "candidate-deadbee-43": "sha256:abc",
            "stable-12-deadbee": "sha256:abc",
            "latest": "sha256:older",
        }
        self._promote_against(published)

        self.assertEqual(published["stable-12-deadbee"], "sha256:abc")
        self.assertEqual(published["latest"], "sha256:abc")

    def test_a_candidate_on_an_older_openzfs_line_never_moves_any_tag(self) -> None:
        # A lock-file replay of an old 2.4 lock, run after `latest` moved to 2.5.
        self.zfs_labels = {"latest": "2.5.1", "candidate": "2.4.4"}
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch("ci_tools.promote_stable.run_cmd"),
            self.assertRaisesRegex(CiToolError, "Refusing to promote OpenZFS 2.4.4: latest runs 2.5.1"),
        ):
            main()

        skopeo_copy.assert_not_called()
        self.zfs_version_label.assert_any_call(
            "docker://ghcr.io/danathar/zfs-aurora-complex@sha256:abc", creds="actor:token"
        )
        self.zfs_version_label.assert_any_call(
            "docker://ghcr.io/danathar/zfs-aurora-complex:latest", creds="actor:token"
        )

    def test_tag_listing_failure_never_moves_any_tag(self) -> None:
        self.list_tags.side_effect = CiToolError("toomanyrequests")
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch("ci_tools.promote_stable.run_cmd"),
            self.assertRaises(CiToolError),
        ):
            main()

        skopeo_copy.assert_not_called()

    def test_a_candidate_tag_moved_by_another_run_never_moves_any_tag(self) -> None:
        # Run 12's promotion failed; run 13 of the same commit, not promoting,
        # pointed the candidate tag at its own image. Re-running run 12's
        # promotion must not publish run 13's image.
        with (
            patch.dict(os.environ, _env(), clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:other"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch("ci_tools.promote_stable.run_cmd") as run_cmd,
            self.assertRaisesRegex(
                CiToolError,
                "candidate-deadbee-43 resolves to sha256:other, but this run signed sha256:abc",
            ),
        ):
            main()

        skopeo_copy.assert_not_called()
        run_cmd.assert_not_called()

    def test_a_missing_signed_digest_never_moves_any_tag(self) -> None:
        env = _env()
        del env["CANDIDATE_DIGEST"]
        with (
            patch.dict(os.environ, env, clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch("ci_tools.promote_stable.run_cmd"),
            self.assertRaisesRegex(CiToolError, "CANDIDATE_DIGEST"),
        ):
            main()

        skopeo_copy.assert_not_called()

    def test_non_numeric_run_number_is_refused(self) -> None:
        env = _env() | {"GITHUB_RUN_NUMBER": "12a"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", return_value="sha256:abc"),
            patch("ci_tools.promote_stable.skopeo_copy") as skopeo_copy,
            patch("ci_tools.promote_stable.run_cmd"),
            self.assertRaises(CiToolError) as context,
        ):
            main()

        self.assertIn("not a run number", str(context.exception))
        skopeo_copy.assert_not_called()


# Two consecutive audit tags in the shape `main()` writes.
PUBLISHED = ["stable-220-e6f14f7", "stable-221-c6d1dee"]


class RefuseOlderThanPublishedTests(unittest.TestCase):
    def test_allows_first_promotion_with_no_audit_tags(self) -> None:
        refuse_older_than_published(run_number="1", tags=["latest", "candidate-deadbee-43"])

    def test_allows_newer_run(self) -> None:
        refuse_older_than_published(run_number="222", tags=PUBLISHED)

    def test_allows_rerun_of_the_newest_promoted_run(self) -> None:
        # A promotion that failed between the audit copy and the `latest` copy,
        # re-run before any newer build promoted, must still finish.
        refuse_older_than_published(run_number="221", tags=PUBLISHED)

    def test_refuses_older_run(self) -> None:
        with self.assertRaises(CiToolError) as context:
            refuse_older_than_published(run_number="220", tags=PUBLISHED)
        self.assertIn("Refusing to promote run 220", str(context.exception))

    def test_compares_run_numbers_numerically_not_as_text(self) -> None:
        with self.assertRaises(CiToolError):
            refuse_older_than_published(run_number="99", tags=["stable-100-e6f14f7"])

    def test_ignores_tags_outside_the_audit_family(self) -> None:
        refuse_older_than_published(
            run_number="5", tags=["stable-999", "stable-999-NOTHEX", "br-stable-999-abc", "999"]
        )


class RefuseMovedCandidateTagTests(unittest.TestCase):
    def test_allows_the_digest_this_run_signed(self) -> None:
        refuse_moved_candidate_tag(
            candidate_tag="candidate-deadbee-43",
            resolved_digest="sha256:abc",
            signed_digest="sha256:abc",
        )

    def test_refuses_any_other_digest(self) -> None:
        with self.assertRaisesRegex(CiToolError, "Refusing to promote: candidate-deadbee-43"):
            refuse_moved_candidate_tag(
                candidate_tag="candidate-deadbee-43",
                resolved_digest="sha256:def",
                signed_digest="sha256:abc",
            )


class RefuseOlderZfsLineTests(unittest.TestCase):
    def test_no_latest_promotes(self) -> None:
        refuse_older_zfs_line(
            candidate_zfs_version="2.3.8", latest_zfs_version=None, configured_line="2.4"
        )

    def test_same_or_newer_line_promotes(self) -> None:
        for candidate in ("2.5.1", "2.5.2", "2.6.1", "3.0.1"):
            with self.subTest(candidate=candidate):
                refuse_older_zfs_line(
                    candidate_zfs_version=candidate,
                    latest_zfs_version="2.5.1",
                    configured_line="2.4",
                )

    def test_an_older_line_is_refused(self) -> None:
        with self.assertRaisesRegex(
            CiToolError, "Refusing to promote OpenZFS 2.4.9: latest runs 2.5.1"
        ):
            refuse_older_zfs_line(
                candidate_zfs_version="2.4.9", latest_zfs_version="2.5.1", configured_line="2.4"
            )

    def test_lines_compare_numerically(self) -> None:
        with self.assertRaisesRegex(CiToolError, "latest runs 2.10.1"):
            refuse_older_zfs_line(
                candidate_zfs_version="2.9.4", latest_zfs_version="2.10.1", configured_line="2.4"
            )

    def test_an_unusable_latest_label_compares_with_the_configured_line(self) -> None:
        for label in ("", "garbage"):
            with self.subTest(label=label):
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    refuse_older_zfs_line(
                        candidate_zfs_version="2.4.4",
                        latest_zfs_version=label,
                        configured_line="2.4",
                    )
                self.assertIn("comparing the candidate's OpenZFS 2.4.4 with the configured", stdout.getvalue())
                with redirect_stdout(io.StringIO()), self.assertRaisesRegex(
                    CiToolError, "older than the configured line 2.4"
                ):
                    refuse_older_zfs_line(
                        candidate_zfs_version="2.3.8",
                        latest_zfs_version=label,
                        configured_line="2.4",
                    )

    def test_an_invalid_configured_line_is_refused_when_latest_has_no_label(self) -> None:
        with self.assertRaisesRegex(CiToolError, "Invalid ZFS minor version"):
            refuse_older_zfs_line(
                candidate_zfs_version="2.4.4", latest_zfs_version="", configured_line="2.4.4"
            )

    def test_a_candidate_without_a_usable_label_is_refused(self) -> None:
        for label in ("", "2.4"):
            with self.subTest(label=label), self.assertRaisesRegex(
                CiToolError, "is not an exact OpenZFS release"
            ):
                refuse_older_zfs_line(
                    candidate_zfs_version=label, latest_zfs_version=None, configured_line="2.4"
                )


class ZfsVersionLabelTests(unittest.TestCase):
    def test_reads_the_label_or_reports_a_missing_image(self) -> None:
        cases = (
            ({"Labels": {"org.zfs-aurora-complex.zfs-version": "2.5.1"}}, "2.5.1"),
            ({"Labels": {}}, ""),
            (None, None),
        )
        for result, expected in cases:
            with self.subTest(result=result), patch(
                "ci_tools.promote_stable.skopeo_inspect_json_optional", return_value=result
            ) as inspect:
                self.assertEqual(zfs_version_label("docker://x:latest", creds="a:b"), expected)
            inspect.assert_called_once_with("docker://x:latest", creds="a:b")


class ListRepositoryTagsTests(unittest.TestCase):
    def test_passes_credentials_as_authfile_and_returns_tags(self) -> None:
        with patch(
            "ci_tools.promote_stable.run_json_cmd",
            return_value={"Repository": "ghcr.io/o/i", "Tags": ["latest", "stable-1-abc"]},
        ) as run_json_cmd:
            tags = list_repository_tags("docker://ghcr.io/o/i", creds="actor:token")

        self.assertEqual(tags, ["latest", "stable-1-abc"])
        command = run_json_cmd.call_args.args[0]
        self.assertEqual(command[:2], ["skopeo", "list-tags"])
        self.assertIn("--authfile", command)
        self.assertEqual(command[-1], "docker://ghcr.io/o/i")
        self.assertNotIn("actor:token", " ".join(command))

    def test_listing_is_given_the_timeout_it_is_asked_for(self) -> None:
        with patch(
            "ci_tools.promote_stable.run_json_cmd", return_value={"Tags": ["latest"]}
        ) as run_json_cmd:
            list_repository_tags("docker://ghcr.io/o/i", creds=None, timeout=15.0)
        self.assertEqual(run_json_cmd.call_args.kwargs["timeout"], 15.0)

    def test_credentials_and_timeout_are_keyword_only(self) -> None:
        with patch("ci_tools.promote_stable.run_json_cmd", return_value={"Tags": []}):
            with self.assertRaises(TypeError):
                list_repository_tags("docker://ghcr.io/o/i", None)  # type: ignore[misc]
            with self.assertRaises(TypeError):
                list_repository_tags("docker://ghcr.io/o/i", None, 15.0)  # type: ignore[misc]

    def test_listing_defaults_to_the_registry_metadata_timeout(self) -> None:
        with patch(
            "ci_tools.promote_stable.run_json_cmd", return_value={"Tags": []}
        ) as run_json_cmd:
            list_repository_tags("docker://ghcr.io/o/i", creds=None)
        self.assertEqual(run_json_cmd.call_args.kwargs["timeout"], REGISTRY_METADATA_TIMEOUT)

    def test_missing_tag_list_fails_closed(self) -> None:
        with (
            patch("ci_tools.promote_stable.run_json_cmd", return_value={"Repository": "x"}),
            self.assertRaises(CiToolError),
        ):
            list_repository_tags("docker://ghcr.io/o/i", creds=None)


if __name__ == "__main__":
    unittest.main()
