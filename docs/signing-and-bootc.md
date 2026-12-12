# Signing And Bootc Trust

This document describes how this repository signs published bootc images, how
the image enforces that trust during future upgrades, and which compatibility
details matter for current Fedora/Aurora bootc systems.

## Short Version

This repository uses a self-managed cosign keypair:

1. `cosign.pub` is committed to the repo.
2. The matching private key is stored in the GitHub Actions secret
   `SIGNING_SECRET`.
3. CI signs the exact image digest after pushing the candidate image.
4. The image build installs `cosign.pub` into `/etc/pki/containers/`.
5. The image writes `/etc/containers/policy.json` and a
   `/etc/containers/registries.d/` file so future `bootc upgrade` operations
   require a matching signature for `ghcr.io/danathar/zfs-aurora-complex`.
   The policy starts from the base image's own (`/etc` if it has one, else
   `/usr/share/containers/policy.json`) with this repository's rule added, and
   the build fails rather than write a policy whose default accepts any image.
6. Those three in-image files govern upgrades, not the first switch. A stock
   Aurora DX host has none of them, and its policy (in
   `/usr/share/containers/policy.json`, default `reject`) has no rule for this
   repository, so the operator installs the same key, policy entry, and
   `registries.d` file on the host before switching. The policy entry is added
   to a copy of the policy already in force, not a new file. See
   [`docs/install-and-verify.md`](./install-and-verify.md), step 1.

Set up host-side trust first (`docs/install-and-verify.md`, step 1), then use
this command for the first switch from stock Aurora DX into this image:

```bash
sudo bootc switch --enforce-container-sigpolicy ghcr.io/danathar/zfs-aurora-complex:latest
sudo systemctl reboot
```

After booting into this image family, normal upgrades should be:

```bash
sudo bootc upgrade
```

## What Gets Signed

Container tags move. Digests do not.

For that reason, the signing helper resolves the pushed tag to an immutable
digest and signs:

```text
ghcr.io/danathar/zfs-aurora-complex@sha256:<digest>
```

It does not sign just `:latest` as a string. The tag is only a convenient way to
find the digest. The signature is tied to the content digest.

This is why promotion does not need to sign `latest` a second time. Promotion
copies the already-signed candidate digest to `latest` and to an audit tag. If
all three tags resolve to the same digest, the existing digest signature covers
all of them.

## Publication Order

The main workflow avoids leaving user-facing tags on unsigned content.

For the candidate image, two jobs in `.github/workflows/build.yml` do this.

`build-candidate-image` holds no signing key. It builds the local image under
the requested candidate tag with `.github/actions/build-native-image/action.yml`
and rechunks it in place with `.github/actions/rechunk-native-image/action.yml`.
Then `.github/actions/publish-native-image/action.yml`:

1. retags it to a transient non-publishable tag:
   `candidate-<sha>-<fedora>-unsigned-<run_id>`
2. pushes only the transient tag, and outputs the digest podman stored

`sign-candidate-image` runs in the `production-signing` environment and:

1. confirms the transient tag in the registry resolves to the pushed digest
2. signs that digest and verifies the signature
   (`python3 -I ci_tools/sign_image.py`, standard library only)
3. copies the same digest to the requested candidate tag

