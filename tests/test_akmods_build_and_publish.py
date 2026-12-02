"""
Script: tests/test_akmods_build_and_publish.py
What: Tests helper functions used by `ci_tools/akmods_build_and_publish.py`.
Doing: Checks cache-document generation and the primary-kernel-only publish flow.
Why: Catches behavior changes that could break the shared akmods cache build.
Goal: Keep the simplified akmods publish path explicit and reviewable.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from ci_tools import akmods_build_and_publish as script
from ci_tools.akmods_build_and_publish import (
    build_kernel_cache_document,
    kernel_major_minor_patch,
    kernel_name_for_flavor,
)


class AkmodsBuildAndPublishTests(unittest.TestCase):
    def test_kernel_name_for_longterm_flavor(self) -> None:
        self.assertEqual(kernel_name_for_flavor("longterm"), "kernel-longterm")
        self.assertEqual(kernel_name_for_flavor("longterm-lts"), "kernel-longterm")

    def test_kernel_name_for_standard_flavor(self) -> None:
        self.assertEqual(kernel_name_for_flavor("main"), "kernel")

    def test_kernel_major_minor_patch(self) -> None:
        value = kernel_major_minor_patch("6.18.12-200.fc43.x86_64")
        self.assertEqual(value, "6.18.12-200")

    def test_build_kernel_cache_document_default_path(self) -> None:
        payload, cache_path, upstream_build_root = build_kernel_cache_document(
            kernel_release="6.18.12-200.fc43.x86_64",
            kernel_flavor="main",
            akmods_version="43",
            build_root=Path("/tmp/akmods/build"),
            kcpath_override="",
        )

        self.assertEqual(payload["kernel_name"], "kernel")
        self.assertEqual(payload["kernel_major_minor_patch"], "6.18.12-200")
        self.assertEqual(str(upstream_build_root), "/tmp/akmods/build")
        self.assertTrue(payload["KCWD"].endswith("/main-43/KCWD"))
        self.assertTrue(payload["KCPATH"].endswith("/main-43/KCWD/rpms"))
        self.assertTrue(str(cache_path).endswith("/main-43/KCWD/rpms/cache.json"))

    def test_build_kernel_cache_document_with_kcpath_override(self) -> None:
        payload, cache_path, upstream_build_root = build_kernel_cache_document(
            kernel_release="6.18.12-200.fc43.x86_64",
            kernel_flavor="main",
            akmods_version="43",
            build_root=Path("/tmp/akmods/build"),
            kcpath_override="/custom/rpms",
        )

        self.assertEqual(str(upstream_build_root), "/tmp/akmods/build")
        self.assertEqual(payload["KCPATH"], "/custom/rpms")
        self.assertEqual(str(cache_path), "/custom/rpms/cache.json")

    def test_write_kernel_cache_file_exports_upstream_build_root(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "AKMODS_WORKTREE", Path(tempdir)),
            patch.dict(
                script.os.environ,
                {
                    "AKMODS_KERNEL": "main",
                    "AKMODS_VERSION": "43",
                },
                clear=True,
            ),
        ):
            script.write_kernel_cache_file(
                kernel_release="6.18.16-200.fc43.x86_64",
            )

            self.assertEqual(
                script.os.environ["AKMODS_BUILDDIR"],
                f"{tempdir}/build",
            )
            self.assertFalse("KCPATH" in script.os.environ)

    def test_write_kernel_cache_file_preserves_preexisting_kcpath_without_override(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "AKMODS_WORKTREE", Path(tempdir)),
            patch.dict(
                script.os.environ,
                {
                    "AKMODS_KERNEL": "main",
                    "AKMODS_VERSION": "43",
                    "KCPATH": "/preexisting",
                },
                clear=True,
            ),
        ):
            with patch.object(Path, "mkdir"), patch.object(Path, "write_text"):
                script.write_kernel_cache_file(
                    kernel_release="6.18.16-200.fc43.x86_64",
                )

            self.assertEqual(script.os.environ["KCPATH"], "/preexisting")

    def test_build_and_push_records_the_built_image_between_build_and_push(self) -> None:
        # main() patches this function out in the tests below, so the body is
        # asserted here: the cache.json upstream reads has to be on disk with
        # the pinned release in it *before* `just build` runs, the built image
        # has to be recorded between the build and the push, and `just push`
        # has to follow the build rather than race it.
        observed: list[tuple[str, bool]] = []
        local_ref = "localhost/zfs-aurora-complex-akmods:main-43-x86_64"

        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "AKMODS_WORKTREE", Path(tempdir)),
            patch.dict(
                script.os.environ,
                {
                    "AKMODS_KERNEL": "main",
                    "AKMODS_VERSION": "43",
                    "AKMODS_REPO": "zfs-aurora-complex-akmods",
                    "GITHUB_OUTPUT": str(Path(tempdir) / "github-output"),
                },
                clear=True,
            ),
        ):
            cache_json = (
                Path(tempdir) / "build" / "main-43" / "KCWD" / "rpms" / "cache.json"
            )

            def record(args: list[str], **_kwargs: object) -> str:
                observed.append((args[-1], cache_json.exists()))
                return f"{'a' * 64}\n" if args[0] == "podman" else ""

            with (
                patch.object(script, "run_cmd", side_effect=record) as run_cmd,
                contextlib.redirect_stdout(io.StringIO()) as printed,
            ):
                script.build_and_push_kernel_release("6.18.16-200.fc43.x86_64")

            self.assertEqual(observed, [("build", True), (local_ref, True), ("push", True)])
            self.assertEqual(
                run_cmd.call_args_list,
                [
                    call(["just", "build"], cwd=str(Path(tempdir)), capture_output=False),
                    call(["podman", "image", "inspect", "--format", "{{.Id}}", local_ref]),
                    call(["just", "push"], cwd=str(Path(tempdir)), capture_output=False),
                ],
            )
            # The pin step reads this back as AKMODS_BUILT_IMAGE_ID.
            output = (Path(tempdir) / "github-output").read_text(encoding="utf-8")
            self.assertIn("built_image_id<<", output)
            self.assertIn("a" * 64 + "\n", output)
            self.assertIn(
                "Building akmods for kernel release: 6.18.16-200.fc43.x86_64",
                printed.getvalue(),
            )

            payload = json.loads(cache_json.read_text(encoding="utf-8"))
            self.assertEqual(payload["kernel_release"], "6.18.16-200.fc43.x86_64")
            self.assertEqual(payload["kernel_flavor"], "main")

    def test_main_primary_kernel_runs_upstream_manifest_flow(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "AKMODS_WORKTREE", Path(tempdir)),
            patch.object(script, "BUILDAH_TMPDIR", Path(tempdir) / "akmods-tmp"),
            patch.object(script, "build_and_push_kernel_release") as build_release,
            patch.object(script, "run_cmd") as run_cmd,
            patch.dict(
                script.os.environ,
                {
                    "KERNEL_RELEASE": "6.18.16-200.fc43.x86_64",
                    "GITHUB_REPOSITORY_OWNER": "Danathar",
                    "AKMODS_REPO": "zfs-aurora-complex-akmods",
                    "AKMODS_KERNEL": "main",
                    "AKMODS_VERSION": "43",
                },
                clear=False,
            ),
        ):
            script.main()

        build_release.assert_called_once_with("6.18.16-200.fc43.x86_64")
        self.assertEqual(
            run_cmd.call_args_list,
            [
                call(["just", "login"], cwd=str(Path(tempdir)), capture_output=False),
                call(["just", "manifest"], cwd=str(Path(tempdir)), capture_output=False),
            ],
        )

    def test_main_without_kernel_release_stops_before_any_command(self) -> None:
        # The build step is the only caller and always sets KERNEL_RELEASE.
        # Without it there is no built image ID for the pin step to check, so
        # nothing may run: not even `just login`, and above all not `just push`,
        # which would move the shared cache tag.
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "AKMODS_WORKTREE", Path(tempdir)),
            patch.object(script, "run_cmd") as run_cmd,
            patch.dict(script.os.environ, {}, clear=True),
            self.assertRaisesRegex(
                script.CiToolError,
                "^Missing required environment variable: KERNEL_RELEASE$",
            ),
        ):
            script.main()

        run_cmd.assert_not_called()


    def test_main_without_the_akmods_checkout_stops_before_any_command(self) -> None:
        # Every akmods command runs from the clone step's checkout. If it is
        # missing, nothing may run, not even `just login`, and the refusal must
        # come before the KERNEL_RELEASE check so it names the real cause.
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "AKMODS_WORKTREE", Path(tempdir) / "akmods"),
            patch.object(script, "run_cmd") as run_cmd,
            patch.dict(script.os.environ, {}, clear=True),
            self.assertRaisesRegex(
                script.CiToolError,
                f"^Expected akmods checkout at {Path(tempdir) / 'akmods'}$",
            ),
        ):
            script.main()

        run_cmd.assert_not_called()

    def test_main_runs_every_podman_command_with_a_host_backed_tmpdir(self) -> None:
        # #406: with TMPDIR left on the job container's overlay `/var/tmp`,
        # buildah's overlay over the build context fails with "invalid
        # argument". Every akmods command must see the host-backed directory,
        # and the directory and the old TMPDIR must be cleaned up afterwards.
        seen: list[tuple[str, str | None, bool]] = []

        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "AKMODS_WORKTREE", Path(tempdir)),
            patch.object(script, "BUILDAH_TMPDIR", Path(tempdir) / "akmods-tmp"),
            patch.dict(
                script.os.environ,
                {"KERNEL_RELEASE": "6.18.16-200.fc43.x86_64", "TMPDIR": "/previous"},
                clear=True,
            ),
        ):
            tmp = Path(tempdir) / "akmods-tmp"

            def record(args: list[str], **_kwargs: object) -> str:
                seen.append((args[-1], script.os.environ.get("TMPDIR"), tmp.is_dir()))
                return ""

            def build(_release: str) -> None:
                record(["build-and-push"])

            with (
                patch.object(script, "run_cmd", side_effect=record),
                patch.object(script, "build_and_push_kernel_release", side_effect=build),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                script.main()

            self.assertEqual(
                seen,
                [
                    ("login", str(tmp), True),
                    ("build-and-push", str(tmp), True),
                    ("manifest", str(tmp), True),
                ],
            )
            self.assertFalse(tmp.exists())
            self.assertEqual(script.os.environ["TMPDIR"], "/previous")

    def test_the_tmpdir_is_host_backed_and_not_the_build_context(self) -> None:
        # build.yml bind-mounts /var/lib/containers from the host; /tmp/akmods
        # is the build context and must stay where it is.
        self.assertEqual(script.BUILDAH_TMPDIR.parent, Path("/var/lib/containers"))
        self.assertEqual(script.AKMODS_WORKTREE, Path("/tmp/akmods"))
        build = (
            Path(__file__).resolve().parent.parent / ".github" / "workflows" / "build.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("--volume /var/lib/containers:/var/lib/containers", build)

    def test_the_tmpdir_is_cleaned_up_and_restored_when_a_command_fails(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "BUILDAH_TMPDIR", Path(tempdir) / "akmods-tmp"),
            patch.dict(script.os.environ, {}, clear=True),
        ):
            with self.assertRaises(script.CiToolError), script.host_backed_tmpdir():
                raise script.CiToolError("podman build failed")

            self.assertFalse((Path(tempdir) / "akmods-tmp").exists())
            self.assertNotIn("TMPDIR", script.os.environ)

    def test_smoke_build_uses_the_real_builds_volume_form_and_tmpdir(self) -> None:
        calls: list[tuple[list[str], str | None]] = []
        contexts: list[Path] = []

        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "BUILDAH_TMPDIR", Path(tempdir) / "akmods-tmp"),
            patch.dict(script.os.environ, {}, clear=True),
        ):

            def record(args: list[str], **_kwargs: object) -> str:
                calls.append((list(args), script.os.environ.get("TMPDIR")))
                if args[1] == "build":
                    context = Path(args[-1])
                    contexts.append(context)
                    self.assertEqual(context.parent, Path("/tmp"))
                    self.assertEqual(
                        (context / "Containerfile").read_text(encoding="utf-8"),
                        "FROM scratch\nCOPY x /x\n",
                    )
                    self.assertTrue((context / "x").is_file())
                return ""

            with (
                patch.object(script, "run_cmd", side_effect=record),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                script.smoke_main()

            tmp = str(Path(tempdir) / "akmods-tmp")
            context = contexts[0]
            self.assertEqual(
                calls,
                [
                    (
                        [
                            "podman",
                            "build",
                            "-f",
                            str(context / "Containerfile"),
                            "--volume",
                            f"{context / 'volume'}:/tmp/kernel_cache:ro,z",
                            "--tag",
                            script.SMOKE_IMAGE_TAG,
                            str(context),
                        ],
                        tmp,
                    ),
                    (["podman", "rmi", script.SMOKE_IMAGE_TAG], tmp),
                ],
            )
            self.assertFalse(context.exists())

    def test_a_failed_smoke_build_fails_and_cleans_up(self) -> None:
        contexts: list[Path] = []

        def fail(args: list[str], **_kwargs: object) -> str:
            contexts.append(Path(args[-1]))
            raise script.CiToolError("mounting an overlay over build context directory")

        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "BUILDAH_TMPDIR", Path(tempdir) / "akmods-tmp"),
            patch.dict(script.os.environ, {}, clear=True),
            patch.object(script, "run_cmd", side_effect=fail),
            self.assertRaisesRegex(script.CiToolError, "overlay over build context"),
        ):
            script.smoke_main()

        self.assertFalse(contexts[0].exists())

    def test_the_akmods_job_runs_the_smoke_test_on_every_run_before_the_cache_check(self) -> None:
        text = (
            Path(__file__).resolve().parent.parent / ".github" / "workflows" / "build.yml"
        ).read_text(encoding="utf-8")
        job = text.split("\n  build-zfs-akmods:\n", 1)[1].split("\n  sign-akmods-cache:\n", 1)[0]
        step = job.split("- name: Smoke-test podman build in the akmods build container\n", 1)[1]
        step = step.split("\n\n", 1)[0]
        self.assertIn("python3 -m ci_tools.cli akmods-podman-smoke", step)
        # No condition: it must run on a cache hit too.
        self.assertNotIn("if:", step)
        self.assertLess(
            job.index("akmods-podman-smoke"),
            job.index("uses: ./.github/actions/prepare-main-akmods"),
        )

    def test_the_tmpdir_is_created_with_its_parents_and_reused_when_it_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            tmp = Path(tempdir) / "missing-parent" / "akmods-tmp"
            with (
                patch.object(script, "BUILDAH_TMPDIR", tmp),
                patch.dict(script.os.environ, {}, clear=True),
                script.host_backed_tmpdir(),
            ):
                self.assertTrue(tmp.is_dir())

            # A directory left behind by an earlier run must not fail the build.
            tmp.mkdir(parents=True)
            with (
                patch.object(script, "BUILDAH_TMPDIR", tmp),
                patch.dict(script.os.environ, {}, clear=True),
                script.host_backed_tmpdir(),
            ):
                self.assertTrue(tmp.is_dir())

    def test_cleanup_tolerates_a_tmpdir_a_command_already_removed(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "BUILDAH_TMPDIR", Path(tempdir) / "akmods-tmp"),
            patch.dict(script.os.environ, {}, clear=True),
        ):
            with script.host_backed_tmpdir() as tmp:
                script.shutil.rmtree(tmp)

            self.assertNotIn("TMPDIR", script.os.environ)

    def test_smoke_build_streams_its_output_and_tolerates_a_removed_context(self) -> None:
        kwargs_by_command: dict[str, dict[str, object]] = {}

        with (
            tempfile.TemporaryDirectory() as tempdir,
            patch.object(script, "BUILDAH_TMPDIR", Path(tempdir) / "akmods-tmp"),
            patch.dict(script.os.environ, {}, clear=True),
        ):
            context: list[Path] = []

            def record(args: list[str], **kwargs: object) -> str:
                kwargs_by_command[args[1]] = kwargs
                if args[1] == "build":
                    context.append(Path(args[-1]))
                else:
                    # `podman rmi` is the last command; remove the context so the
                    # cleanup afterwards has nothing left to delete.
                    script.shutil.rmtree(context[0])
                return ""

            with (
                patch.object(script, "run_cmd", side_effect=record),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                script.smoke_main()

        # The build's output is the diagnostic when it fails, so it is not captured.
        self.assertIs(kwargs_by_command["build"]["capture_output"], False)
        self.assertNotIn("capture_output", kwargs_by_command["rmi"])


if __name__ == "__main__":
    unittest.main()
