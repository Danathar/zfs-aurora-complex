"""
Script: ci_tools/resolve_build_inputs.py
What: Resolves and validates input references for one `main` workflow run.
Doing: Uses lock file or defaults, resolves digests/tags, and writes outputs.
Why: Keeps all jobs in the run on the same inputs.
Goal: Provide trusted base/build/kernel values for downstream steps.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ci_tools.common import (
    REGISTRY_RETRY_ATTEMPTS,
    REGISTRY_TRANSFER_TIMEOUT,
    REPO_ROOT,
    CiToolError,
    cosign_verify,
    extract_fedora_version,
    git_ls_remote_resolve,
    load_repo_defaults,
    normalize_owner,
    optional_env,
    registry_creds_from_env,
    require_env,
    require_env_or_default,
    run_cmd,
    run_cmd_with_retries,
    skopeo_inspect_digest,
    skopeo_inspect_json,
    skopeo_inspect_json_optional,
    sort_kernel_releases,
    write_github_outputs,
)
from ci_tools.zfs_release import ZFS_VERSION_LABEL, select_zfs_version, zfs_line

# The key Universal Blue signs its images with, copied from
# https://github.com/ublue-os/aurora/blob/main/cosign.pub. If they rotate it, or
# DEFAULT_BASE_IMAGE moves to another publisher, this file has to change too.
BASE_IMAGE_PUBLIC_KEY = REPO_ROOT / "ci" / "ublue-os-cosign.pub"

TAG_FROM_REF_RE = re.compile(r"^[^@]+:([^/:@]+)$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DATE_STAMPED_TAG_RE = re.compile(r"-[0-9]{8}(\.[0-9]+)?$")
PLAIN_VERSION_LABEL_RE = re.compile(r"^(?P<fedora>[0-9]+)\.(?P<stamp>[0-9]{8}(?:\.[0-9]+)?)$")
PREFIXED_VERSION_LABEL_RE = re.compile(
    r"^(?P<prefix>[^-]+)-(?P<fedora>[0-9]+)\.(?P<stamp>[0-9]{8}(?:\.[0-9]+)?)$"
)


@dataclass(frozen=True)
class ResolvedBuildInputs:
    """
    Resolved values that downstream workflow jobs need for one build run.

    We keep this as a dataclass so multiple commands can share the same resolved
    values without each command re-implementing the environment and registry
    lookup flow.

    Important policy note:
    - `detected_kernel_releases` records every detected kernel directory in the base image
    - `kernel_release` is the supported primary kernel this repo builds and validates against
    - `zfs_version` is the exact release `select_zfs_version` picked (for example `2.4.3`),
      and `zfs_minor_version` is that release's line (for example `2.4`). That is the
      configured line unless `:latest` already runs a newer one or only a newer line
      supports the base image's kernel. The cache-reuse check and the scheduled-build gate
      compare on `zfs_version`, not the line, so a new OpenZFS patch on an unchanged line
      still forces a rebuild instead of being masked by a cache that only matches the line.
    - `latest_zfs_minor_version` is the line `:latest` ran before this build, or "" when
      there is no `:latest` or its label is unusable. The failure-triage workflow compares
      it with `zfs_minor_version` to say when a promoted build moved to a newer line.
    - `zfs_version_locked` is true only when a lock file replay pinned `zfs_version`, so
      the version came from the lock and not from `select_zfs_version`. A replay whose
      lock names no version selects it live, and this stays false.
    """

    version: str
    kernel_release: str
    detected_kernel_releases: tuple[str, ...]
    base_image_ref: str
    base_image_name: str
    base_image_tag: str
    base_image_pinned: str
    base_image_digest: str
    build_container_ref: str
    build_container_pinned: str
    build_container_digest: str
    zfs_minor_version: str
    zfs_version: str
    akmods_upstream_ref: str
    use_input_lock: bool
    lock_file_path: str
    latest_zfs_minor_version: str = ""
    zfs_version_locked: bool = False


@dataclass(frozen=True)
class ConfiguredBuildInputs:
    """Top-level workflow inputs resolved before any registry lookups."""

    use_input_lock: bool
    lock_file_path: str
    build_container_ref: str
    base_image_ref: str
    zfs_minor_version: str
    # Empty unless a lock file pinned an exact patch version. Replay mode must
    # not re-resolve this from the live OpenZFS release list, or the "replay"
    # would build a different ZFS version than the run it claims to reproduce.
    locked_zfs_version: str
    akmods_upstream_ref: str


@dataclass(frozen=True)
class BuildInputResolution:
    """
    Full resolution result, including debug-only metadata used in logs.

    `label_kernel_release` and `candidate_tags` help explain why a particular
    immutable base tag was selected, but only `inputs` needs to travel to later
    workflow steps.
    """

    inputs: ResolvedBuildInputs
    label_kernel_release: str
    candidate_tags: tuple[str, ...]


def extract_source_tag(image_ref: str) -> str:
    """Return the tag from an image ref like `name:tag`, or empty string."""
    match = TAG_FROM_REF_RE.match(image_ref)
    return match.group(1) if match else ""


def _resolve_akmods_ref_value(value: str, repo_url: str) -> str:
    if GIT_SHA_RE.match(value):
        return value
    if not repo_url:
        raise CiToolError("AKMODS_UPSTREAM_REPO is required to resolve non-SHA AKMODS_UPSTREAM_REF")
    return git_ls_remote_resolve(repo_url, value)


def choose_base_image_tag(
    *,
    source_tag: str,
    version_label: str,
    fedora_version: str,
    expected_digest: str,
    digest_lookup: Callable[[str], str],
) -> tuple[str, list[str]]:
    """
    Pick a stable base tag for this run.

    Rules:
    - If the source tag is already date-stamped, keep it.
    - Otherwise derive candidate tags from version label and choose the one
      that resolves to the expected digest.
    """
    # If we already got a date-stamped tag, treat it as stable for this run,
    # but still confirm it resolves to the expected digest so a moved tag
    # cannot slip through the early-return.
    if source_tag and DATE_STAMPED_TAG_RE.search(source_tag):
        if digest_lookup(source_tag) != expected_digest:
            raise CiToolError(
                f"Date-stamped source tag {source_tag} no longer resolves to digest "
                f"{expected_digest}"
            )
        return source_tag, [source_tag]

    candidate_tags: list[str] = []

    def append_candidate(tag: str) -> None:
        if tag and tag not in candidate_tags:
            candidate_tags.append(tag)

    prefixed_match = PREFIXED_VERSION_LABEL_RE.match(version_label)
    plain_match = PLAIN_VERSION_LABEL_RE.match(version_label)

    if prefixed_match:
        version_suffix = prefixed_match.group("stamp")
        label_prefix = prefixed_match.group("prefix")
        label_fedora_version = prefixed_match.group("fedora")
        normalized_suffix = version_suffix.split(".", 1)[0]
        append_candidate(version_label)
        append_candidate(f"{source_tag or label_prefix}-{version_suffix}")
        append_candidate(f"{fedora_version}-{version_suffix}")
        append_candidate(f"{fedora_version}-{label_fedora_version}.{version_suffix}")
        if normalized_suffix != version_suffix:
            append_candidate(f"{source_tag or label_prefix}-{label_fedora_version}.{normalized_suffix}")
            append_candidate(f"{source_tag or label_prefix}-{normalized_suffix}")
            append_candidate(f"{fedora_version}-{label_fedora_version}.{normalized_suffix}")
            append_candidate(f"{fedora_version}-{normalized_suffix}")
            append_candidate(f"{label_fedora_version}.{normalized_suffix}")
    elif plain_match:
        # Example label: 43.20260227.1
        # We only need the suffix part (20260227.1) to build candidate tags.
        version_suffix = plain_match.group("stamp")
        # ublue images commonly publish a tag equal to this label verbatim.
        append_candidate(version_label)
        append_candidate(f"{source_tag}-{version_suffix}" if source_tag else "")
        append_candidate(f"latest-{version_suffix}")
        append_candidate(f"{fedora_version}-{version_suffix}")
    else:
        raise CiToolError(
            "Failed to derive immutable base tag from "
            f"org.opencontainers.image.version={version_label}"
        )

    # Try each candidate tag and keep the first one that resolves to the same digest.
    # Digest match is the key safety check: tag text can move, digest does not.
    for candidate_tag in candidate_tags:
        candidate_digest = digest_lookup(candidate_tag)
        if candidate_digest == expected_digest:
            return candidate_tag, candidate_tags

    raise CiToolError(
        f"Failed to map digest {expected_digest} to an immutable tag. "
        f"Tried candidate tags: {' '.join(candidate_tags)}"
    )


def _load_lock_file(lock_file_path: str) -> dict:
    # Lock file is a plain JSON object saved from a previous run.
    lock_path = Path(lock_file_path)
    if not lock_path.exists():
        raise CiToolError(f"Replay lock file not found: {lock_file_path}")
    with lock_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def detect_base_image_kernel_releases(image_ref: str) -> list[str]:
    """
    Inspect the base image filesystem and return every installed kernel release.

    We intentionally inspect `/lib/modules` from a real container view instead
    of trusting a single metadata label, because installonly kernel packages
    can leave more than one kernel in the final merged root filesystem.

    The image is pulled explicitly first. `podman run` would pull it implicitly,
    but that implicit pull was the only registry transfer here with nothing
    retrying it and no ceiling on it: `skopeo copy` passes `--retry-times`, and
    `podman pull` takes `--retry`, while `podman run` exposes no such flag. This
    is the first registry read of the build, so one truncated blob from the
    registry's CDN ends the whole run before a single akmod is compiled (the
    sister project lost a run that way). Both belts are worn: the `--retry`
    podman applies inside one invocation, and `run_cmd_with_retries` around the
    invocation itself. Each wrapper attempt gets one-third of the transfer
    timeout, so exhausting all three takes about one transfer timeout in total,
    not three; the job's own `timeout-minutes` still bounds the whole step.
    """
    run_cmd_with_retries(
        [
            "podman",
            "pull",
            "--retry",
            str(REGISTRY_RETRY_ATTEMPTS),
            image_ref,
        ],
        capture_output=False,
        timeout=REGISTRY_TRANSFER_TIMEOUT / REGISTRY_RETRY_ATTEMPTS,
    )
    # Now a local image; `podman run` transfers nothing and keeps its unbounded
    # runtime, which is a `find` over /lib/modules.
    output = run_cmd(
        [
            "podman",
            "run",
            "--rm",
            "--entrypoint",
            "/bin/sh",
            image_ref,
            "-lc",
            "find /lib/modules -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'",
        ]
    )
    detected_kernel_releases = sort_kernel_releases(output.splitlines())
    if not detected_kernel_releases:
        raise CiToolError(f"No installed kernel directories found in {image_ref}")
    return detected_kernel_releases


def write_resolved_build_outputs(inputs: ResolvedBuildInputs) -> None:
    """
    Export resolved build values to GitHub step outputs.

    Keeping this in one helper ensures every workflow path writes the same
    output names, which keeps downstream jobs honest across main, branch, and
    PR validation.
    """

    write_github_outputs(
        {
            "version": inputs.version,
            "kernel_release": inputs.kernel_release,
            "detected_kernel_releases": " ".join(inputs.detected_kernel_releases),
            "base_image_ref": inputs.base_image_ref,
            "base_image_name": inputs.base_image_name,
            "base_image_tag": inputs.base_image_tag,
            "base_image_pinned": inputs.base_image_pinned,
            "base_image_digest": inputs.base_image_digest,
            "build_container_ref": inputs.build_container_ref,
            "build_container_pinned": inputs.build_container_pinned,
            "build_container_digest": inputs.build_container_digest,
            "zfs_minor_version": inputs.zfs_minor_version,
            "zfs_version": inputs.zfs_version,
            "akmods_upstream_ref": inputs.akmods_upstream_ref,
            "use_input_lock": "true" if inputs.use_input_lock else "false",
            "lock_file_path": inputs.lock_file_path,
            "latest_zfs_minor_version": inputs.latest_zfs_minor_version,
            "zfs_version_locked": "true" if inputs.zfs_version_locked else "false",
        }
    )


def _resolve_default_akmods_ref() -> str:
    """
    Pick the akmods source commit using a cascade that prefers explicit overrides.

    Order:
    1. `DEFAULT_AKMODS_REF` env (process-level override)
    2. `AKMODS_UPSTREAM_REF` env (explicit pin from caller)
    3. `AKMODS_UPSTREAM_REF` in `ci/defaults.json` (non-empty → explicit pin)
    4. `AKMODS_UPSTREAM_TRACK` (env or defaults) resolved via `git ls-remote` against `AKMODS_UPSTREAM_REPO`

    The point of (4) is self-healing: when no explicit pin is set, the build floats
    to whatever commit the tracking ref currently points at, so a red build caused
    by a transient upstream mismatch clears itself once upstream catches up.
    """
    defaults = load_repo_defaults()
    repo_url = optional_env("AKMODS_UPSTREAM_REPO") or defaults.get("AKMODS_UPSTREAM_REPO", "").strip()
    explicit = optional_env("DEFAULT_AKMODS_REF") or optional_env("AKMODS_UPSTREAM_REF")
    if explicit:
        return _resolve_akmods_ref_value(explicit, repo_url)

    pinned = defaults.get("AKMODS_UPSTREAM_REF", "").strip()
    if pinned:
        return _resolve_akmods_ref_value(pinned, repo_url)

    track = optional_env("AKMODS_UPSTREAM_TRACK") or defaults.get("AKMODS_UPSTREAM_TRACK", "").strip()
    if not track:
        raise CiToolError(
            "No akmods source commit is configured. Set AKMODS_UPSTREAM_REF (env or "
            "ci/defaults.json) or AKMODS_UPSTREAM_TRACK for floating resolution."
        )

    if not repo_url:
        raise CiToolError("AKMODS_UPSTREAM_REPO is required to resolve AKMODS_UPSTREAM_TRACK")

    return git_ls_remote_resolve(repo_url, track)


def resolve_configured_inputs() -> ConfiguredBuildInputs:
    """Resolve top-level workflow inputs before any registry lookups happen."""

    use_input_lock = optional_env("USE_INPUT_LOCK", "false").lower() == "true"
    lock_file_path = require_env("LOCK_FILE")
    build_container_ref = require_env("BUILD_CONTAINER_REF")
    default_akmods_ref = _resolve_default_akmods_ref()

    if use_input_lock:
        lock_data = _load_lock_file(lock_file_path)
        base_image_ref = str(lock_data.get("base_image") or "")
        lock_build_container_ref = str(lock_data.get("build_container") or "")
        zfs_minor_version = str(lock_data.get("zfs_minor_version") or "")
        locked_zfs_version = str(lock_data.get("zfs_version") or "")
        akmods_upstream_ref = str(lock_data.get("akmods_upstream_ref") or "")

        if not base_image_ref:
            raise CiToolError("Lock file missing required field: base_image")
        if "REPLACE_ME" in base_image_ref:
            raise CiToolError("Lock file base_image still contains placeholder value")
        if lock_build_container_ref and "REPLACE_ME" in lock_build_container_ref:
            raise CiToolError("Lock file build_container still contains placeholder value")
        if lock_build_container_ref and build_container_ref != lock_build_container_ref:
            raise CiToolError(
                "Replay mismatch: build container "
                f"({build_container_ref}) does not match lock file "
                f"({lock_build_container_ref}). The build container is no longer "
                "settable per run -- the workflow_dispatch override was removed "
                "because it selected the image for a privileged job. To replay "
                "this lock file, set DEFAULT_BUILD_CONTAINER_IMAGE in "
                f"ci/defaults.json to {lock_build_container_ref} (and the matching "
                "literal in each workflow's `container:` block) via a reviewed pull "
                "request, or update the lock file to the current build container."
            )

        if not zfs_minor_version:
            zfs_minor_version = require_env_or_default("DEFAULT_ZFS_MINOR_VERSION")
        if not akmods_upstream_ref:
            akmods_upstream_ref = default_akmods_ref
    else:
        base_image_ref = require_env_or_default("DEFAULT_BASE_IMAGE")
        zfs_minor_version = require_env_or_default("DEFAULT_ZFS_MINOR_VERSION")
        locked_zfs_version = ""
        akmods_upstream_ref = default_akmods_ref

    return ConfiguredBuildInputs(
        use_input_lock=use_input_lock,
        lock_file_path=lock_file_path,
        build_container_ref=build_container_ref,
        base_image_ref=base_image_ref,
        zfs_minor_version=zfs_minor_version,
        locked_zfs_version=locked_zfs_version,
        akmods_upstream_ref=akmods_upstream_ref,
    )


def read_latest_zfs_version_label() -> str:
    """
    Return the `zfs-version` label of this repository's `:latest`, or "".

    "" means there is no `:latest` yet, or it carries no label. Any other
    registry failure raises: an unknown floor must not be read as "no floor".
    """
    image_org = normalize_owner(require_env("GITHUB_REPOSITORY_OWNER"))
    image_name = require_env_or_default("IMAGE_NAME")
    latest_ref = f"docker://ghcr.io/{image_org}/{image_name}:latest"
    inspect_json = skopeo_inspect_json_optional(latest_ref, creds=registry_creds_from_env())
    if inspect_json is None:
        return ""
    return str((inspect_json.get("Labels") or {}).get(ZFS_VERSION_LABEL) or "")


def resolve_build_inputs() -> BuildInputResolution:
    """
    Resolve one complete set of build inputs from env and registry state.

    This is the core logic behind the main workflow and the non-main validation
    workflows. Sharing it here means every path pins the same base image, build
    container, Fedora version, and supported primary kernel.
    """

    configured = resolve_configured_inputs()
    use_input_lock = configured.use_input_lock
    lock_file_path = configured.lock_file_path
    build_container_ref = configured.build_container_ref
    base_image_ref = configured.base_image_ref
    zfs_minor_version = configured.zfs_minor_version
    akmods_upstream_ref = configured.akmods_upstream_ref

    # Read base image metadata from registry.
    # Labels carry kernel information and stream version information.
    base_inspect_json = skopeo_inspect_json(f"docker://{base_image_ref}")
    base_image_name = str(base_inspect_json.get("Name") or "")
    base_image_digest = str(base_inspect_json.get("Digest") or "")
    labels = base_inspect_json.get("Labels") or {}
    label_kernel_release = str(labels.get("ostree.linux") or "")
    base_image_version_label = str(labels.get("org.opencontainers.image.version") or "")

    if not base_image_name or not base_image_digest:
        raise CiToolError(f"Failed to resolve base image digest for {base_image_ref}")
    if not label_kernel_release:
        raise CiToolError(f"Failed to read ostree.linux label from {base_image_ref}")

    latest_zfs_version = read_latest_zfs_version_label()
    latest_line = zfs_line(latest_zfs_version)
    latest_zfs_minor_version = f"{latest_line[0]}.{latest_line[1]}" if latest_line else ""
    # A lock file replay must reuse the exact patch version the locked run
    # built. Re-resolving it live would make replay non-reproducible: the cache
    # check requires an exact match, so a replay of an older run would reject
    # the cache, rebuild, and ship a newer ZFS than the run being reproduced.
    # Promotion still refuses a replay whose line is older than `:latest`'s.
    zfs_version = configured.locked_zfs_version
    if not zfs_version:
        zfs_version = select_zfs_version(
            configured_line=zfs_minor_version,
            latest_zfs_version=latest_zfs_version,
            kernel_release=label_kernel_release,
        )
    selected_line = zfs_line(zfs_version)
    if selected_line is not None:
        # The line follows the version actually built, for a replay as well as a
        # fresh selection, so a lock whose two fields disagree cannot mislabel it.
        zfs_minor_version = f"{selected_line[0]}.{selected_line[1]}"

    base_image_pinned = f"{base_image_name}@{base_image_digest}"
    # The digest keeps every job on the same bytes but does not say who published
    # them. Check that before the next line runs the image, which in build.yml
    # happens inside a privileged job. A failure stops the build.
    cosign_verify(base_image_pinned, key_path=str(BASE_IMAGE_PUBLIC_KEY))
    detected_kernel_releases = detect_base_image_kernel_releases(base_image_pinned)
    kernel_release = detected_kernel_releases[-1]
    fedora_version = extract_fedora_version(kernel_release)
    source_tag = extract_source_tag(base_image_ref)
    if not source_tag:
        # A digest-pinned ref, which is what a lock-file replay carries, names no
        # stream, and the version label of an Aurora `stable` build does not
        # either. Take the stream from the configured base image. The digest
        # comparison still decides: a base from another stream matches no tag
        # and the run stops.
        source_tag = extract_source_tag(require_env_or_default("DEFAULT_BASE_IMAGE"))

    # Helper function:
    # input tag -> lookup digest in registry.
    # Return empty string when lookup fails so tag selection can continue.
    def lookup_digest(candidate_tag: str) -> str:
        candidate_ref = f"docker://{base_image_name}:{candidate_tag}"
        try:
            return skopeo_inspect_digest(candidate_ref)
        except CiToolError:
            return ""

    base_image_tag, candidate_tags = choose_base_image_tag(
        source_tag=source_tag,
        version_label=base_image_version_label,
        fedora_version=fedora_version,
        expected_digest=base_image_digest,
        digest_lookup=lookup_digest,
    )

    build_container_inspect = skopeo_inspect_json(f"docker://{build_container_ref}")
    build_container_name = str(build_container_inspect.get("Name") or "")
    build_container_digest = str(build_container_inspect.get("Digest") or "")

    if not build_container_name or not build_container_digest:
        raise CiToolError(f"Failed to resolve build container digest for {build_container_ref}")

    build_container_pinned = f"{build_container_name}@{build_container_digest}"

    return BuildInputResolution(
        inputs=ResolvedBuildInputs(
            version=fedora_version,
            kernel_release=kernel_release,
            detected_kernel_releases=tuple(detected_kernel_releases),
            base_image_ref=base_image_ref,
            base_image_name=base_image_name,
            base_image_tag=base_image_tag,
            base_image_pinned=base_image_pinned,
            base_image_digest=base_image_digest,
            build_container_ref=build_container_ref,
            build_container_pinned=build_container_pinned,
            build_container_digest=build_container_digest,
            zfs_minor_version=zfs_minor_version,
            zfs_version=zfs_version,
            akmods_upstream_ref=akmods_upstream_ref,
            use_input_lock=use_input_lock,
            lock_file_path=lock_file_path,
            latest_zfs_minor_version=latest_zfs_minor_version,
            zfs_version_locked=bool(configured.locked_zfs_version),
        ),
        label_kernel_release=label_kernel_release,
        candidate_tags=tuple(candidate_tags),
    )


def main() -> None:
    resolution = resolve_build_inputs()
    inputs = resolution.inputs

    # Export resolved values for downstream workflow steps.
    write_resolved_build_outputs(inputs)

    print(f"Resolved base image: {inputs.base_image_pinned}")
    print(f"Resolved base image tag: {inputs.base_image_name}:{inputs.base_image_tag}")
    print(f"Resolved build container: {inputs.build_container_pinned}")
    if resolution.label_kernel_release != inputs.kernel_release:
        print(
            "Base image label/kernel directory mismatch: "
            f"label={resolution.label_kernel_release} newest_dir={inputs.kernel_release}"
        )
    print(f"Supported primary kernel release: {inputs.kernel_release}")
    print(
        "Detected kernel releases in base image: "
        f"{' '.join(inputs.detected_kernel_releases)}"
    )
    print(f"Fedora version: {inputs.version}")
    print(f"ZFS minor version: {inputs.zfs_minor_version}")
    print(
        "ZFS minor version of :latest before this build: "
        f"{inputs.latest_zfs_minor_version or 'unknown'}"
    )
    print(f"Resolved ZFS version: {inputs.zfs_version}")

    # Helpful for debugging: shows exactly which tags were considered.
    if resolution.candidate_tags:
        print(f"Base-tag candidates checked: {' '.join(resolution.candidate_tags)}")


if __name__ == "__main__":
    main()
