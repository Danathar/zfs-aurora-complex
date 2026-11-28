# Safety Model And Recovery Policy

If a term is unfamiliar, check the shared glossary first:
[`docs/glossary.md`](./glossary.md)

## Purpose

What this repository promises about published images, what it deliberately
does not promise, and what an operator should do when a published image turns
out to be bad. Read this before depending on `:latest`.

## How The ZFS Line Is Chosen

The Aurora DX base image ships no ZFS any more. Upstream removed it on 2026-09-25
(ublue-os/aurora 499ae9c, #2918). Every ZFS package in this image comes from this repository's
own akmods cache: in run 45296866007 (2026-11-24) `dnf5` installed `libzfs7` and the rest from
`@commandline` and removed nothing. So nothing in the image itself pins the line any more.
[`ci_tools/zfs_release.py`](../ci_tools/zfs_release.py) (`select_zfs_version`) chooses it, and
the image build refuses a base that ships `zfs` or `libzfs*` packages again
(`refuse_base_zfs_packages` in
[`install_zfs_from_akmods_cache.py`](../containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py)),
naming them, because that is the conflict that made older lines fail before.

The rule, used by input resolution and by the scheduled-build gate alike:

1. **The floor** is the newer of `DEFAULT_ZFS_MINOR_VERSION` in
   [`ci/defaults.json`](../ci/defaults.json) and the line `:latest` runs (its
   `org.zfs-aurora-complex.zfs-version` label). The build never selects an older line than
   `:latest` runs. When `:latest` or its label is missing or malformed, the floor is the
   configured line.
2. If the newest release on the floor line supports the kernel of the newest upstream base
   (`Linux-Minimum` <= kernel <= `Linux-Maximum` in that release's `META`), it is used.
3. Otherwise newer lines are tried, oldest first, each with its newest release **whose patch
   number is at least 1**. An x.y.0 is never used: 2.2.0 shipped the block-cloning data
   corruption. The first whose `META` range includes the kernel is used.
4. If none does, the floor line's newest release is kept. The build then fails at the akmods
   `configure` step, the last good `:latest` stays, and nightly runs retry. That is how this
   repository waits for OpenZFS.

A `META` that cannot be read or parsed fails the run. A lock-file replay keeps its locked
version. Promotion refuses a candidate on an older line than `:latest`
([`promote_stable.py`](../ci_tools/promote_stable.py), `refuse_older_zfs_line`), so a replay of
an old lock cannot roll production back.

When a promoted build is on a newer line than the `:latest` before it, the failure-triage
workflow opens one informational issue, "OpenZFS moved from X to Y", and writes the same text in
the run's summary. It asks for nothing. Existing pools are untouched; a pool *created* from then
on gets the new line's features and will not import on the previous image; and `zpool upgrade`,
which only the owner runs, ends rollback. Nothing in this repository runs `zpool upgrade` or
creates a pool.

Any other line change, such as moving `DEFAULT_ZFS_MINOR_VERSION` when the kernel does not need
it, stays a deliberate owner merge (`AGENTS.md` section 9).

### History: when the base dictated the line

Until 2026-09-25 the base carried ZFS userspace, and that constrained the line. On 2026-07-28 an
attempt to move this repo to the 2.3 line (pull request #54, closed unmerged) compiled 2.3.8
cleanly against kernel 7.0.12-201.fc44 and then failed at image build:

```text
Problem 1: installed package libzfs7-2.4.3-1.fc44.x86_64 obsoletes libzfs6 <= 2.4.3
           provided by libzfs6-2.3.8-1.fc44.x86_64 from @commandline
Problem 2: installed package libzpool7-2.4.3-1.fc44.x86_64 obsoletes libzpool6 <= 2.4.3
           provided by libzpool6-2.3.8-1.fc44.x86_64 from @commandline
```

The base's `libzfs7`/`libzpool7` from the 2.4 line obsoleted the 2.3-era libraries. That is no
longer true, which is why the floor above and the promotion check now do the job the base's
packages used to do: nothing else stops an older line.

What still holds from that episode: a green akmods job is not evidence that a line change is
safe, and a machine moving onto this image from an older ZFS line crosses that line. The
mitigation is the rollback discipline below: keep the previous image as a pinned rollback
target, and do not run `zpool upgrade` until the new line is trusted. Importing a pool created
under an older line does not activate new feature flags by itself; only `zpool upgrade` does.

## Live Pool State: Do Not Run `zpool upgrade`

The maintainer's production host switched onto this image on 2026-07-29, coming from
`aurora-zfs-simple` running the ZFS **2.3** line. This image then shipped **2.4.3**, and at the
time that crossing was unavoidable, because the base image dictated the userspace line (see the
history above).

As a result `zpool status` reports something like *"Some supported features are not enabled on
the pool"*. **That warning is expected and must be left alone.** It is what a 2.3-era pool looks
like when read by 2.4 tooling, and it is precisely what keeps rollback available.

Importing a pool under newer ZFS does **not** activate new feature flags. Only an explicit
`zpool upgrade` does. So while the pools stay un-upgraded:

- the previous image (`aurora-zfs-simple`, pinned as the rollback target) can still import them
- `bootc rollback` remains a complete recovery path

The moment `zpool upgrade` runs, that stops being true permanently: the older image can no
longer import those pools, and rollback yields a system that boots correctly and cannot read its
data. There is no undo.

**Rule:** do not run `zpool upgrade` -- and do not "fix" the `zpool status` warning -- until the
2.4 line is trusted and rolling back to a 2.3 image is no longer a recovery path anyone wants.
That is a deliberate, one-way decision, not routine maintenance.

`bootc rollback` itself was exercised successfully in a test VM on 2026-07-29, with
`aurora-zfs-simple` as the rollback target -- the same arrangement as the production host. So
the *mechanics* of the recovery path are verified rather than assumed.

Note precisely what that does and does not establish. It proves rollback works. It does not
independently prove that 2.3-line tooling can still import the production pools after they have
been read by 2.4 -- that rests on the OpenZFS feature-flag guarantee (features activate only on
an explicit `zpool upgrade`, never on import) plus the discipline above. The guarantee is sound;
it is also the only thing standing between a working rollback and an unreadable pool, which is
why the rule is stated as absolutely as it is.

### Upgrades are applied by a human, not a timer

Rollback-as-mitigation only works if someone *notices* a bad image before depending on it, so it
matters that nothing here applies OS upgrades unattended. This image does not enable any
OS-upgrade timer: `build_files/build-image.sh` runs `systemctl preset` on `brew-update.timer` and
`brew-upgrade.timer` only (Homebrew, inherited from upstream), and touches neither
`bootc-fetch-apply-updates.timer` nor `ublue-update.timer`. Whatever the base image and host
configuration decide therefore stands.

On the maintainer's machines those OS-upgrade timers are disabled -- confirmed 2026-07-29 for
both the previous `aurora-zfs-simple` deployment and this one -- so `bootc upgrade` runs only
when invoked. Anyone adopting this image who runs upgrades on a timer should understand they are
removing the human checkpoint that the recovery model assumes.

## Safety Model

Stable users should only see tested outputs. Scheduled runs first check
whether the upstream Aurora base image has advanced, or the OpenZFS release
selected for the newest upstream kernel differs from the one `:latest` runs,
and skip the rest of the workflow only if neither has changed; push and manual
runs always build. Once a run
does build, it resolves and pins its inputs, reuses or rebuilds the shared
akmods cache, builds and signs a candidate image, and only then promotes that
candidate digest to an audit tag and `latest`. If candidate fails, `latest`
does not move. See ["Scheduled-Build Gate"](./architecture-overview.md#0-scheduled-build-gate)
and ["Promotion And Signing"](./architecture-overview.md#5-promotion-and-signing) in the
architecture overview for the full decision tables and promotion ordering.

Published images must be signed, matching the Universal Blue image-template
model. The repository commits only `cosign.pub`; the matching private key is
stored as `SIGNING_SECRET` in the **`production-signing` GitHub Environment**,
restricted to the `main` branch. The `sign-candidate-image` job refuses to run
when that secret is missing, so the candidate tag never moves and nothing is
promoted.

Store it as an *environment* secret, not a repository secret. A repository
secret is readable by every workflow run in the repo, on any ref -- so a
leaked write-scoped token could sign images with it. GitHub grants environment
secrets based on the ref a job actually runs against, which a branch push
cannot forge.

Initial signing setup:

```bash
COSIGN_PASSWORD="" cosign generate-key-pair

# One-time, in the web UI: Settings -> Environments -> New environment ->
# `production-signing` -> Deployment branches -> "Selected branches and tags"
# -> Add deployment branch or tag rule -> Branch -> `main`
gh secret set SIGNING_SECRET --env production-signing < cosign.key

git add cosign.pub
git commit -m "Configure image signing key"
git push
```

Only `main` jobs that declare `environment: production-signing` can read it:
`sign-candidate-image` and `sign-akmods-cache` in `build.yml`. A branch
push publishes nothing, and the akmods job in `build.yml` runs only on `main`,
so a branch cannot rebuild the shared akmods cache.

Only code-owned code runs in those two jobs: `build.yml` itself, pinned
third-party actions, the code-owned `install-signing-tools` action, and
`ci_tools/sign_image.py` run under `python3 -I` (standard library only).
`build-candidate-image` builds and pushes the image without the key, and the
candidate tag moves to a digest only after that digest is signed and verified
(issue #177).

Never commit `cosign.key`. Keep the original file somewhere safe: GitHub
secrets cannot be read back, so it is the only way to re-add or migrate the
key. For key rotation and the full signing model, see
[`docs/signing-and-bootc.md`](./signing-and-bootc.md).

## Assumptions And Recovery Policy

This repo intentionally follows a simpler support contract:

1. the build must fail if ZFS does not match the primary kernel the image is expected to boot first
2. the build does not promise ZFS support for older kernels that may also be present inside the same image
3. if a deployed image turns out to be bad anyway, the recovery path is image rollback to the previous known-good image

That means this repo optimizes for:

1. not publishing a bad new image
2. keeping rollback to the previous image simple
3. reducing complexity inside the build pipeline

It does not optimize for:

1. booting an older bundled kernel inside the current image and still expecting ZFS to work there

Operator rule:

1. if a newly deployed image fails, roll back to the previous known-good image
2. stay on that previous image until this repo successfully publishes a newer image whose primary kernel has matching ZFS support
3. do not treat "boot an older bundled kernel from the bad current image" as the intended recovery workflow

After promotion, `boot-test.yml` boots the published `:latest` after every build of `main` in a
throwaway VM on a GitHub runner, logs in over SSH, and checks that the ZFS
packages are installed, the module loaded at boot, and `zpool list` reaches it.
It reports; it does not stop or roll back a promotion, and it creates no pool. A
red run is a reason to hold off on `bootc upgrade` until it is understood.

## What Gets Published

Everything lives in two GitHub Container Registry (GHCR) repositories: the OS
image (`ghcr.io/danathar/zfs-aurora-complex`, with `latest`, `candidate-*`,
`stable-*` audit tags) and the shared akmods cache image
(`ghcr.io/danathar/zfs-aurora-complex-akmods`). There is no separate
candidate repository, branch-scoped akmods alias repo, or stable-vs-candidate
repair script to keep in sync. The akmods cache is signed the same way the OS
image is, and a cache that fails signature verification is treated as a
rebuild, not reused.

No branch push publishes anything.
For the full tag list and how transient `*-unsigned-<run_id>` tags fit into
publishing, see ["Outputs"](./architecture-overview.md#outputs) in the
architecture overview.
