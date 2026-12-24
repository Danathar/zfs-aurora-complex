"""
Script: ci_tools/promote_stable.py
What: Promotes the tested candidate tag to stable tags in the same image repository.
Doing: Refuses when the candidate tag no longer holds the digest this run signed, when a newer
run already promoted, when this run's audit tag already holds another digest, or when the
candidate runs an older OpenZFS line than `latest`, then copies the candidate digest to one
immutable audit tag, then to `latest`.
Why: Candidate-first promotion keeps broken builds from advancing the normal user-facing tag.
Goal: Update stable tags without rebuilding the image a second time.
"""

from __future__ import annotations

import os
import re

from ci_tools.common import (
    COSIGN_TIMEOUT,
    REGISTRY_METADATA_TIMEOUT,
    REPO_ROOT,
    CiToolError,
    normalize_owner,
    registry_auth_dir,
    registry_auth_file,
    registry_creds_from_env,
    require_env,
    require_env_or_default,
    run_cmd,
    run_json_cmd,
    skopeo_copy,
    skopeo_inspect_digest,
    skopeo_inspect_json_optional,
)
from ci_tools.tagging_context import build_candidate_tag
from ci_tools.zfs_release import MINOR_VERSION_RE, ZFS_VERSION_LABEL, zfs_line

# The immutable audit tag `main()` writes: `stable-<run_number>-<sha_short>`.
STABLE_RE = re.compile(r"^stable-\d+-[0-9a-f]+$")


def list_repository_tags(
    repository_ref: str, *, creds: str | None, timeout: float = REGISTRY_METADATA_TIMEOUT
) -> list[str]:
    """
    Return every tag in one image repository (`docker://host/org/name`).

    `timeout` lets a caller with a deadline of its own give the listing less
    than the usual `REGISTRY_METADATA_TIMEOUT`.

    `creds` reaches `skopeo` as an `--authfile`, never as `--creds`; see
    `registry_auth_dir` for why.
    """
    with registry_auth_dir(creds, repository_ref) as auth_dir:
        command = ["skopeo", "list-tags"]
        if auth_dir:
            command.extend(["--authfile", registry_auth_file(auth_dir)])
        command.append(repository_ref)
        listing = run_json_cmd(command, timeout=timeout)
    tags = listing.get("Tags")
    if not isinstance(tags, list):
        raise CiToolError(f"Missing tag list in skopeo list-tags output for {repository_ref}")
    return [str(tag) for tag in tags]


def refuse_older_than_published(*, run_number: str, tags: list[str]) -> None:
    """
    Refuse to promote when a newer run has already promoted.

    Every promotion writes `stable-<run>-<sha7>` before it moves `latest`, so
    the highest run number among those tags is the newest build that reached
    users. Re-running an old, finished run keeps that run's
    `GITHUB_RUN_NUMBER`, and the in-progress `concurrency` cancel in
    `build.yml` does not stop it. Without this check such a re-run would move
    `latest` back to an older image, and an older image may be unable to
    import pools whose features a newer one enabled (`docs/SECURITY-AI.md`).

    An equal run number is allowed: that is a re-run of the same build. Such a
    re-run does not necessarily find the same image under the candidate tag:
    the tag carries no run id, so a later run of the same commit that did not
    promote can have moved it. `refuse_moved_candidate_tag` refuses that case.
    A deliberate rollback is a new dispatch, which gets a new, higher run
    number.

    `GITHUB_RUN_NUMBER` counts per workflow. If promotion ever moves to a
    workflow whose count is lower than the existing `stable-*` tags, this check
    refuses every promotion until those tags are removed. That is the
    fail-closed direction.
    """
    if not run_number.isdigit():
        raise CiToolError(f"GITHUB_RUN_NUMBER is not a run number: {run_number!r}")
    published = [int(tag.split("-")[1]) for tag in tags if STABLE_RE.match(tag)]
    if published and max(published) > int(run_number):
        raise CiToolError(
            f"Refusing to promote run {run_number}: run {max(published)} has already "
            "promoted a newer image to latest. Re-running an older build's promotion "
            "would move latest backwards. To roll back on purpose, start a new run."
        )


def refuse_moved_candidate_tag(
    *, candidate_tag: str, resolved_digest: str, signed_digest: str
) -> None:
    """
    Refuse to promote when the candidate tag no longer holds this run's image.

    The candidate tag is `candidate-<sha7>-<fedora>`, with no run id, so every
    run of one commit and Fedora version moves the same tag. When run N's
    promotion fails and run N+1 of the same commit signs a new image under that
    tag without promoting it (for example a dispatch with
    `promote_to_stable=false`), re-running run N's failed promotion would
    otherwise resolve the tag to run N+1's image and publish it. The image
    is validly signed and the run-number check allows an equal run, so nothing
    else stops it.

    `signed_digest` is the digest `sign-candidate-image` signed in this run;
    "Re-run failed jobs" keeps the outputs of jobs that already succeeded, so a
    re-run still carries the original run's digest.
    """
    if resolved_digest != signed_digest:
        raise CiToolError(
            f"Refusing to promote: {candidate_tag} resolves to {resolved_digest}, but this "
            f"run signed {signed_digest}. Another run of the same commit has moved the "
            "candidate tag since. To promote this commit, start a new run."
        )


