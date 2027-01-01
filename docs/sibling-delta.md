# Sibling delta

If a term is unfamiliar, check the shared glossary first:
[`docs/glossary.md`](./glossary.md)

This repository and
[`zfs-kinoite-complex`](https://github.com/Danathar/zfs-kinoite-complex), its
sister project, build the same ZFS image on two different desktops. They
started as copies, and most of `ci_tools/` is still the same code in both. A
fix made to a shared module in one repository does not reach the other on its
own, and that has already let safety fixes land in one and not the other.

This page is the record of where the two copies differ, and whether each
difference is meant. It has one row per `ci_tools/*.py` module in this
repository, one row per shared build step (`.github/actions/<name>/action.yml`),
one row per test tool (a `tests/*.py` file that is not a test module), one row
per safety-critical test module (a `tests/test_*.py` that `.github/labeler.yml`
lists under `area/safety-critical`), and one row per image build file (the code
that runs inside the image build, listed below). `tests/test_sibling_delta_doc.py`
fails when a module, build step, test tool, safety-critical test module or image
build file has no row, when a row names one that no longer
exists, or when a status is not one of the forms below.

Those checks do not read the sister repository. The nightly run
([`nightly-compliance.yml`](../.github/workflows/nightly-compliance.yml)) does:
it checks out the sister's default branch and fails when a `same` row is not
byte-identical there, or the sister has no such file. A change made in either
repository can turn it red. It lets a change the sister merged less than 7 days
ago pass. [`sister-comparison.yml`](../.github/workflows/sister-comparison.yml)
makes the same comparison every day without that allowance, so a new sister
change opens an issue at once.

A `differs on purpose` row is a reason written against one version of each
copy. [`sibling-delta-reviewed.json`](./sibling-delta-reviewed.json) records
the SHA-256 of both copies when each such row was last reviewed. The unit
suite fails when this repository's copy no longer matches, so the pull request
that changes the file has to read its row again and record the new hash; the
nightly run fails the same way when the sister's copy changes. `port pending`
and `only here` rows are not compared.

The sister hashes in that file are a baseline taken at sister commit
`7e85c947702f65a449e4a57ac660d12dd73829fc`. That is separate from the
`Last sister commit reviewed` marker below, which records the last full
comparison of the two repositories; the sister's 103 commits between the two
have not been compared row by row. When you update a sister hash, name the
sister commit it was taken at here. The sister hashes for `tests/mutation_check.py` and
`ci_tools/check_stable_signal.py` were taken at sister commit
`d1082eb74a512371da97fc453540d58f22d648a4`, the ones for `ci_tools/boot_test.py` and
`.github/actions/prepare-main-akmods/action.yml` at sister commit
`af30fa1d1cf6b0645d353bc66d5edbd7d7037bf6`, and the one for `ci_tools/promote_stable.py` at sister commit
`5180e953e4e96658478d91eed53460565e47b6ea`.

**When to update it:** in the same pull request that changes a `ci_tools/`
module, a `.github/actions/` build step, a test tool, a safety-critical test
module or an image build file,
and whenever you compare the two repositories. If the change applies
to the sister repository too, open a port issue there and mark the row
`port pending`. If it does not, say why in the row.

**Statuses:**

- `same` -- the file is byte-identical in both repositories.
- `differs on purpose: <reason>` -- the difference is deliberate, such as the
  repository's own name or an input only one of them builds with.
- `port pending: <issue>` -- one side is behind. The issue in this repository
  that tracks the port is named as `#N`; when the sister is the one behind,
  that issue links the sister's port issue.
- `only here: <reason>` -- the sister repository has no copy.

Last sister commit reviewed: `0ef54590cd9feb038259ea79a82b24bbc282f473`

The rows that cite #368 were compared again with the sister at
`b7fbf65bdbcf31bedeea33923f0f6e1eb35e16d8`, and the
`akmods_build_and_publish.py` and `cli.py` rows at
`db880ae5187ab32360f2468e4216d140a978c356`. The other rows were not part
of those comparisons.

## Modules

| Module | Status | Note |
|---|---|---|
| `__init__.py` | same | |
| `akmods_build_and_publish.py` | differs on purpose: the `podman build` smoke test mounts its volume under `/tmp` here and at `/kernel_cache` in the sister, which avoids adding an entry to its allowed `/tmp` paths (the path is only a name inside the build); the comment on `BUILDAH_TMPDIR` differs in wording and issue number | Both run the smoke test on every akmods run (#406; sister Danathar/zfs-kinoite-complex#726) with the same host-backed `TMPDIR` as the real build. |
| `akmods_clone_pinned.py` | differs on purpose: the comment on the fetch timeout says the job's own timeout is what else bounds it (the jobs that run it here set `timeout-minutes`), where the sister's comment names GitHub's 360-minute default | The `git fetch` timeout itself (sister 0a05e37) is the same. |
| `akmods_configure_zfs_target.py` | same | |
| `boot_test.py` | differs on purpose: the `ZAC` names and the Aurora wording; this copy also records that stock aurora-dx passes the same checks, and says sshd is started whether or not the image enables it; this copy still lists `bootloader-update.service` as expected to fail, because its boot test runs bcvk v0.19.0, where the sister's runs v0.22.0, which masks the unit (sister af30fa1), and the comment on the list differs to match | The image pull is the sister's `run_cmd_with_retries` with a pull timeout (sister 0a05e37, cfdb192). Both copies list the units expected to fail in the VM in `EXPECTED_FAILED_UNITS` and warn on any other (this copy #273; the sister's #755, compared at `f3b3f4a`). When bcvk here reaches v0.22.0, port the sister's removal of the `bootloader-update.service` entry. |
| `check_akmods_cache.py` | differs on purpose: `main()` reads the required login once and passes it to `inspect_akmods_cache` as `creds`, where the sister's `inspect_akmods_cache` reads it from the environment itself; the docstring and comments explaining that differ to match, the comment about who can republish the cache says this repository builds the cache only on `main`, and the refusal names this repository's ZFS version label | Both copies require the login through the shared credential helper and build the cache tag with `akmods_cache_image_tag` (sister 3b5c1c7, 0059e42, af6e15f). |
| `check_stable_signal.py` | differs on purpose: label names and Aurora wording; the sister's hold on the last kernel OpenZFS supports (sister 97d54f6, a11d218, 250ab62) is not here, because this repository never holds the base on an older kernel: it builds for the newest upstream kernel, moves to a newer OpenZFS line when only that line supports it (#368), and otherwise fails and waits, so the sister's held-base checks and its skip of a scheduled rebuild while `:latest` is held are not here either; the audit-tag walk's deadline is 120 seconds here and 300 in the sister; this copy fails when the upstream image has no `ostree.linux` label; each copy's list of ignored paths follows its own `build.yml`; comments, docstrings and helper layout also differ | Both build unshipped main commits on schedule (#366), compare `:latest` with `select_zfs_version`'s choice for the upstream kernel, give each audit-tag inspect only the time left before the walk's deadline, and refuse `?` in a path filter (#368; the sister's Danathar/zfs-kinoite-complex#629, #638, #639). Both refuse `***` there too (#459). The shared credential helper (sister 3b5c1c7) is ported. |
| `classify_akmods_failure.py` | differs on purpose: the sister reports the signing key only when the log also says `No public key`, and says outright that the key is not pinned; this copy reports any failed OpenZFS signature check and says a corrupt or incomplete download is also possible, which is safe because the akmods build script prints the failure line only when a check fails; this copy matches that line and the curl error case-insensitively, and the sister also bounds the length of the gpg algorithm name; the wording of the summaries, comments and docstrings differs | Both check for the failed signature ahead of every failure kind, so a log that also has a network error still names the key (#368, #459). The same transient-network fix landed separately in each repository. The failure kinds (`upstream-compat`, `zfs-metadata`, `transient-network`, `unknown`) and their precedence are the same (#376). |
| `cli.py` | differs on purpose: the sister has `copy-held-base` (part of its kernel hold, which is not here), `prune-registry` and `check-ruleset-drift` commands this repository does not, and passes the options written after a command name to `check-ruleset-drift` | The merge-rule drift check (sister b6220f7, 3afefd3) runs only in the sister, which checks this repository's rules too. `akmods-podman-smoke` is in both (#406; sister Danathar/zfs-kinoite-complex#726). |
| `common.py` | differs on purpose: the sister has `is_registry_permission_error` and an `authenticate_source` option on `skopeo_copy`, which this copy does not; `skopeo_inspect_json`'s `timeout` (#368) is in both with a differently written default; otherwise comments and docstrings only; this copy's timeout comments say the job's own `timeout-minutes` is the other bound and name no sister run, and it leaves out the sister's record of the skopeo and cosign versions it checked the auth file against, which was made against the sister's own image | The timeouts and `run_cmd_with_retries` (sister 0a05e37, 43c9350, cfdb192), `registry_creds_from_env` and the refusal of a login that names no registry (sister 3b5c1c7, 5ca41bd), the `registry_auth_dir` docstring (sister fd7d7a4), and `skopeo_inspect_json` skipping the tag list (sister 27fff1c) are ported. |
| `export_repo_defaults.py` | same | |
| `pin_akmods_cache.py` | same | |
| `prepare_validation_build.py` | differs on purpose: the same private-package hint for a registry permission error landed separately in each repository (the sister's in af6e15f); the sister's check passes the job's registry login where this one reads anonymously, and the comment and the hint say so (sister #790); the sister also keeps the list of permission errors in `common.py`, and only this copy's hint points at `docs/building-locally.md` | |
| `promote_stable.py` | differs on purpose: this copy defines `STABLE_RE` itself, because the sister imports it from `prune_registry.py`, which this repository does not have; the sister's hold on the last kernel OpenZFS supports (sister 97d54f6, a11d218, 250ab62) is not here, because this repository never holds the base on an older kernel: it builds for the newest upstream kernel, moves to a newer OpenZFS line when only that line supports it (#368), and otherwise fails and waits, so the sister's refusal of a held candidate on an older base is not here either; the refusal of a candidate on an older OpenZFS line than `latest` (#368) is in both, written differently, and the sister's promotion also reports a line move in its step summary | The refusal to move `latest` back to an older run (sister 8a9a09d), the `cosign verify` timeout (sister 43c9350) and the shared credential helper (sister 3b5c1c7) are ported. The refusal to promote a candidate tag another run of the same commit has moved (#430) is in both; the sister's is Danathar/zfs-kinoite-complex#701. The refusal to move this run's own audit tag to another digest is in both; the sister's is Danathar/zfs-kinoite-complex#756. |
| `resolve_build_inputs.py` | differs on purpose: the sister's brew image inputs; the sister's hold on the last kernel OpenZFS supports (sister 97d54f6, a11d218, 250ab62) is not here, because this repository never holds the base on an older kernel: it builds for the newest upstream kernel, moves to a newer OpenZFS line when only that line supports it (#368), and otherwise fails and waits, so the sister's walk back to an older base is not here either; the docstring of the retried base-image pull names no sister run or job length; the stream name taken from the configured base image for a digest-pinned base is only here, because the sister's base publishes a tag equal to its version label; the signature check on the base image (#574) is only here, because it uses Universal Blue's key and the sister's base is Fedora's own image | Both read `:latest`'s ZFS label, resolve the release with `select_zfs_version`, and write `latest_zfs_minor_version` and `zfs_version_locked` (#368, #375; sister Danathar/zfs-kinoite-complex#638). The explicit, retried `podman pull` before the kernel listing is ported, with its per-attempt share of the transfer timeout (sister cfdb192, 05b2fd9). |
| `sign_image.py` | same | |
| `tagging_context.py` | same | |
| `write_akmods_badge.py` | differs on purpose: the sister's hold on the last kernel OpenZFS supports (sister 97d54f6, a11d218, 250ab62) is not here, because this repository never holds the base on an older kernel: it builds for the newest upstream kernel, moves to a newer OpenZFS line when only that line supports it (#368), and otherwise fails and waits; the sister's yellow "held at ..." badge and its keep-the-badge path for a missing build-inputs manifest come with that hold | |
| `write_build_inputs_manifest.py` | differs on purpose: the sister records its brew image inputs, which this repository does not build with, and its `kernel_held_from`; the sister's hold on the last kernel OpenZFS supports (sister 97d54f6, a11d218, 250ab62) is not here, because this repository never holds the base on an older kernel: it builds for the newest upstream kernel, moves to a newer OpenZFS line when only that line supports it (#368), and otherwise fails and waits | Both record `latest_zfs_minor_version` and `zfs_version_locked` for the OpenZFS line notice (#368, #375). |
| `write_last_good_build_badge.py` | same | |
| `zfs_line_notice.py` | same | The module and its `zfs-line-notice` command are in both (#368). `_plain()`, which removes backticks and line breaks from manifest values before they go into the notice, and the longer `notice_body` docstring were ported in #459. |
| `zfs_release.py` | differs on purpose: the GitHub API User-Agent names each repository; `select_zfs_version` landed separately in each (#368): it returns the version string here and a `ZfsSelection` there, helper names differ, this copy defines `ZFS_VERSION_LABEL` here, and an empty kernel release raises here where the sister returns the floor line's release; the sister's hold on the last kernel OpenZFS supports (sister 97d54f6, a11d218, 250ab62) is not here | `fetch_openzfs_meta` and `resolve_linux_maximum` are ported from the sister (#368). Both read `Linux-Minimum` and catch `http.client.HTTPException` on both fetches. |

The sister repository also has `prune_registry.py`, which removes old image
versions from the registry. This repository has no copy. The table lists only
the modules this repository has, so whether to adopt it is a separate
decision, not a row.

## Shared build steps

The composite actions the workflows run. Both repositories have all eight,
under the same names.

| Build step | Status | Note |
|---|---|---|
| `build-native-image` | differs on purpose: the sister builds its Homebrew payload in (a `brew_image` input, the `BREW_IMAGE` build argument and its label), and the image labels and description name each repository; the sister's hold on the last kernel OpenZFS supports (sister 97d54f6, a11d218, 250ab62) is not here, because this repository never holds the base on an older kernel: it builds for the newest upstream kernel, moves to a newer OpenZFS line when only that line supports it (#368), and otherwise fails and waits, so the sister's kernel-held image label is not here either | |
| `install-signing-tools` | same | Both repositories' `renovate.json` track the `cosign-release` pin with a `sigstore/cosign` manager and never automerge it (sister a32987f). |
| `load-ci-defaults` | same | |
| `prepare-main-akmods` | differs on purpose: the sister has Homebrew payload outputs (`brew_image_ref`, `brew_image_pinned`, `brew_image_digest`) this repository does not build with; the comments on the `allow_rebuild` input, the credential passing, the failure kinds and the ZFS version label differ in wording or repository name only; the sister's hold on the last kernel OpenZFS supports (sister 97d54f6) is not here, because this repository never holds the base on an older kernel: it builds for the newest upstream kernel, moves to a newer OpenZFS line when only that line supports it (#368), and otherwise fails and waits, so its kernel-held output is not here either | Both give the resolve step the registry login, and the manifest step `LATEST_ZFS_MINOR_VERSION` (#368) and `ZFS_VERSION_LOCKED` (#375). Both install a pinned `just` (#151; sister 2f04bdc, its #513). The pin is 1.58.0 here and 1.60.0 in the sister (its weekly dependency update, #775); Renovate tracks the pin in each repository. |
| `prepare-rechunk-host` | same | |
| `prepare-registry-context` | same | |
| `publish-native-image` | differs on purpose: comments only (each names its own issue for the signing split), and the push step lists `id` before `name` here | |
| `rechunk-native-image` | differs on purpose: comments only; they name which project's base hit E2BIG and which project's nightly the Chunkah pull failed in | Both pass only `.Config` to Chunkah (#72; sister 2f04bdc, its #513) and pull Chunkah explicitly with `--retry 5 --retry-delay 30s` before `podman run` (sister 69caea7, its #487). |

## Test tools

The scripts under `tests/` that check the tests themselves, or confine how they
run, rather than being tests. Both repositories have the same tools, under the
same names, and keep them in step by hand, except where a row says `only here`.

| Test tool | Status | Note |
|---|---|---|
| `bash_launcher.py` | differs on purpose: the interface and the file layout (here `run_bash` with `stubs`, `tools` and `env`; there `BashSandbox` and `run_bash` with `utilities`), and the exact wording; the launchers match in what they do: bash starts by absolute path with `--norc --noprofile` and closed stdin in a fresh environment, `PATH` holds only stubs and plain utilities, the guarded tools include `curl` and `python3`, a missing utility or no bash is an error and never a skip, the step starts in the temporary `HOME`, and no other option reaches `subprocess` (#373, #381; the sister's port is Danathar/zfs-kinoite-complex#642); the launcher also marks the one bash it starts, by its path, and registers its stub directory with the runtime guard (#385, #393) | The runtime hook in `subprocess_guard.py`, not the scan, is what guarantees no test starts a shell or a real container tool. `tests/test_bash_launcher.py` keeps a static scan that gives a precise error at lint time, and exempts only `bash_launcher.py` by exact path. The scan sees other import names, argument lists built with `+`, `env bash`, repository scripts run by their shebang, `exec`/`spawn`/`pty`/`asyncio` starters, `subprocess.getoutput` and `getstatusoutput`, and a child given the host's `PATH`, and it still leaks (a plain string as argv, `executable=`, wrappers such as `timeout bash`), which is why it is not the guarantee. |
| `check_coverage.py` | differs on purpose: comments and docstrings only; the sister's name the projects its per-module floors came from and say its `.claude/settings.json` allows the command, where this copy says an agent's permission config may allow it, and this copy's `lowerable_ceilings` docstring also names branch ceilings | Both run git with `core.fsmonitor` switched off. Both enforce a missing-statement ceiling per module and report one that could be lowered (added here in #304). Both enforce `branch_ceilings`, a per-module ceiling on untaken branch outcomes, and exit 2 when the manifest sets it but the report has no branch data (#438; the sister's port is Danathar/zfs-kinoite-complex#713). |
| `conftest.py` | differs on purpose: both install the runtime process guard before pytest imports any test module; here it imports `tests.subprocess_guard` by package name after putting the repository root on `sys.path`, where the sister loads `tests/process_guard.py` by path under the name `tests.process_guard` | Both repositories also install the guard under `unittest discover` from `tests/_guard/__init__.py`, a package that sorts before every other entry (#393). |
| `mutation_check.py` | differs on purpose: the comments and docstrings, where each names its own issues and this copy says it is a copy of the sister's and why line coverage leaves the hook out; the parallel hook-mutant run (#466) is written to match the sister's `bf4fd02` rather than to differ from it; this copy's `HOOK_TESTS` also lists `tests/test_claude_settings_git_env.py`, and it also finds the tests that join a workflow's file name to a constant for its directory. Added here in #244. Both mutate the changed lines of the git guard hook (#329; sister's #590), put a mutated file back when the run is stopped (#332; sister's #592) and mutate the workflow and action YAML wiring (sister f73fee3). Compared with the sister at `bf4fd02`: both run the hook's mutants in parallel, one throwaway copy of the checkout per processor, and run a mutant that timed out beside the others again alone (#466). Both copies take `--budget-seconds` (default 3000): once spent, no new hook or YAML mutant starts, the report counts the ones that never ran, and the run exits 1 naming the budget (this copy #504/#505; the sister's #745/#746, compared at `1206263`). Both copies have `bash/DeleteCaseArm` (this copy #521; the sister's #750) and `bash/DropRegexBranch` (the sister's #783, ported here). |
| `run_tests.py` | differs on purpose: each forwards the typeguard options of the typeguard on its own CI runner (this copy the four typeguard 4.4.4 offers; the sister also forwards `--typeguard-packages-ignore`); this copy also refuses `--noconftest` and runs the pytest-less fallback only over the whole `tests/` directory, because either would skip the runtime process guard's install (#393); otherwise comment wording and the layout of one line | Both refuse the other pytest options the same way and run git with `core.fsmonitor` switched off. Each lists every other option it forwards in `FORWARDED`, which `tests/test_run_tests.py` holds against the installed pytest; compare the two sets when either side changes one. The sister still forwards `--noconftest`; its process guard follow-up to #385 is where it takes the same refusal. |
| `subprocess_guard.py` | only here: the sister has the same runtime backstop under another name, `tests/process_guard.py`. Both refuse, in the whole test process, a real container or network tool, a shell or a shell script the launcher did not start; both raise a `BaseException`, refuse a guarded tool that resolves to nothing, judge a stub directory by the real path of the file, refuse a wrapper option they cannot read and a chain deeper than `MAX_WRAPPER_DEPTH` (8), give the launcher a mark that allows only the one bash it names, and install from `conftest.py` and `tests/_guard/__init__.py` (#385, #393) | Where this copy is stricter, on purpose until the sister takes the same choice: it also follows `env -C`/`--chdir`, `ionice` and `setsid`; refuses the starters it cannot follow (`xargs`, `flock`, `unshare`, `busybox`, `su`, `pkexec`, `host-spawn` and the rest of `OPAQUE_STARTERS`); refuses a guarded tool found in the process-wide stub directory rather than letting the stub run; refuses a repository script whatever its interpreter; and only `tests/bash_launcher.py` may name the launcher's mark (`tests/test_bash_launcher.py`). `tests/test_00_subprocess_guard.py` records at import whether the hook was already on, as the sister's `tests/test_process_guard_probe.py` does, and proves it is on under `pytest`, `run_tests.py` and `unittest discover`. |

## Safety-critical tests

The test modules `.github/labeler.yml` lists under `area/safety-critical`. They
get Tier 3 review, but the Hive no longer holds them for the owner to merge: the
owner took `tests/test_security_ai_doc.py` off the owner-merge list on
2026-12-11. They are what keeps a workflow away from the signing key and the
token narrow, and both copies stay green when one is
behind, because each only tests its own repository. The list is read from the
labeler, so a test module newly marked safety-critical needs a row here with no
other edit. `same` rows are compared byte for byte, as in the other tables.

| Test module | Status | Note |
|---|---|---|
| `test_security_ai_doc.py` | differs on purpose: the two copies were written separately and are laid out differently | The placement check was compared again with the sister at `2cb2c90`, and the two now agree. Both refuse the key's value in a signing job's job-level `env` or `container` block and allow it in only one step of each signing job, a plain script (no `uses` or `with`) that ends in the isolated signer, and both refuse a signing script that names `SIGNING_SECRET` or `COSIGN_PRIVATE_KEY` in any letter case. Both read `.yaml` files as well as `.yml` in their secret checks (ported here in #468, compared at sister `6e21dbb`). Both copies check every whole job of `build.yml`, as PyYAML parses it, for a read of the key without the `production-signing` environment, and refuse a read anywhere in `build.yml` outside `jobs` (the sister's since Danathar/zfs-kinoite-complex#730). The differences that remain are layout only: this copy joins the seven-file safety-critical list in `docs/SECURITY-AI.md` to AGENTS.md section 0 rule 2 and the four boundary files the page links, and joins the trigger table to the workflows; the sister joins the whole Secret inventory table to the workflows and the signing section to the jobs of `build.yml` (it reads them with PyYAML), and has a `workflow_paths()` helper from `tests/test_docs_consistency.py`. A file that does not parse as YAML is reported as a finding here and fails as a test error in the sister. Both refuse a use of the `secrets` context other than `secrets.NAME` (`secrets['X']`, `toJSON(secrets)`, the bare context, `Secrets.NAME` in another case) in every file, `build.yml` included, so the secret inventory, which reads only `secrets.NAME`, sees every read in the files it scans; and both run the same rules on each file as PyYAML's BaseLoader decodes it (#419 here; the sister's Danathar/zfs-kinoite-complex#693, which closed the `build.yml` gap #420 recorded). |

`tests/test_workflow_permissions_policy.py`, the test that makes every widening
of a workflow's token an edit to `.github/policies/workflow-permissions.json`,
is not in the labeler's list, so it has no row above. It differs from the
sister's copy on purpose, in wording only: the sister imports `workflow_paths()`
from `tests/test_docs_consistency.py` where this copy globs both workflow
suffixes itself, the docstring names a different test for the guarded-import
rule, a comment in the sister names the review that found a case, and the
synthetic workflow's runner label is `ubuntu-26.04` here and `ubuntu-24.04`
there. Checked against the sister at `dd28d4f2b804f9d50dcea8b6617691ae2803aadf`;
the check on what the test covers is the same.

## Image build files

The code that runs inside the image build and decides what the published image
contains: the `Containerfile`, `build_files/`, `containerfiles/*/*.py`,
`files/scripts/*.py` and `shared/*.py`. Rows name the path from the repository
root. Data files under `files/usr/` are not listed: they hold no logic, and the
tmpfiles file is named after each repository.

| File | Status | Note |
|---|---|---|
| `Containerfile` | differs on purpose: the sister builds on Fedora Kinoite and adds the Homebrew payload as its own stage, checking that payload's file list before copying it in; this image inherits Homebrew from Aurora, so that stage is left commented out here; the image names differ | |
| `build_files/build-image.sh` | differs on purpose: this copy installs `crun-krun`; the sister clears `/run/selinux-policy` after `pcp-selinux-import`, which this build does not need (its `bootc container lint` passes with no warning); the comments around the two Homebrew checks say where each copy's payload comes from (the sister copies it in, this image inherits it from Aurora), and the sister's header points at its payload inventory check | The Homebrew login-shell fragment removal, `brew-path.sh`, the `brew-setup.service` private `/tmp` and both build-time checks were ported in #284 (sister 18cee5e, 09c8154). The sister's payload inventory check (9a02a11) was not: it checks its own `COPY --from=brew` stage, and here the payload arrives inside the base image. |
| `containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py` | differs on purpose: the default akmods image template names each repository; the comments on the `skopeo copy` timeout differ in wording only; this copy refuses a base image that ships `zfs` or `libzfs*` packages (#368) | The timeout on the akmods cache `skopeo copy` (sister 0a05e37) was ported in #288. |
| `files/scripts/configure_signing_policy.py` | same | |
| `shared/__init__.py` | same | |
| `shared/command_args.py` | differs on purpose: comments only; the sister's explains why the credential-flag set stays now that no helper passes a credential in argv | |
| `shared/kernel_release.py` | same | |
| `shared/oci_layout.py` | same | |
