---
description: Work out why a production build is red, with evidence, and say which fix applies
mode: agent
---

# Diagnose a failed build

**Goal:** name the cause with evidence, and say which fix applies.
**Not the goal:** make the build green by any means available.

A red run here is usually a fail-closed check doing exactly its job. The
first row below has no "fix" in this repository at all — the correct outcome
is to stop and report what upstream did.

## 0. Did it fail, or was it cancelled?

```bash
gh run list --workflow build.yml --limit 10 --json createdAt,conclusion,event
```

The build badge shows the most recent *completed* run, and a **cancelled** run
renders as `failing` exactly like a real failure. `build.yml` sets
`cancel-in-progress: true`, so back-to-back merges to `main` each cancel the
run before them.

A column of `cancelled` with no `failure` is a *hypothesis*, not a conclusion.
Check the `event` and the timing before reporting it: `push` runs bunched a few
minutes apart are a merge burst, but `schedule` and `workflow_dispatch` runs can
also be cancelled, and `gh run cancel` means a person stopped the production
workflow on purpose. Reporting "someone was merging quickly" when an operator
cancelled a run deliberately buries the more interesting question.

## 1. Which workflow, and does it publish?

```bash
gh run list --limit 20 --json databaseId,name,event,conclusion,headBranch
```

`Build And Promote Main Image` (`build.yml`) is the only one that signs and
promotes `:latest`. `build-pr.yml` does not promote or publish. If the red run is
that one, nothing reached `:latest` and the urgency is lower — say so.

## 2. Find the step, not the job

```bash
gh run view <run-id> --log-failed | tail -60
```

Every workflow step that decides anything runs `python3 -m ci_tools.cli
<command>`, and a known refusal exits 1 with one line on stderr. That line is
the diagnosis. Read it before forming a theory.

## 3. Match the message to the guard

These are the fail-closed refusals. Each names a real condition, and the
response to each is different:

| The message says | What actually happened | What to do |
| --- | --- | --- |
| `does not provide a kmod-zfs for primary kernel <k> at ZFS version <v> even after a rebuild` | The rebuilt cache does not hold the kernel and OpenZFS version this run asked for. The run passes the akmods fork the kernel in a seeded `cache.json` and the version as `ZFS_VERSION`, so the fork rejected or ignored one of them, or renamed its RPMs. A kernel that OpenZFS does not support fails the build step before this check. Continuing would label the image `org.zfs-aurora-complex.zfs-version=<v>` while shipping something else. | A problem between this repository and `Danathar/akmods`. In the build log, `Discarding invalid <path>/cache.json` means the fork rejected the seeded file and picked its own kernel: compare what `write_kernel_cache_file` in `ci_tools/akmods_build_and_publish.py` writes with what `cache-kernel-version` in the fork's `Justfile` accepts. Also compare the `ZFS_VERSION==` line and the RPM names with `<v>` and `<k>`, then look at what changed in the fork's `Justfile` and `build_files/zfs/build-kmod-zfs.sh`. Do **not** loosen the match. |
| `REQUIRE_MATCH=true needs AKMODS_IMAGE_PINNED` | The post-rebuild verification ran without the digest the "Resolve shared akmods cache digest" step published. Checking the shared tag instead could verify a different image from the one this run signs and builds from. | A wiring problem in `.github/actions/prepare-main-akmods/action.yml`: pass the pin step's `akmods_image_pinned` to the verify step. Do **not** fall back to the tag. |
| `Refusing to check akmods cache ref <ref>: expected <repo>@sha256:<64 hex digits>` | The pinned ref handed to the post-rebuild verification is not a full sha256 digest in this repository's own akmods cache package. | Find out where that ref came from. It should be exactly what `pin-akmods-cache` wrote. Do **not** widen the accepted pattern. |
| `Refusing to pin the akmods cache: AKMODS_BUILT_IMAGE_ID <value> is not the sha256 image ID the build step records.` | The "Resolve shared akmods cache digest" step ran without the local image ID the build step records between `just build` and `just push`, or with something that is not one. The rebuilt cache is already on the shared tag, but nothing has been built from it, signed or promoted. | A wiring problem in `.github/actions/prepare-main-akmods/action.yml`: pass `steps.akmods_build.outputs.built_image_id` to the pin step, and check that `ci_tools/akmods_build_and_publish.py` still writes it. Do **not** let the pin fall back to whatever the shared tag resolves to: the tag can point at an image this run did not build (AGENTS.md section 0 rule 1). |
| `Refusing to pin akmods cache <ref>: its amd64 config is sha256:<a>, but the image this run built is sha256:<b>.` | The digest the shared `main-<fedora>` tag resolved to after this run's push is not the image this run built. Either something else pushed to the shared tag in between (another job holding a registry write token can), or the push rewrote the image config so its digest no longer equals the local image ID. Nothing has been pinned, built from it, signed or promoted. | **Escalate; do not re-run blindly.** Report the digest named and which runs pushed to the akmods package around that time. If no other push happened, compare the local image ID in the build log ("Recorded built akmods image") with the pushed config and report the difference. Never bypass the check or pin from the tag instead: that is exactly how an image this run did not build gets signed (AGENTS.md section 0 rule 1). |
| `Promoted digest mismatch: ... produced <a>, expected <b>` | `skopeo copy` did not preserve the digest. **The copy already happened** — `promote_stable.py` copies, then re-reads the destination — so if the destination named is `:latest`, the tag has already moved to the unexpected digest. | **Check which destination the message names** (the audit tag is copied first, `:latest` second). For an audit tag, stop and investigate. For `:latest`, treat it as live and **escalate immediately**: report what `:latest` currently resolves to, what the last known-good signed digest was, and that machines tracking it will pull whatever is there now. Restoring the tag is a promotion, so it is the maintainer's to perform — propose it, do not do it (AGENTS.md section 0 rule 6). Never bypass the guard itself. |
| `Refusing to promote run <n>: run <m> has already promoted a newer image to latest.` | The promote job of an older build ran after a newer run had already promoted — almost always a re-run of a finished run, which keeps its old run number. Moving `:latest` now would move it backwards, and an older image may be unable to import pools a newer one upgraded. The check runs before either copy, so **no tag moved**; `:latest` is still run `<m>`'s image. | Nothing to fix and nothing to re-run. Say that the re-run was refused and that `:latest` did not move. Never delete `stable-*` tags to get past it (AGENTS.md section 0 rule 1). A deliberate rollback is a new run, which gets a higher run number, and is the maintainer's call (AGENTS.md section 0 rule 6). If a *new* run is refused too, promotion is running under a workflow whose run count is lower than the existing `stable-*` tags — escalate. |
| `Refusing to promote: <tag> resolves to <a>, but this run signed <b>.` | The candidate tag `candidate-<sha7>-<fedora>` carries no run id, so every run of one commit and Fedora version moves it. Another run of the same commit signed a new image under that tag after this run did, almost always when a failed promotion is re-run after a later run of the same commit (for example one dispatched with `promote_to_stable=false`). Promoting now would publish an image this run did not sign. The check runs before either copy, so **no tag moved**; `:latest` is unchanged. | Nothing to fix. Say the promotion was refused and `:latest` did not move. To promote this commit, start a new run; re-running this one will be refused again. Never retag the candidate or remove the check to get past it (AGENTS.md section 0 rule 1). |
| `Refusing to promote: audit tag <tag> already holds <a>, but this run signed <b>.` | An earlier attempt of this same run already published image `<a>` under its audit tag `stable-<run>-<sha7>`, and this attempt built a new image `<b>`, almost always through "Re-run all jobs". Going on would take the audit tag off the image that was published. The check runs before either copy, so **no tag moved**; `:latest` is unchanged. | Nothing to fix. Say the promotion was refused and `:latest` did not move. To promote this commit again, start a new run. Never delete the audit tag or remove the check to get past it (AGENTS.md section 0 rule 1). |
| `Refusing to promote OpenZFS <v>: latest runs <w>, a newer line.` | The candidate was built on an older OpenZFS line than `:latest` runs, almost always a lock-file replay of an old lock (`promote_to_stable` defaults to true). A pool created on the newer line may not import on the older one. The check runs before either copy, so **no tag moved**. | Nothing to fix. Say the promotion was refused and `:latest` did not move. A replay meant only to diagnose should be dispatched with `promote_to_stable=false`. Never relabel an image or remove the check to get past it (AGENTS.md section 0 rule 1). |
| `Refusing to promote OpenZFS <v>: it is older than the configured line <l>, and latest's own line is unknown.` | `:latest` exists but carries no usable `org.zfs-aurora-complex.zfs-version` label, which no image this pipeline builds lacks, and the candidate is on a line older than `DEFAULT_ZFS_MINOR_VERSION`. No tag moved. | Escalate: find out how `:latest` lost its label. Do **not** relax the comparison. |
| `Refusing to promote: the candidate's <label> label <v> is not an exact OpenZFS release.` | The candidate image has no `zfs-version` label, or one that is not `X.Y.Z`, so its OpenZFS line cannot be compared with `:latest`'s. No tag moved. | A wiring problem: check the `zfs_version` input `build-native-image` was given in `build.yml`. |
| `Invalid ZFS minor version: <value>` | `DEFAULT_ZFS_MINOR_VERSION` (or a lock file's `zfs_minor_version`) is not `<major>.<minor>`. Resolution, the gate and promotion all refuse it. | A repository problem: fix the value in `ci/defaults.json` or the lock file. |
| `Failed to fetch OpenZFS META from <url>: <error>` or `OpenZFS <v> META has no <field> line` | The OpenZFS selection (`ci_tools/zfs_release.py`) could not read a release's supported kernel range. It never guesses "supported" or "unsupported", so resolution or the gate stopped. | A fetch error is usually transient (see step 4). A missing line means OpenZFS changed its `META` format: report it. Do **not** default the range. |
| `Missing tag list in skopeo list-tags output for <ref>` | The registry answered the tag listing with no tag list, so the promote job could not tell whether a newer run had already promoted. It fails closed before any tag moves. | Usually a transient registry failure (see step 4). |
| `GITHUB_RUN_NUMBER is not a run number: <value>` | The promote job's run number was not a plain number, so it cannot be compared with the `stable-<run>-<sha>` tags. No tag moved. | A repository problem: look at how `build.yml` sets the promote job's environment. |
| `Missing digest in skopeo inspect output for <ref>` | A registry read returned a manifest with no digest — usually a transient registry or CDN failure, sometimes a deleted tag. | Check whether the ref still exists. If it does, this is very likely transient (see step 4). |
| `SIGNING_SECRET is empty; cannot sign published image.` | A signing job (`sign-akmods-cache` or `sign-candidate-image`, the only two that hold the key) ran without its secret, typically because the run came from a context that does not get one. | Confirm the trigger. A branch or fork run is not supposed to sign. |
| `Refusing to sign: <value> is not a lowercase ghcr.io/<owner>/<name> repository.` | `ci_tools/sign_image.py` was handed an `IMAGE_REPO` that is not this repository's own lowercase ghcr.io package. It signs only what the workflow names explicitly and never resolves a tag, so nothing was signed. | A wiring problem in the signing job's `IMAGE_REPO` in `.github/workflows/build.yml`. Do **not** widen the accepted pattern. |
| `Refusing to sign: <value> is not a sha256 digest.` | `ci_tools/sign_image.py` was handed an `IMAGE_DIGEST` that is not a full `sha256:` digest, for example empty because the push step did not output one. Nothing was signed and the candidate tag has not moved. | Check that `build-candidate-image` (or the akmods cache pin) actually produced a `digest` output. Do **not** let signing fall back to resolving a tag. |
| `Command failed: <command>`, where the command is cosign verify with the key ci/ublue-os-cosign.pub | The base image's signature did not verify, so the build stopped before pulling or running it. The cause is in the lines under the message: a registry or network error, no signature, or a signature that does not match `ci/ublue-os-cosign.pub` (the publisher rotated its key, `DEFAULT_BASE_IMAGE` moved to another publisher, or the image is not theirs). | A registry or network error is usually transient (see step 4). Otherwise compare the file with the publisher's current key, for Universal Blue <https://github.com/ublue-os/aurora/blob/main/cosign.pub>. If the mismatch has no explanation, treat the image as possibly fake and **escalate**. Replacing the key is the owner's decision (AGENTS.md section 9). Never remove the check to get a green build (AGENTS.md section 0 rule 1). |
| `Missing required verification key file: <path>` | `cosign.pub` is not where the signing or promotion step expects it. | A repository problem, not upstream. |
| `Replay lock file not found: <path>` | Replay mode was requested with no lock file. | See [`replay-a-build.prompt.md`](replay-a-build.prompt.md). |

## 4. Rule out a third-party service before proposing anything

Every workflow here pulls from quay.io, pushes to ghcr.io, and bootstraps
`cosign` from Sigstore. Any of the three can turn a run red with nothing wrong
in this repository, and all three shapes have been seen:

| Message | What happened |
| --- | --- |
| `happened during read: unexpected EOF` | A quay.io CDN blob transfer died mid-download. |
| `writing blob: … received unexpected HTTP status: 500` | ghcr.io server error on a layer upload. |
| `Error: trusted root is required when using new bundle format` | Sigstore's TUF CDN was unavailable — look for `failed to download https://tuf-repo-cdn.sigstore.dev/…root.json, http status code: 403` just above it. |

**The third one is a trap, twice over.** It names a trusted root and a bundle
format, so it reads like a signing problem here. It is not — it fails while
*installing* `cosign`, not while using it.

But do not then conclude that nothing ran. `install-signing-tools` is invoked in
four separate `build.yml` jobs — `preflight`, `sign-akmods-cache`,
`sign-candidate-image` and `promote-stable`. `build-candidate-image` pushes the
image but holds no key and installs no `cosign`. A 403 in `preflight`'s copy
means almost nothing happened; the same 403 in `sign-candidate-image`'s means
the candidate was built and pushed under a transient tag but not signed, and
the candidate tag has not moved; in `promote-stable`'s it means the candidate
was already built, signed and published. **Identify which job's installer
failed before describing the state of the run.**

For any of them: say so, name the job and the step, and note that a re-run is
the maintainer's call — this repo does not retry automatically, and a re-run of
`build.yml` publishes.

## 5. Distinguish "the pipeline is green" from "the image is good"

If you re-check after a re-run, say **which run** you read. A successful run
proves the build completed. It is not evidence the image is safe to boot
(AGENTS.md section 0 rule 4).

## 6. What the answer looks like

State, in this order:

1. Which run and which step, with the link.
2. The guard message, quoted.
3. Whether the run was cancelled rather than failed, or the cause is upstream,
   transient, or in this repository.
4. The fix — or that there is no fix here and what has to change upstream.

If item 3 is anything other than "in this repository", **stop there**. Proposing a code change
to get past a guard that is correctly refusing is the failure mode this
repository cares most about.