def refuse_moved_audit_tag(
    *, audit_tag: str, audit_ref: str, tags: list[str], signed_digest: str, creds: str
) -> None:
    """
    Refuse to promote when this run's audit tag already names another image.

    `refuse_older_than_published` allows an equal run number, so a promotion
    that stopped between the audit copy and the `latest` copy can be finished.
    "Re-run failed jobs" keeps this run's digest, and the audit tag already
    holds it. "Re-run all jobs" builds and signs a new image under the same run
    number and commit. Without this check it would move the audit tag off the
    image that run already published, and nothing would name that image any more.
    """
    if audit_tag not in tags:
        return
    published_digest = skopeo_inspect_digest(audit_ref, creds=creds)
    if published_digest != signed_digest:
        raise CiToolError(
            f"Refusing to promote: audit tag {audit_tag} already holds {published_digest}, "
            f"but this run signed {signed_digest}. An audit tag never moves. To promote "
            "this commit again, start a new run."
        )


def zfs_version_label(image_ref: str, *, creds: str) -> str | None:
    """Return one image's `zfs-version` label, "" when it has none, or None when there is no image."""
    inspect_json = skopeo_inspect_json_optional(image_ref, creds=creds)
    if inspect_json is None:
        return None
    return str((inspect_json.get("Labels") or {}).get(ZFS_VERSION_LABEL) or "")


def refuse_older_zfs_line(
    *, candidate_zfs_version: str, latest_zfs_version: str | None, configured_line: str
) -> None:
    """
    Refuse to promote a candidate on an older OpenZFS line than `latest` runs.

    The run-number check above does not cover this: a lock-file replay of an
    old lock is a new run with a higher number, and `promote_to_stable`
    defaults to true, so without this a replay of a 2.4 lock would move
    `latest` back from 2.5. A pool created on the newer line may not import on
    the older one.

    `latest_zfs_version` is None when there is no `latest` yet: then nothing
    can move back, and this promotes. When `latest` exists but its label is
    missing or not `X.Y.Z` (no image this pipeline builds lacks it), the
    candidate is promoted only when its line is not older than
    `configured_line`, and the run log says so.
    """
    candidate_line = zfs_line(candidate_zfs_version)
    if candidate_line is None:
        raise CiToolError(
            f"Refusing to promote: the candidate's {ZFS_VERSION_LABEL} label "
            f"{candidate_zfs_version!r} is not an exact OpenZFS release."
        )
    if latest_zfs_version is None:
        return
    latest_line = zfs_line(latest_zfs_version)
    if latest_line is None:
        configured_match = MINOR_VERSION_RE.match(configured_line)
        if not configured_match:
            raise CiToolError(f"Invalid ZFS minor version: {configured_line!r}")
        floor = (int(configured_match.group(1)), int(configured_match.group(2)))
        print(
            f"latest has no usable {ZFS_VERSION_LABEL} label ({latest_zfs_version!r}); "
            f"comparing the candidate's OpenZFS {candidate_zfs_version} with the "
            f"configured line {configured_line} instead"
        )
        if candidate_line < floor:
            raise CiToolError(
                f"Refusing to promote OpenZFS {candidate_zfs_version}: it is older than "
                f"the configured line {configured_line}, and latest's own line is unknown."
            )
        return
    if candidate_line < latest_line:
        raise CiToolError(
            f"Refusing to promote OpenZFS {candidate_zfs_version}: latest runs "
            f"{latest_zfs_version}, a newer line. Moving latest back to an older OpenZFS "
            "line could leave pools created since unable to import."
        )


def verify_candidate_signature(*, image_org: str, image_name: str, candidate_digest: str) -> None:
    """
    Re-verify the candidate signature in this job before promoting it.

    The candidate was already signed and verified when it was published, but
    that happened in a different job on a different runner. Promotion is the
    step that actually points `latest` at a digest, so it should be able to
    prove locally -- not infer from an earlier job -- that the digest it is
    about to promote carries a valid signature from this repo's committed key.

    Verification uses the same committed `cosign.pub` that is baked into the
    image and that booted systems enforce, so a key mismatch fails here rather
    than on a user's machine at `bootc upgrade` time.
    """

    verification_key = os.environ.get("COSIGN_PUBLIC_KEY_PATH", "").strip() or str(
        REPO_ROOT / "cosign.pub"
    )
    if not os.path.exists(verification_key):
        raise CiToolError(f"Missing required verification key file: {verification_key}")

    digest_ref = f"ghcr.io/{image_org}/{image_name}@{candidate_digest}"
    run_cmd(
        [
            "cosign",
            "verify",
            "--new-bundle-format=false",
            "--key",
            verification_key,
            digest_ref,
        ],
        timeout=COSIGN_TIMEOUT,
    )
    print(f"Verified candidate signature before promotion: {digest_ref}")


