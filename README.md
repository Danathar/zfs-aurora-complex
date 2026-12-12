# zfs-aurora-complex

[![build](https://github.com/Danathar/zfs-aurora-complex/actions/workflows/build.yml/badge.svg?branch=main)](https://github.com/Danathar/zfs-aurora-complex/actions/workflows/build.yml)
[![tests](https://github.com/Danathar/zfs-aurora-complex/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/Danathar/zfs-aurora-complex/actions/workflows/test.yml)
[![nightly compliance](https://github.com/Danathar/zfs-aurora-complex/actions/workflows/nightly-compliance.yml/badge.svg?branch=main)](https://github.com/Danathar/zfs-aurora-complex/actions/workflows/nightly-compliance.yml)
[![last good build](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FDanathar%2Fzfs-aurora-complex%2Fstatus%2Flast-good-build-badge.json)](https://github.com/Danathar/zfs-aurora-complex/pkgs/container/zfs-aurora-complex)
[![OpenZFS/kernel status](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FDanathar%2Fzfs-aurora-complex%2Fstatus%2Fakmods-badge.json)](https://github.com/Danathar/zfs-aurora-complex/issues?q=is%3Aissue+is%3Aopen+label%3Aakmods-failure)
[![Ask DeepWiki](https://img.shields.io/badge/Ask-DeepWiki-1f6feb)](https://deepwiki.com/Danathar/zfs-aurora-complex)
[![Maintenance assisted by Hivecommons Hive](https://img.shields.io/badge/maintenance%20assisted%20by-Hivecommons%20Hive-1f6feb)](https://github.com/hivecommons/hive)
[![ACMM L6 Autonomous](https://img.shields.io/badge/ACMM-L6%20Autonomous-2da44e)](#maintained-with-hive-acmm-l6)
[![AI assisted](https://img.shields.io/badge/AI-assisted-d29922)](#about-this-project)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

## Why This Repo Exists

This builds a bootable Linux image that has ZFS built in, on top of Aurora DX. ZFS is a file system for large storage pools. Aurora DX is a developer-focused Fedora desktop image. Each build is signed, so your machine can check it before it installs an update.

The problem: ZFS is not part of the Linux kernel. It is a separate kernel module, and it has to be built for each kernel. Fedora ships new kernels fast. A new kernel can arrive before a matching OpenZFS release exists. If the build ignored that, it would publish an image whose kernel and ZFS module do not match.

What you get:

- Aurora DX with the ZFS tools and kernel modules installed.
- Distrobox and Homebrew, inherited from upstream Aurora DX.
- A signing policy for `bootc upgrade`, so updates are checked against this repository's key. `bootc` is the tool that installs and updates image-based systems like this one.

The ZFS modules come from an akmods cache, a container image that holds prebuilt ZFS kernel-module packages. The build is kept simple: one `Containerfile`, plain `buildah` build arguments, and two image repositories:

- Image: `ghcr.io/danathar/zfs-aurora-complex`
- Akmods cache: `ghcr.io/danathar/zfs-aurora-complex-akmods`

**How the OpenZFS version is chosen.** Nobody pins it by hand. Each build looks up the newest stable release in one configured line, `2.4` by default (`ZFS_MINOR_VERSION` in [`ci/defaults.json`](./ci/defaults.json)), from [OpenZFS's GitHub releases](https://github.com/openzfs/zfs/releases). The build never goes to an older line than the one `:latest` runs now. If that line cannot build for the newest kernel and a newer line can, the build moves up on its own. It does this only from the newer line's x.y.1 release, never goes back, and opens an informational issue. Otherwise it waits for OpenZFS. Details: [`docs/safety-model.md`](./docs/safety-model.md#how-the-zfs-line-is-chosen).

> [!IMPORTANT]
> **Changing this repository is a production change, not a demonstration.** A bad build can
> break a booted machine and put pooled data at risk. Know what a change can break before you
> make it. AI agents working here must read [`CLAUDE.md`](./CLAUDE.md) first.

> [!NOTE]
> This project was built with a lot of AI help. If you want something simpler, see
> [`aurora-zfs-simple`](https://github.com/Danathar/aurora-zfs-simple), which does the same
> job with far less machinery. This repository is the one the author uses every day. It adds
> a fuller pipeline: candidate-first promotion, input pinning, digest resolution, shared akmods
> caching, image signing, and unit tests throughout.

## Install

> [!WARNING]
> One person maintains this image, and it runs on their own machines with real ZFS pools. That
> is the bar it has cleared: "safe enough for one person's own machines". It is not a vendor
> support commitment.
>
> **CI does not boot the image or import a pool before `:latest` moves.** Before that, it
> checks only that the image was assembled, is correctly signed, and passed
> `bootc container lint`. After each build, a test boots `:latest` in a VM and checks that
> ZFS loads. That test reports a problem but does not stop the release.
>
> If an update is bad, the fix is to roll back to the previous image. Details:
> [`docs/safety-model.md`](./docs/safety-model.md). Do not switch a machine you depend on
> unless you accept this.

Step 1: teach your machine to trust this repository's signing key. Do this once, and do it
**before** the switch. The image carries its own copy of the three files below, but a copy
inside the image cannot vouch for the image that carries it.

```bash
# From a clone of this repository, so `cosign.pub` is the committed one.
sudo install -Dm0644 cosign.pub /etc/pki/containers/zfs-aurora-complex.pub

sudo install -d -m 0755 /etc/containers/registries.d
sudo tee /etc/containers/registries.d/ghcr.io-danathar-zfs-aurora-complex.yaml >/dev/null <<'YAML'
docker:
  ghcr.io/danathar/zfs-aurora-complex:
    use-sigstore-attachments: true
YAML
```

Then add this repository's rule to the host policy. Current Aurora ships its
own policy at `/usr/share/containers/policy.json` and has no
`/etc/containers/policy.json`, and a file in `/etc` takes precedence over the
`/usr/share` one. So start from the policy already in force (the `/etc` file if
you have one, otherwise the `/usr/share` one) instead of writing a new file,
which would shadow the base image's own signature rules:

```bash
src=/etc/containers/policy.json
[ -e "$src" ] || src=/usr/share/containers/policy.json
tmp=$(mktemp) || exit 1
jq '.transports.docker["ghcr.io/danathar/zfs-aurora-complex"] = [
  {
    "type": "sigstoreSigned",
    "keyPath": "/etc/pki/containers/zfs-aurora-complex.pub",
    "signedIdentity": { "type": "matchRepository" }
  }
]' "$src" > "$tmp" &&
  sudo install -m 0644 "$tmp" /etc/containers/policy.json
rm -f "$tmp"
```

Step 2: switch to the image, then reboot.

```bash
sudo bootc switch --enforce-container-sigpolicy ghcr.io/danathar/zfs-aurora-complex:latest
sudo systemctl reboot
```

Keep `--enforce-container-sigpolicy` on this first switch. It makes bootc check the download
against the signature policy on your machine, and it records the install as verified. Step 1
comes first because without it that policy has no rule for this repository, so its default
decides. On current Aurora the default is `reject`, and the switch is refused. A base image whose
default accepts anything would let the switch succeed with the image unchecked, and checking
would start only at the next upgrade. After this, `sudo bootc upgrade` is the normal way to
update, and it uses the same rule from inside the image.

Full steps, checks to run after boot, and manual signature verification:
[`docs/install-and-verify.md`](./docs/install-and-verify.md).

## Documentation

Start here depending on what you want:

| I want to... | Read |
|---|---|
| run this image on a machine | [`docs/install-and-verify.md`](./docs/install-and-verify.md) |
| know what this promises, and what to do when a build is bad | [`docs/safety-model.md`](./docs/safety-model.md) |
| build or fork it myself | [`docs/building-locally.md`](./docs/building-locally.md) |
| understand the design | [`docs/architecture-overview.md`](./docs/architecture-overview.md) |
| find my way around the code | [`docs/code-reading-guide.md`](./docs/code-reading-guide.md) |
| understand image signing and bootc trust | [`docs/signing-and-bootc.md`](./docs/signing-and-bootc.md) |
| fix a broken build | [`docs/upstream-change-response.md`](./docs/upstream-change-response.md) |
| read the deep design history and validation notes | [`docs/design-deep-dive.md`](./docs/design-deep-dive.md) |
| change which akmods commit is built | [`docs/akmods-fork-maintenance.md`](./docs/akmods-fork-maintenance.md) |
| submit a change | [`CONTRIBUTING.md`](./CONTRIBUTING.md), and [`tests/e2e/README.md`](./tests/e2e/README.md) for the CLI end-to-end tests |
| know how much scrutiny a change gets, and how it is reviewed | [`docs/risk-tiers.md`](./docs/risk-tiers.md), [`docs/review-rubric.md`](./docs/review-rubric.md) |
| read what the badges, gates and numbers mean | [`docs/quality.md`](./docs/quality.md), [`docs/metrics.md`](./docs/metrics.md) |
| work with an AI agent here, or judge its output | [`docs/SECURITY-AI.md`](./docs/SECURITY-AI.md), [`docs/agent-boundaries.md`](./docs/agent-boundaries.md), [`docs/multi-agent.md`](./docs/multi-agent.md), [`docs/ai-ops-runbook.md`](./docs/ai-ops-runbook.md) |
| run a recurring agent procedure, or trace a change to its task | [`.github/prompts/README.md`](./.github/prompts/README.md), [`.claude/commands/README.md`](./.claude/commands/README.md), [`docs/agent-tasks/README.md`](./docs/agent-tasks/README.md) |
| see how `main` is protected | [`docs/branch-protection.md`](./docs/branch-protection.md) |
| learn from past incidents, and see where the project is headed | [`docs/reflections/`](./docs/reflections/README.md), [`docs/strategy.md`](./docs/strategy.md) |
| see which pins and decisions need a human later, and why `main` and runtime testing are set up as they are | [`docs/maintenance-watchlist.md`](./docs/maintenance-watchlist.md), [`docs/production-boundary-proposal.md`](./docs/production-boundary-proposal.md), [`docs/runtime-validation-proposal.md`](./docs/runtime-validation-proposal.md) |
| see which shared build scripts differ from the sister project, and why | [`docs/sibling-delta.md`](./docs/sibling-delta.md) |
| look up a term | [`docs/glossary.md`](./docs/glossary.md) |
| see the whole documentation map | [`docs/documentation-guide.md`](./docs/documentation-guide.md) |

The CDDL/GPLv2 position on redistributing a binary ZFS module is recorded in
[`docs/licensing.md`](./docs/licensing.md). It is not legal advice; read it
before redistributing this image or basing a downstream image on it.

## About this project

> [!NOTE]
> **This project was developed with significant AI assistance and should be treated
> cautiously.** Read its output the way you would read any unreviewed contribution.
>
> It is a third-party image built on `ghcr.io/ublue-os/aurora-dx` (see [`Containerfile`](./Containerfile)).
> It is not an official Universal Blue or Aurora image, is not an official Fedora image, and is not
> affiliated with OpenZFS.
>
> It is provided as-is, with no promise that it is safe for your machines, your pools, or your
> data. [`docs/safety-model.md`](./docs/safety-model.md) states what this pipeline actually
> proves and what it does not.

## Maintained with Hive (ACMM L6)

Maintenance is assisted by [Hivecommons Hive](https://github.com/hivecommons/hive) at ACMM level 6
(Autonomous). The repository is maintained by [@Danathar](https://github.com/Danathar).

What L6 permits here:

- Agents file issues and open pull requests, and agent pull requests merge once their required
  checks pass unless they carry `hold`. Merging to `main` publishes a signed image, so those checks
  are the gate. [`docs/branch-protection.md`](./docs/branch-protection.md) lists the required checks
  and [`docs/risk-tiers.md`](./docs/risk-tiers.md) says which changes need a human.
- The reviewer agent backs each finding with a file and line and never merges, approves or closes
  a pull request.
- Labels carry approval authority and automation must never apply one. See
  [Labels carry authority](./docs/SECURITY-AI.md#labels-carry-authority--automation-must-not-apply-them)
  in `docs/SECURITY-AI.md`.

Learn more: [Hive](https://github.com/hivecommons/hive) · [Hive Hub](https://hive.kubestellar.io) · [ACMM levels](https://github.com/hivecommons/hive#acmm-levels) · [full ACMM policy matrix](https://github.com/hivecommons/hive/blob/v4/src/docs/acmm-policy-matrix.md)

## References

- `Danathar/aurora-zfs-simple`: https://github.com/Danathar/aurora-zfs-simple (simpler approach to the same problem)
- `ublue-os/brew`: https://github.com/ublue-os/brew
- OpenZFS releases: https://github.com/openzfs/zfs/releases