Only code-owned code runs in a job that holds the key: `build.yml` itself,
pinned third-party actions, the code-owned `install-signing-tools` action, and
`ci_tools/sign_image.py` (issue #177).

Then the promote job copies the same digest to:

1. `stable-<run>-<sha>`
2. `latest`

That order is deliberate. `build.yml` cancels an in-progress run on a newer
push, so a cancellation between the two copies should leave an audit record with
no `latest` move rather than a moved `latest` with no audit record.

If the sign step fails, the user-facing candidate tag and `latest` do not move.

## In-Image Trust Policy

During the image build, `build_files/build-image.sh` installs the public key and
calls `files/scripts/configure_signing_policy.py`.

That helper writes a repository-specific policy for:

```text
ghcr.io/danathar/zfs-aurora-complex
```

The policy type is `sigstoreSigned`, with:

```json
{
  "type": "sigstoreSigned",
  "keyPath": "/etc/pki/containers/zfs-aurora-complex.pub",
  "signedIdentity": {"type": "matchRepository"}
}
```

The image also writes a registries.d file for the same repository with:

```yaml
docker:
  ghcr.io/danathar/zfs-aurora-complex:
    use-sigstore-attachments: true
```

That `use-sigstore-attachments` entry is important. The containers/image policy
engine used by `bootc`, `skopeo`, `podman`, and related tooling needs it to
discover cosign signatures stored in a registry for `sigstoreSigned` policy
checks.

## Cosign V3 Compatibility

This repository intentionally uses legacy cosign signature attachments for now:

```bash
cosign sign \
  --yes \
  --new-bundle-format=false \
  --use-signing-config=false \
  --registry-referrers-mode=legacy \
  --key env://COSIGN_PRIVATE_KEY \
  ghcr.io/danathar/zfs-aurora-complex@sha256:<digest>
```

The matching verify command also uses:

```bash
cosign verify --new-bundle-format=false --key cosign.pub ...
```

Reason: cosign v3 defaults to newer Sigstore bundle and OCI referrer behavior.
That can be valid for `cosign verify`, but current bootc/containers-image
`sigstoreSigned` policy checks in this repo expect the older sigstore attachment
storage path enabled by `use-sigstore-attachments`.

The visible registry artifact for a bootc-compatible signature is a tag like:

```text
sha256-<digest-without-colon>.sig
```

If this tag is missing, `cosign verify` might still succeed with its default
new-format behavior while `bootc upgrade` fails with:

```text
A signature was required, but no signature exists
```

For this repo, the bootc-compatible verification check is:

```bash
cosign verify \
  --key cosign.pub \
  --new-bundle-format=false \
  ghcr.io/danathar/zfs-aurora-complex:latest
```

## Incident Note: What Went Wrong In April 2026

The failure was not caused by the VM, the first switch command, or a mismatched
public key. The VM had the correct signed origin, the committed `cosign.pub`
matched the public key installed under `/etc/pki/containers/`, and the in-image
policy correctly required signatures for this repository.

The break was a signature storage-format mismatch:

1. CI used cosign v3 defaults.
2. Cosign v3 wrote a newer Sigstore bundle / OCI-referrer signature.
3. Default `cosign verify` could find that signature.
4. The bootc/containers-image policy path used by this image looked for legacy
   sigstore attachments through `use-sigstore-attachments`.
5. The legacy `sha256-<digest>.sig` attachment did not exist, so `bootc upgrade`
   correctly reported that no usable signature existed.

The fix was to make `ci_tools/sign_image.py` sign and verify in the legacy
format that bootc policy can discover:

```bash
--new-bundle-format=false
--use-signing-config=false
--registry-referrers-mode=legacy
```

The first two flags select the older signature payload path and disable cosign
v3's default signing config flow. The third flag stores the signature as a
legacy registry attachment instead of only as an OCI referrer.

## Operational Checks

Inspect the current published digest:

```bash
skopeo inspect --format '{{ .Digest }}' \
  docker://ghcr.io/danathar/zfs-aurora-complex:latest
```

Verify the signature in the same format bootc policy expects:

```bash
cosign verify \
  --key cosign.pub \
  --new-bundle-format=false \
  ghcr.io/danathar/zfs-aurora-complex:latest
```

Check for the legacy signature attachment tag:

```bash
digest="$(skopeo inspect --format '{{ .Digest }}' \
  docker://ghcr.io/danathar/zfs-aurora-complex:latest)"
sig_tag="sha256-${digest#sha256:}.sig"
skopeo inspect "docker://ghcr.io/danathar/zfs-aurora-complex:${sig_tag}"
```

On a booted machine, confirm the origin is signed:

```bash
bootc status
```

The image reference should show `ostree-image-signed:docker://...` during
upgrade checks.

## Why `UpdateVersion` And `UpdateDigest` Appear

`UpdateVersion` and `UpdateDigest` in `bootc status` are bootc/ostree update
metadata. They are not signature records and they are not created by this repo's
build scripts.

In the common case after upgrading this repo's image, the status output can look
like this:

```text
Booted image: ghcr.io/danathar/zfs-aurora-complex:latest
  Digest: sha256:<current>

Rollback image: ghcr.io/danathar/zfs-aurora-complex:latest
  Digest: sha256:<previous>
  UpdateVersion: ...
  UpdateDigest: sha256:<current>
```

Those update fields are attached to the rollback deployment. They mean that, if
the rollback deployment were booted and checked against its tracked ref,
`ghcr.io/danathar/zfs-aurora-complex:latest`, the available update would be the
current digest. That is expected when both the booted and rollback deployments
track the same moving tag and `latest` now points at the image you are already
running.

This is why `bootc upgrade` can still correctly say:

```text
No update available.
```

The booted deployment already matches the current remote digest.

This is normal bootc/ostree behavior and can be seen on stock Universal Blue
images too. The important confirmation is that the fields are informational:
they describe what bootc last learned about the tracked image ref, not a pending
unsigned update and not a custom signing artifact.

## Key Rotation

Rotating the keypair changes which private key signs future images and which
public key booted machines trust.

Before publishing images signed by a new private key, make sure machines that
already booted this image have the new public key installed at:

```text
/etc/pki/containers/zfs-aurora-complex.pub
```

Manual install command:

```bash
sudo install -m 0644 cosign.pub /etc/pki/containers/zfs-aurora-complex.pub
```

If the registry image is signed with a new key but the machine still has the old
public key, `bootc upgrade` should fail. That is expected and is exactly what
the trust policy is supposed to enforce.

## Common Gotchas

1. `cosign verify` without `--new-bundle-format=false` can verify signatures
   that bootc's current policy path will not discover.
2. Signing a tag is not the same mental model as signing a digest. This repo
   signs digests.
3. Copying one signed digest to another tag does not require another signature.
4. Local builds are not automatically trusted by a strict bootc policy.
5. The policy is repository-specific. Renaming the image repository requires
   updating the image policy and registries.d scope.
6. Do not pass any credential in command argv -- registry or otherwise.
   `/proc/<pid>/cmdline` is world-readable for the lifetime of a process, so a
   token passed as `-p`, `--password`, `--creds`, `--registry-password`, or
   inside a `https://user:token@host/...` URL is readable by anything else
   running on the runner at that moment, including a step this repository did
   not write. So is the `password:` input of `redhat-actions/push-to-registry`,
   which that action hands to `podman push --creds`. The rule was written for
   registry secrets and its reason never depended on that. Exceptions were
   found and converted one at a time: the `github.token` the status-branch
   publisher handed to `git remote add` (#271), and the akmods `Justfile`'s
   `login` recipe, which `ci_tools/akmods_build_and_publish.py` runs as
   `just login` and which passed the registry token to `podman login -p`
   until Danathar/akmods#249 changed it to read the token on stdin.
   `tests/test_no_credential_in_argv.py` now fails the build on the next one:
   it reads every workflow and composite-action `run:` script, every tracked
   `*.sh`, every argv list in `ci_tools/`, and the akmods recipes `ci_tools/`
   runs, at the akmods ref `ci/defaults.json` names. There are four ways a job
   here satisfies the rule, and all four are in use:
   - Authenticate the whole job with `docker/login-action` first and let
     `skopeo`/`cosign` pick the credential up from the Docker config. This is
     what `sign-akmods-cache`, `sign-candidate-image` and `promote-stable` do.
   - Where a helper is handed the credential directly, hand it over in a file.
     `ci_tools/common.py`'s `registry_auth_dir` writes a `0600` Docker-format
     `config.json` into a temporary directory that lives only for the duration
     of the one command: `skopeo` reads it through
     `--authfile`/`--src-authfile`/`--dest-authfile`, and `cosign` reads it
     through `DOCKER_CONFIG`. This is what the akmods cache check, the stable
     signal check and the promotion helpers do. The `podman push` in
     `.github/actions/publish-native-image/action.yml` writes the same shape
     inline in bash and passes it as `--authfile`. That job has no
     `docker/login-action` login, so the file is the push's only credential.
   - For `git`, give it a credential file and a credential-free URL. The
     "Publish badges to status branch" step in
     `.github/workflows/akmods-failure-triage.yml` writes the token to a `0600`
     file with the `printf` builtin -- so the token is never argv of `printf`
     either -- and points git at it with
     `credential.helper "store --file=..."`, resetting any inherited helper
     with an empty `credential.helper` first. The remote is then added as a
     plain `https://github.com/<owner>/<repo>.git`, and everything downstream
     addresses it by the name `origin`. This also keeps the token out of
     `<work_dir>/.git/config`, where the URL form left it for the rest of the
     step.
   - Pipe it to a program that reads it on stdin. The akmods `login` recipe
     runs `printf '%s' "$REGISTRY_TOKEN" | podman login ... --password-stdin`,
     and `printf` is a shell builtin, so no process starts with the token in
     its arguments. A `printf` whose output becomes another command's
     argument, through `$(...)`, puts the token right back in argv.

   All four close the *cross-uid* hole that argv opens: `cmdline` is mode
   0444, a credential file is mode 0600, and a pipe reaches only the process
   reading it. None is a defense against a hostile process running as the
   same uid in the same job, and nothing available inside a job would be —
   that process can read the token straight out of `/proc/<pid>/environ`
   (mode 0400) of the step it was passed to. Between the job-level login and
   the per-command auth file, the auth file is the tighter one: the job-level
   login leaves the credential in `~/.docker/config.json` until the job ends.

   `redact_command_args` in `shared/command_args.py` is a backstop for *error
   text* only. It cannot satisfy this rule, because it does nothing about the
   argv of a running process.
7. Keep `cosign.key` out of git. Only `cosign.pub` belongs in the repository.

## References

- Bootc switch manual: https://bootc-dev.github.io/bootc/man/bootc-switch.html
- Sigstore container signing docs: https://docs.sigstore.dev/cosign/signing/signing_with_containers/
- containers-policy.json `sigstoreSigned` docs: https://manpages.debian.org/bookworm/golang-github-containers-image/containers-policy.json.5.en.html
- Cosign v3 release notes: https://github.com/sigstore/cosign/releases
