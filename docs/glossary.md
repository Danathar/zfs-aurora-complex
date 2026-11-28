# zfs-aurora-complex Glossary

This page defines terms used across this repository's docs and workflow comments.

## Core Terms

- `CI`: continuous integration. In this repo, that means the GitHub Actions workflow runs in `.github/workflows`.
- `CD`: continuous delivery or continuous deployment. In this repo, the publishing and promotion steps in the `main` workflow are the closest thing to CD.
- `candidate`: test tag built first on `main` before promotion moves `latest`.
- `stable`: the normal user-facing tag, `latest`.
- `stable signal` / `stable-signal image`: the upstream image (`ghcr.io/ublue-os/aurora-dx:stable` by default) used as one of two cadence signals for scheduled builds. When its digest, and the current resolved `zfs_version`, both match what is recorded on the last promoted image, the scheduled workflow run skips instead of rebuilding; if either has moved, it builds. It should always name the same image as `DEFAULT_BASE_IMAGE`, so the gate watches the image the build actually consumes.
- `audit tag`: immutable stable tag written during promotion so one published snapshot can be referenced later.
- `artifact`: a saved output file from a workflow run that you can inspect or reuse later.
- `manifest`: a structured data file that records what a run produced or which exact inputs it used.
- `checked-in defaults`: version-controlled default values stored in this repo, here in `ci/defaults.json`, instead of being copied into several workflow files.
- `fork`: a copy of another repository under a different GitHub account or organization. In this repo, `Danathar/akmods` is the fork used as the akmods source repository.
- `workflow`: one named GitHub Actions automation file.
- `workflow run`: one execution of a GitHub Actions workflow from start to finish.
- `pipeline`: the ordered set of jobs/steps in one workflow run.
- `composite action`: a local reusable GitHub Action made from several smaller steps. This repo uses them to keep the workflow files shorter without moving logic out of version control.
- `build context`: the set of local files available to the container build.
- `branch-scoped`: a tag/name that includes the branch identifier so branch artifacts stay isolated.
- `Fedora stream` / `kernel stream`: the ongoing flow of new kernel releases over time.
- `tag`: a human-readable image label like `latest` or `candidate-deadbee-43`.
- `image ref`: text that points to a container image, usually `name:tag` or `name@sha256:digest`.
- `digest`: an immutable hash that identifies one exact image content snapshot.
- `GHCR`: GitHub Container Registry, the image registry behind `ghcr.io`.
- `image owner portion`: the owner or organization part of an image path, for example `danathar` in `ghcr.io/danathar/zfs-aurora-complex`.
- `rebase` / `rebasing`: switching your installed OS image source to a different container image ref.
- `floating ref`: a tag-based ref such as `:latest` that can point to different content later.
- `pinned commit`: one exact Git commit SHA recorded on purpose so a build uses that exact source version and not whatever a branch tip points to later.
- `SHA`: short name for the long hash-like identifier Git uses for a commit object. In this repo, "pinned commit SHA" just means "the exact commit ID we want to build from."
- `digest-pinned ref`: an exact image pointer like `name@sha256:...`; it does not move unless you change the digest.
- `temporary checkout`: a short-lived local clone created only for the current CI run. In this repo, the akmods fork is cloned into `/tmp/akmods` and thrown away after the job ends.
- `signature`: cryptographic proof that an image digest was signed by a trusted key.
- `sigstore attachment`: the registry artifact where tools like cosign store image signatures in the legacy attachment layout used by containers/image policy checks.
- `OCI referrer`: newer registry mechanism for attaching related artifacts, including newer cosign bundle signatures, to an image digest.
- `Sigstore bundle`: newer Sigstore format that packages signature material and verification metadata together.
- `containers/image`: shared container-image library used by tools such as skopeo, podman, buildah, and bootc for image transport and policy checks.
- `stop instead of guessing`: if a required safety input is missing, stop with an error instead of guessing.
- `out-of-date module` / `out-of-date kmod`: a kernel module built for an older kernel release than the one currently in the base image.
- `hardening`: add safety checks or stricter rules so failures are less likely and easier to catch early.
- `PR`: pull request.
- `automation account`: an automated account that triggered the workflow, for example `renovate[bot]`.
- `VM`: virtual machine.
- `OCI`: Open Container Initiative standards used for container image formats and registries.
- `OCI layout`: a local on-disk directory format for container images. In this repo, cache checks copy an image into that format before unpacking its filesystem layers for inspection.
- `Chunkah`: a tool ([`coreos/chunkah`](https://github.com/coreos/chunkah)) that re-layers an already-built container image into content-addressed chunks. It changes only how the image's filesystem content is split into layers; it does not add, remove, or modify any file.
- `rechunk` / `rechunking`: the act of running Chunkah over a built image. In this repo, rechunking happens after `bootc container lint` and before the image is pushed or signed.
- `content-based layering` / `content-addressed layers`: layers whose boundaries are chosen by the content itself (so unchanged content stays in a reusable layer across builds), instead of layers that simply reflect the order build steps happened to run in.
- `RPM`: Red Hat Package Manager package format. Fedora packages and kernel-module packages in this repo are all RPM files.
- `akmods`: Fedora-style tooling that builds kernel-module RPMs for a specific kernel release. In this repo, the "shared akmods cache image" is the container image that stores those prebuilt ZFS kernel-module RPMs.
- `YAML`: human-readable config format used by GitHub Actions workflows.
- `CLI`: command-line interface.

## Command Glossary

- `gh`: GitHub CLI.
- `skopeo`: reads/copies container images without running them.
- `podman`: builds and runs OCI containers locally.
- `buildah`: lower-level OCI image build tooling used by the GitHub Action in this repo.
- `rpm-ostree`: manages package layering/rebase on atomic Fedora systems like Aurora.
- `bootc`: tooling for building and switching bootable OCI images.
- `bootc container lint`: validates that a bootc-style container image meets the structural requirements expected by the bootc update system.
- `cosign`: signs and verifies container images.
- `depmod`: regenerates kernel module dependency metadata so the kernel can find newly installed modules at boot time. Used after installing ZFS kernel modules.
- `just`: task runner used by the upstream akmods repository.
- `ostree container commit`: an explicit command that used to finalize package-layering changes inside a container build into the ostree commit format bootc-based systems expect. This repo's `build-image.sh` no longer calls it directly; `bootc container lint` (which the `Containerfile` already runs) performs the equivalent validation/finalization, matching the current Universal Blue templates.
- `systemctl preset`: applies vendor-supplied preset rules to enable or disable systemd units according to policy files shipped in the image. Used to activate brew services at build time.
- `tmpfiles.d`: systemd's mechanism for declaratively creating, deleting, or cleaning up files and directories at boot or on demand. This repo ships a `tmpfiles.d` entry for `pcp` state directories that ZFS dependencies pull in.
- `yq`: YAML processor used to update the upstream akmods target file.

## Configuration And Environment Variables

### Akmods Inputs

- `AKMODS_IMAGE`: exact shared akmods cache image ref used by the final image build to install ZFS RPMs. In CI this is digest-pinned.
- `AKMODS_IMAGE_TEMPLATE`: fallback cache-image template containing `{fedora}` for local builds that do not pass `AKMODS_IMAGE`.
- `AKMODS_REPO`: GHCR repository name for the shared akmods cache image.
- `AKMODS_IMAGE_PINNED`: digest-pinned akmods cache ref that `check-akmods-cache` strict mode (`REQUIRE_MATCH=true`, the post-rebuild verification) checks; the one `pin-akmods-cache` published. Required in strict mode, so the check never re-resolves the shared tag.
- `AKMODS_BUILT_IMAGE_ID`: local image ID (the sha256 of the image config) that `akmods-build-and-publish` records between `just build` and `just push` and publishes as the `built_image_id` step output. `pin-akmods-cache` refuses to pin the rebuilt cache unless the amd64 config behind the digest the shared tag resolves to hashes to this value, and refuses when it is empty or not a sha256 ID.
- `AKMODS_UPSTREAM_REPO`: Git URL for the akmods fork this repo builds from.
- `AKMODS_UPSTREAM_REF`: exact akmods source commit or ref override used for a run.
- `AKMODS_UPSTREAM_TRACK`: floating akmods branch or tag resolved to a concrete SHA when no explicit upstream ref is pinned.
- `DEFAULT_AKMODS_REF`: process-level environment override that can force one akmods source ref for a run; it is not wired as a formal workflow-dispatch input.
- `ZFS_MINOR_VERSION`: OpenZFS minor line (for example `2.4`) of the release one run selected. `DEFAULT_ZFS_MINOR_VERSION` is the configured line; the selected line is that, or newer when `:latest` already runs a newer line or only a newer line supports the newest upstream kernel. It is not passed to the akmods build: the fork stopped reading it, and gets the exact patch as `ZFS_VERSION` instead.
- `latest_zfs_minor_version`: the OpenZFS line `:latest` ran before one build, recorded in the build-inputs manifest ("" when unknown). The failure-triage workflow compares it with `zfs_minor_version` to open the informational "OpenZFS moved from X to Y" issue after a promoted move.
- `zfs_version_locked`: true in the build-inputs manifest only when a lock file replay pinned the OpenZFS version. The "OpenZFS moved from X to Y" notice says the version came from the lock only then; a replay whose lock names no version selects it live.
- `zfs_version`: the exact OpenZFS patch version (for example `2.4.3`) selected for one run by `select_zfs_version` in [`ci_tools/zfs_release.py`](../ci_tools/zfs_release.py): the newest release on the floor line if it supports the kernel, else the first newer line's x.y.1-or-later release that does. The scheduled-build gate and the akmods cache-reuse check both compare on this exact value, not the minor line, so a new patch release forces a rebuild instead of being masked by a cache that only matches the line.
- `AKMODS_KERNEL`: kernel flavor value passed to upstream akmods tooling; this repo uses `main`.
- `AKMODS_TARGET`: akmods target name; this repo uses `zfs`.
- `AKMODS_VERSION`: Fedora major version value passed to upstream akmods tooling.
- `AKMODS_DESCRIPTION`: human-readable description written into the akmods publish target config.

### Image Build Inputs

- `BASE_IMAGE`: base Aurora DX image ref passed to the root `Containerfile`.
- `BREW_IMAGE`: optional Homebrew OCI image ref that can be uncommented in the `Containerfile` if the base image does not already include brew.
- `IMAGE_REPO`: final OS image repository path used when writing signing policy.
- `SIGNING_KEY_FILENAME`: public-key filename installed into the image for future signature verification.

### Resolved Run Inputs

- `FEDORA_VERSION`: Fedora major version resolved from the selected base image.
- `KERNEL_RELEASE`: newest detected kernel release, treated as the supported primary kernel.
- `DETECTED_KERNEL_RELEASES`: space-separated list of every kernel release found in the base image.
- `BASE_IMAGE_REF`: base image ref before digest pinning.
- `BASE_IMAGE_NAME`: base image repository name without the selected tag.
- `BASE_IMAGE_TAG`: tag selected from the base image stream for this run.
- `BASE_IMAGE_PINNED`: digest-pinned base image ref used for the build.
- `BASE_IMAGE_DIGEST`: digest portion of the selected base image.
- `BUILD_CONTAINER_REF`: build-container image ref before digest pinning.
- `BUILD_CONTAINER_PINNED`: digest-pinned build-container ref used by the akmods job.
- `BUILD_CONTAINER_DIGEST`: digest portion of the selected build-container image.

### Signing And Registry

- `SIGNING_SECRET`: secret of the `production-signing` environment containing the cosign private key.
- `COSIGN_PRIVATE_KEY`: environment variable used by `ci_tools/sign_image.py` to pass the private key to cosign.
- `REGISTRY_ACTOR`: GitHub actor used as the registry username.
- `REGISTRY_TOKEN`: token used for GHCR authentication in helper commands.
- `REGISTRY_USER`: workflow-local registry username used by the Docker login step.
- `REGISTRY_PASSWORD`: workflow-local registry password or token used by the Docker login step.
- `IMAGE_ORG`: normalized image-owner portion used in GHCR paths.
- `IMAGE_NAME`: final OS image repository name.
- `HAS_SIGNING_SECRET`: workflow-local boolean that records whether `SIGNING_SECRET` is configured.

### Workflow Control And Audit

- `USE_INPUT_LOCK`: whether input-lock replay mode is enabled.
- `LOCK_FILE`: input-lock path passed into the resolver.
- `LOCK_FILE_PATH`: input-lock path recorded in the build-inputs manifest.
- `AKMODS_FAILURE_LOG`: path to the captured akmods build log used for failure classification.
- `AKMODS_FAILURE_PAYLOAD_PATH`: path where the failure classifier writes the sticky-issue payload.
- `BOOT_TEST_IMAGE`: image the boot test boots, by tag or digest; `boot-test.yml` passes `:latest` unless a dispatch names another.
- `BOOT_TEST_WORK`: directory where the boot test writes its check script, VM logs and `result.json`; defaults to `artifacts/boot-test`.