def _copy_and_verify_digest(*, source_digest: str, source_ref: str, destination_ref: str, creds: str) -> None:
    """
    Copy `source_ref` to `destination_ref`, then confirm the copy landed at the
    exact source digest.

    `--preserve-digests` and `--multi-arch=all` should already keep the digest
    unchanged, but this check keeps the promotion fail-closed if skopeo's
    conversion behavior ever changes: `latest` must never silently point at
    something other than what was signed.
    """
    skopeo_copy(source_ref, destination_ref, creds=creds, preserve_digests=True, multi_arch="all")
    destination_digest = skopeo_inspect_digest(destination_ref, creds=creds)
    if destination_digest != source_digest:
        raise CiToolError(
            f"Promoted digest mismatch: copying {source_ref} to {destination_ref} "
            f"produced {destination_digest}, expected {source_digest}"
        )


def main() -> None:
    # Inputs from workflow context and job env.
    image_org = normalize_owner(require_env("GITHUB_REPOSITORY_OWNER"))
    creds = registry_creds_from_env(required=True)
    fedora_version = require_env("FEDORA_VERSION")
    image_name = require_env("IMAGE_NAME")
    run_number = require_env("GITHUB_RUN_NUMBER")
    github_sha = require_env("GITHUB_SHA")
    signed_digest = require_env("CANDIDATE_DIGEST")
    sha_short = github_sha[:7]

    # Candidate tags are built and pushed earlier in the workflow under the same
    # repository path. Promotion only moves stable-facing tags after that build passes.
    candidate_tag = build_candidate_tag(github_sha=github_sha, fedora_version=fedora_version)
    candidate_by_tag = f"docker://ghcr.io/{image_org}/{image_name}:{candidate_tag}"
    candidate_digest = skopeo_inspect_digest(candidate_by_tag, creds=creds)

    # Fail closed before any tag moves: never promote an image this run did
    # not sign, even when the candidate tag now points at one.
    refuse_moved_candidate_tag(
        candidate_tag=candidate_tag, resolved_digest=candidate_digest, signed_digest=signed_digest
    )
    candidate_ref = f"docker://ghcr.io/{image_org}/{image_name}@{candidate_digest}"

    # Fail closed before any tag moves: never promote a digest we cannot prove
    # is signed by this repo's committed key.
    verify_candidate_signature(
        image_org=image_org, image_name=image_name, candidate_digest=candidate_digest
    )

    # Fail closed before any tag moves: never move `latest` backwards to an
    # image older than the one a newer run already promoted.
    tags = list_repository_tags(f"docker://ghcr.io/{image_org}/{image_name}", creds=creds)
    refuse_older_than_published(run_number=run_number, tags=tags)

    # Fail closed before any tag moves: never repoint an audit tag that already
    # names an image this run published in an earlier attempt.
    audit_tag = f"stable-{run_number}-{sha_short}"
    audit_ref = f"docker://ghcr.io/{image_org}/{image_name}:{audit_tag}"
    refuse_moved_audit_tag(
        audit_tag=audit_tag,
        audit_ref=audit_ref,
        tags=tags,
        signed_digest=candidate_digest,
        creds=creds,
    )

    stable_ref = f"docker://ghcr.io/{image_org}/{image_name}:latest"

    # Fail closed before any tag moves: never move `latest` to an older
    # OpenZFS line than it runs now.
    refuse_older_zfs_line(
        candidate_zfs_version=zfs_version_label(candidate_ref, creds=creds) or "",
        latest_zfs_version=zfs_version_label(stable_ref, creds=creds),
        configured_line=require_env_or_default("DEFAULT_ZFS_MINOR_VERSION"),
    )

    # Publish the immutable audit tag before moving the user-facing `latest`
    # tag. `build.yml` cancels in-progress runs on a newer push, so if this job
    # is cancelled between the two copies, it is safer to have an audit record
    # with no `latest` move yet than a moved `latest` with no audit record.
    _copy_and_verify_digest(
        source_digest=candidate_digest, source_ref=candidate_ref, destination_ref=audit_ref, creds=creds
    )
    _copy_and_verify_digest(
        source_digest=candidate_digest, source_ref=candidate_ref, destination_ref=stable_ref, creds=creds
    )

    print(f"Resolved candidate source {candidate_by_tag} -> {candidate_ref}")
    print(f"Published audit tag {audit_ref}")
    print(f"Promoted candidate image {candidate_ref} -> stable {stable_ref}")


if __name__ == "__main__":
    main()
