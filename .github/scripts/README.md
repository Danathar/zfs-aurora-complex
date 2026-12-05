# Workflow Command Map

The workflows in this repo call Python through one shared command-line interface (CLI) entrypoint:

- `python3 -m ci_tools.cli <command>`

That CLI dispatches to the real implementation in [`ci_tools/`](../../ci_tools).
This keeps the workflow files focused on job order, permissions, and data flow.

If a term is unfamiliar, check the shared glossary first:
[`docs/glossary.md`](../../docs/glossary.md)

## CLI Command Map

| Workflow step (example)                                                    | CLI command                   | Python module                          |
|----------------------------------------------------------------------------|-------------------------------|----------------------------------------|
| Evaluate the scheduled stable-signal build gate                            | `check-stable-signal`         | `ci_tools.check_stable_signal`         |
| Resolve build inputs                                                       | `resolve-build-inputs`        | `ci_tools.resolve_build_inputs`        |
| Write build inputs manifest                                                | `write-build-inputs-manifest` | `ci_tools.write_build_inputs_manifest` |
| Check shared akmods cache                                                  | `check-akmods-cache`          | `ci_tools.check_akmods_cache`          |
| Resolve shared akmods cache tag to digest                                  | `pin-akmods-cache`            | `ci_tools.pin_akmods_cache`            |
| Export normalized registry context for later workflow steps                | `export-registry-context`     | `ci_tools.tagging_context`             |
| Export checked-in repo defaults for workflow steps                         | `export-repo-defaults`        | `ci_tools.export_repo_defaults`        |
| Resolve pull request (PR) validation inputs and verify shared akmods cache | `prepare-validation-build`    | `ci_tools.prepare_validation_build`    |
| Compute candidate image tag                                                | `compute-candidate-tag`       | `ci_tools.tagging_context`             |
| Promote candidate digest to latest and audit tags                          | `promote-stable`              | `ci_tools.promote_stable`              |
| Clone resolved upstream akmods tooling and verify the exact commit SHA     | `akmods-clone-pinned`         | `ci_tools.akmods_clone_pinned`         |
| Configure target image path for the akmods build wrapper                   | `akmods-configure-zfs-target` | `ci_tools.akmods_configure_zfs_target` |
| Build and publish shared self-hosted ZFS akmods image                      | `akmods-build-and-publish`    | `ci_tools.akmods_build_and_publish`    |
| Smoke-test podman build in the akmods build container                      | `akmods-podman-smoke`         | `ci_tools.akmods_build_and_publish`    |
| Classify an akmods build failure for sticky-issue triage                   | `classify-akmods-failure`     | `ci_tools.classify_akmods_failure`     |
| Build the OpenZFS/kernel compatibility badge payload                       | `write-akmods-badge`          | `ci_tools.write_akmods_badge`          |
| Build the last-good-build badge payload                                    | `write-last-good-build-badge` | `ci_tools.write_last_good_build_badge` |
| Boot the published image in a VM and check ZFS over SSH                    | `boot-test`                   | `ci_tools.boot_test`                   |
| Decide whether a promoted build moved to a newer OpenZFS line              | `zfs-line-notice`             | `ci_tools.zfs_line_notice`             |

Signing is not a CLI command. `sign-candidate-image` and `sign-akmods-cache` in `build.yml` run
`python3 -I ci_tools/sign_image.py` directly, so no repository code beyond that standard-library
script runs in a job that holds the signing key (issue #177).

### Akmods Failure Classification

`classify-akmods-failure` reads `artifacts/akmods-build.log` after the shared
ZFS akmods build fails, or `artifacts/zfs-selection.log` after the preflight
gate fails (the kind is then limited to `zfs-metadata`). It writes `artifacts/akmods-failure.json` for the
sticky-issue workflow and appends a short GitHub step summary when
`GITHUB_STEP_SUMMARY` is available.

The classifier is intentionally small and fail-closed:

- `upstream-compat` means the log matched a known ZFS/kernel compatibility
  surface. The build still fails, and image promotion remains blocked.
- `transient-network` means no compatibility pattern matched, but the log shows
  a download mirror or network service was unreachable (curl/DNS/connection
  errors). Re-run the build; if it fails the same way again, read the log.
- `zfs-metadata` means an OpenZFS `META` file could not be fetched or read while
  choosing the OpenZFS release, so the run could not tell whether the kernel is
  supported. No akmods build ran (`build_ran` is false). The gate stays red and
  closed, and the next run tries again.
- `unknown` means the log did not match a known compatibility pattern and needs
  manual investigation.

For OpenZFS configure output, the classifier also compares `ZFS_META_KVER_MAX`
with the resolved `KERNEL_RELEASE`. If the base image kernel is newer than the
OpenZFS-declared maximum, the payload explains that the build is intentionally
failing closed until OpenZFS supports that kernel line.

## Workflow Map

- [`build.yml`](../workflows/build.yml)
  - main candidate build, promotion, and signing
  - scheduled runs are gated on the upstream base image advancing (`check-stable-signal`); push and manual runs always build
- [`build-pr.yml`](../workflows/build-pr.yml)
  - no-push validation build
- [`test.yml`](../workflows/test.yml)
  - Python unit tests (`pytest`) and `ruff check` for the CI tool modules
- [`akmods-failure-triage.yml`](../workflows/akmods-failure-triage.yml)
  - runs after `build.yml` completes via `workflow_run` trigger
  - opens or updates a sticky GitHub issue on classified akmods failures
  - auto-closes sticky issues when the next build succeeds
  - then, once a stop cleared or the build republished the shared akmods cache, re-runs the failed `build-pr.yml` builds of open pull requests from this repository
- [`boot-test.yml`](../workflows/boot-test.yml)
  - runs after every `build.yml` run on `main` (`workflow_run`), boots the published `:latest` in a VM (bcvk) and checks over SSH that ZFS is installed and its module loaded

## Local Workflow Actions

These composite actions keep the workflow files focused on job order and data flow:

- [`load-ci-defaults`](../actions/load-ci-defaults/action.yml)
  - exports values from `ci/defaults.json`
- [`prepare-main-akmods`](../actions/prepare-main-akmods/action.yml)
  - resolves main-workflow inputs, uploads the build-input manifest, verifies shared akmods cache state, rebuilds the shared cache only when required, and exports the digest-pinned cache image
- [`prepare-registry-context`](../actions/prepare-registry-context/action.yml)
  - computes lowercase GitHub Container Registry (GHCR) paths and whether the current account is an automation bot
- [`build-native-image`](../actions/build-native-image/action.yml)
  - wraps the standard buildah invocation and build arguments for this repo
- [`prepare-rechunk-host`](../actions/prepare-rechunk-host/action.yml)
  - frees runner disk space, installs a version-matched podman toolchain, and relocates container storage onto the runner's larger disk, ahead of a build that will be rechunked
- [`rechunk-native-image`](../actions/rechunk-native-image/action.yml)
  - re-layers a locally built image into content-addressed chunks with Chunkah, in place, before it is pushed or signed
- [`install-signing-tools`](../actions/install-signing-tools/action.yml)
  - installs `skopeo` and `cosign`; code-owned, because it runs in jobs that hold the signing key
- [`publish-native-image`](../actions/publish-native-image/action.yml)
  - pushes the locally built image under a transient tag and outputs its digest; holds no signing key and does not sign or move the requested tag
