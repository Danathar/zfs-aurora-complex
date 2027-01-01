# Upstream Change Response Guide

If a term is unfamiliar, check the shared glossary first:
[`docs/glossary.md`](./glossary.md)

## Purpose

This guide is the step-by-step response guide for when a workflow run fails.

The important rule is: determine which boundary moved.

In this project the likely moving boundaries are:

1. the Aurora base image
2. the Fedora kernel set inside that base image
3. the upstream akmods fork behavior
4. the current OpenZFS release line
5. GitHub runner/container tooling behavior

## When Manual Intervention Is And Is Not Required

Not every red `build.yml` run needs a human to change a pinned value. The daily cron re-runs the full input resolution and cache check from scratch, so a failure caused by a temporary upstream mismatch is expected to clear itself once upstream catches up. The recovery policy is the same one described in the README: stable stays on the last known-good image while this is happening, and rollback is the supported recovery path.

Use this table before editing any pin:

| Symptom                                                                                                      | Does it need a human?                                                                                                          |
|--------------------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------|
| One red run, next scheduled run goes green without changes                                                   | No — transient upstream state; the cron healed it                                                                              |
| Red runs in a streak, but OpenZFS has not yet released support for the current Fedora kernel                 | No. Wait for upstream. Stable is still on the last good image. If a newer OpenZFS line ships an x.y.1 or later that supports the kernel, the next run moves to it on its own |
| An "OpenZFS moved from X to Y" issue appeared                                                                | No. It is informational. A promoted build moved to a newer line because only it supports the kernel. Do not run `zpool upgrade` while you want rollback |
| The release signature failed with a key that is not pinned                                                   | Yes. The owner decides whether to trust a new OpenZFS signing key. Nothing adds one automatically                             |
| The image build refused a base that ships `zfs` or `libzfs*` packages                                        | Yes. The base changed under this repository; decide how to resolve the conflict before building again                         |
| Red runs in a streak, and the floating akmods tracking ref has already landed support for the current kernel | Usually no edit - rerun or wait for the next cron. Set `AKMODS_UPSTREAM_REF` only for one-off validation or a temporary freeze |
| Red run with a Python traceback or shell error unrelated to `just build` or `kmod-zfs`                       | Yes — this is a repo bug, not an upstream mismatch. Treat as a normal code fix                                                 |
| Promotion job skipped because candidate failed                                                               | No action on the promotion side — fix the candidate failure by whichever branch above applies                                  |

The important idea: a red build is informative, not an emergency. The stable image tag does not move while builds are red, so users are not exposed to a broken image. Manual intervention is only correct when waiting will not fix the problem.

## First Triage Pass

When `build.yml` fails, identify which job failed first:

1. `Build Shared ZFS Akmods Cache`
2. `Build Candidate Image`
3. `Promote Candidate To Stable`

That job boundary tells you where to start.

## Failure: Shared Akmods Cache Check Or Rebuild

Symptoms:

- `check-akmods-cache` reports missing or out-of-date RPMs
- `just build` fails in the akmods worktree
- shared cache image is missing the supported primary kernel

Likely causes:

1. Fedora shipped a new kernel that current OpenZFS does not support yet
2. the resolved akmods source ref does not contain the needed support yet
3. upstream akmods changed assumptions around cache layout
4. the akmods fork could not resolve the current OpenZFS release metadata

What to inspect:

1. the resolved base image digest, detected kernel list, and primary kernel in the saved `build-inputs` file
2. the failing akmods logs around `just build`
3. the resolved akmods source ref and whether `AKMODS_UPSTREAM_REF` is pinned or floating is active
4. the selected `zfs_version` and `zfs_minor_version` in the saved `build-inputs` file, and the `latest_zfs_minor_version` next to them, against the configured `DEFAULT_ZFS_MINOR_VERSION`. The resolve step's log says which release it checked and why it stayed or moved

Repair path:

1. decide whether OpenZFS support exists for the new kernel. A newer line's x.y.1 or later is picked up on its own (`ci_tools/zfs_release.py`); an x.y.0, a release candidate or an unreleased branch never is, and building one is out of scope
2. if support exists on the floating tracking ref, rerun or wait for the next cron
3. if support exists only at a specific SHA, temporarily pin `AKMODS_UPSTREAM_REF`
4. rerun `build.yml` with `rebuild_akmods=true`
5. if support does not exist yet, let stable remain on the last good build

### Case Study: OpenZFS Release API Response Was Not A Release List

On May 5, 2026, manual run [25387132471](https://github.com/Danathar/zfs-aurora-complex/actions/runs/25387132471) failed while rebuilding the shared ZFS akmods cache. The failure was not a ZFS/kernel compile error. The nested `Danathar/akmods` build script fetched OpenZFS release metadata from the GitHub REST API, then piped the response into `jq` as if it were always a release array:

```text
curl https://api.github.com/repos/openzfs/zfs/releases -o data.json
jq: error (at data.json:1): Cannot index string with string "prerelease"
```

The short response size and `jq` error meant the API returned an error-shaped JSON value, such as a rate-limit or other GitHub API message, instead of the expected release list. The durable fix was split across the two repo boundary points:

1. `Danathar/akmods@2807991` hardened `build_files/zfs/build-kmod-zfs.sh` to use `curl -fsSL`, authenticate release lookup when a token is available, validate that the API response is a JSON array, and fail with a clear message when no matching release exists.
2. `Danathar/zfs-aurora-complex@74b8f0e` exposed the existing workflow token to the akmods build as `GITHUB_TOKEN`, so the fork can pass it into the nested `podman build` as a secret.

Validated by manual run [25388986645](https://github.com/Danathar/zfs-aurora-complex/actions/runs/25388986645), which rebuilt the shared akmods cache, built the candidate image, and promoted it to stable successfully.

If this symptom appears again, do not treat it as an upstream ZFS compatibility outage until you inspect the OpenZFS release-discovery log lines. Look for the explicit `OpenZFS releases API response was not a JSON array.` message first.

## Failure: Base Image Signature

Symptoms:

- input resolution fails with `cosign verify --key .../ci/ublue-os-cosign.pub <image>@sha256:...`
- nothing from that base image was pulled or run

This check uses the base image publisher's key, not this repository's
`SIGNING_SECRET` or `cosign.pub`.

What to inspect:

1. the error under the failed command: a registry or network error is not a signature mismatch
2. whether `ci/ublue-os-cosign.pub` matches the publisher's current key, for
   Universal Blue <https://github.com/ublue-os/aurora/blob/main/cosign.pub>
3. whether `DEFAULT_BASE_IMAGE` moved to another publisher

Repair path:

1. rerun if the failure was transient
2. if the publisher announced a new key, or the base image moved to another
   publisher, the owner decides whether to trust the new key before
   `ci/ublue-os-cosign.pub` changes
3. treat an unexplained mismatch as a possible fake image: stop and report it
4. never remove the check to get a green build

## Failure: Candidate Image Build

Symptoms:

- `buildah-build` fails during `Containerfile` execution
- a build-time `dnf5 install` package addition fails
- `install_zfs_from_akmods_cache.py` fails
- `bootc container lint` fails

What to inspect:

1. `Containerfile`
2. [`build_files/build-image.sh`](../build_files/build-image.sh)
3. [`containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py`](../containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py)

Common cases:

1. the base image no longer includes a command the helper expected
2. the shared akmods cache contains out-of-date or malformed RPMs
3. the base image no longer includes the brew payload or services
4. `dnf5` or `rpm-ostree` behavior changed in the builder environment

Repair path:

1. reproduce the exact input set from the saved `build-inputs` file
2. verify the shared akmods image still contains the expected RPM for the supported primary kernel
3. inspect which command failed inside the Containerfile logs
4. patch the helper/build script, not the workflow, when the failure is build-root logic

## Assumptions Behind This Repo

This repo intentionally follows a narrower support contract than some earlier designs:

1. if the primary kernel does not have a matching ZFS module, the build must fail
2. if a deployed image still proves bad, the recovery path is rollback to the previous image
3. older bundled kernels inside the same image are not treated as a required ZFS compatibility target

Consequence:

1. the repo is simpler than a "support every bundled kernel" design
2. but if someone boots an older bundled kernel from the current image directly, ZFS is not guaranteed there
3. the documented answer to that problem is to roll back the image instead of trying to stay on the current image with an older bundled kernel

## Failure: Promotion Or Signing

Symptoms:

- candidate build passed but stable did not move
- `skopeo copy` failed
- `cosign sign` or `cosign verify` failed

What to inspect:

1. whether the candidate tag was actually pushed
2. whether `SIGNING_SECRET` is present in the `production-signing` environment
   (Settings -> Environments -> `production-signing` -> Environment secrets),
   **not** in repository secrets -- the signing jobs read it from there
3. whether the failing job declares `environment: production-signing`, and
   whether the run is on `main`; the environment's deployment-branch rule
   denies the secret to any other ref, which is the intended behaviour rather
   than a misconfiguration
4. whether `cosign.pub` in the repo matches the private key stored in the
   secret
5. whether GitHub Container Registry (GHCR) permissions for the workflow token are correct
6. whether old-format verification succeeds:
   `cosign verify --new-bundle-format=false --key cosign.pub ghcr.io/danathar/zfs-aurora-complex:latest`
6. whether the registry contains the bootc-compatible
   `sha256-<digest-without-colon>.sig` attachment tag

Repair path:

1. confirm the candidate tag exists in GitHub Container Registry (GHCR)
2. confirm `SIGNING_SECRET` is the matching private key for committed `cosign.pub`
3. if cosign v3 behavior changed, confirm `ci_tools/sign_image.py` still signs
   with `--new-bundle-format=false`, `--use-signing-config=false`, and
   `--registry-referrers-mode=legacy`
4. rerun the workflow without changing the already-built candidate digest if the failure was transient

For the full signing model and the failure mode where default `cosign verify`
succeeds but `bootc upgrade` cannot find a usable signature, see
[`docs/signing-and-bootc.md`](./signing-and-bootc.md).

## Pull Request Validation Failures

Pull request validation does not rebuild the shared akmods cache. It is
read-only against shared production state. Only the `main` workflow may rebuild
and republish it, because only `main` can reach the signing key, and an unsigned
cache would be rejected by every later run anyway.

So if `build-pr.yml` fails in `prepare-validation-build`, the repair path is:

1. fix `main` if `main` itself is broken
2. refresh the shared akmods cache from `main`: run the Build And Promote Main
   Image workflow via `workflow_dispatch` on `main` with `rebuild_akmods=true`
   (set `promote_to_stable=false` if `latest` should not move as a side effect)
3. rerun the pull request validation. A green `main` run that rebuilt and signed
   the cache already re-runs the failed builds of open pull requests from this
   repository; a fork's build needs the manual rerun

There is no pull-request-side recovery path, on purpose: a pull request run has
no signing key, so anything it published would degrade the shared cache for
every other consumer.
