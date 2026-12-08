"""
Script: ci_tools/classify_akmods_failure.py
What: Classifies an akmods/build failure log into a small set of known failure kinds (`upstream-compat`, `zfs-metadata`, `transient-network`, `unknown`).
Doing: Reads a log file, scans a tight allowlist of patterns, writes classification to GitHub outputs and a sticky-issue payload.
Why: Lets the sticky-issue workflow open one issue per distinct upstream-compat outage and auto-close on green without hiding red builds.
Goal: Make persistent upstream failures informative without suppressing anything.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path

from ci_tools.common import optional_env, write_github_outputs

FAILURE_KIND_UPSTREAM_COMPAT = "upstream-compat"
FAILURE_KIND_TRANSIENT_NETWORK = "transient-network"
FAILURE_KIND_UNKNOWN = "unknown"
# `select_zfs_version` could not fetch or parse an OpenZFS release's `META` file, so it
# could not tell whether the kernel is supported. The preflight gate and the resolve
# step fail on this before any akmods build runs; it is its own kind so the sticky
# issue says what happened, and so the fetch error's own transport words (a DNS
# failure, for one) are not read as a mirror outage.
FAILURE_KIND_ZFS_METADATA = "zfs-metadata"


# Both values are read out of a build log this repository does not author: the
# combined output of the akmods fork's `just build` and of the OpenZFS release
# tarball's own `configure`, both resolved at run time. Whatever is captured is
# published twice -- into the sticky issue body `build_sticky_issue_payload`
# renders, and into the badge message `ci_tools/write_akmods_badge.py` commits
# to the `status` branch for shields.io to render in the README.
#
# So the capture is bounded to one line and to the characters a version string
# actually uses. `[^']+` was neither: a character class matches newlines, so a
# `ZFS_META_VERSION='` with no closing quote on its own line captured every
# intervening line up to the next quote anywhere later in the log, and markdown
# in those lines rendered as markdown in the issue.
#
# Real values are `2.4.4`, `2.4.0-rc1`, `6.19`. A value outside this shape now
# yields "" and takes the existing no-metadata path: the generic upstream-compat
# sentence in the summary, and "waiting: known upstream ZFS/kernel
# incompatibility" on the badge.
ZFS_META_VALUE = r"[0-9A-Za-z._+~-]{1,32}"
ZFS_META_VERSION_RE = re.compile(rf"ZFS_META_VERSION='({ZFS_META_VALUE})'")
ZFS_META_KVER_MAX_RE = re.compile(rf"ZFS_META_KVER_MAX='({ZFS_META_VALUE})'")
KERNEL_MAJOR_MINOR_RE = re.compile(r"^(\d+)\.(\d+)")
ZFS_MAX_KERNEL_MISMATCH_PATTERN = "OpenZFS max supported kernel is below resolved kernel"
# The akmods fork's build-kmod-zfs.sh prints these when an OpenZFS release does
# not verify against its pinned OpenZFS signing keys. gpg names the key that
# made the signature on its own line; only a hex key ID is captured.
OPENZFS_SIGNATURE_FAILED_RE = re.compile(
    r"(?:tarball|Checksum) signature verification FAILED", re.IGNORECASE
)
GPG_SIGNING_KEY_RE = re.compile(r"using [A-Za-z0-9]+ key ([0-9A-Fa-f]{16,40})\b")


# The two messages `ci_tools/zfs_release.py` raises for a `META` file it cannot read:
# `Failed to fetch OpenZFS META from <url>: <reason>` and
# `OpenZFS <version> META has no <field> line`. Whole lines, so the error text can be
# quoted. `releases` fetch errors are deliberately not here: they are not about `META`.
ZFS_META_ERROR_RE = re.compile(
    r"^.*(?:Failed to fetch OpenZFS META from\b|OpenZFS \S+ META has no \S+ line).*$",
    re.MULTILINE,
)
ZFS_META_ERROR_MAX_CHARS = 300
ZFS_METADATA_PATTERNS: tuple[re.Pattern[str], ...] = (ZFS_META_ERROR_RE,)


UPSTREAM_COMPAT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Kernel API drift: kmod source calls a symbol the current kernel no longer provides
    re.compile(r"implicit declaration of function", re.IGNORECASE),
    re.compile(r"unknown type name '?struct\b", re.IGNORECASE),
    re.compile(r"has no member named", re.IGNORECASE),
    re.compile(r"error: incompatible (?:pointer )?type", re.IGNORECASE),
    re.compile(r"conflicting types for", re.IGNORECASE),
    re.compile(r"passing argument \d+ of .* from incompatible pointer type", re.IGNORECASE),
    # Kbuild / akmods build surface
    re.compile(r"error: kernel [^\s]+ not configured", re.IGNORECASE),
    re.compile(r"Badly formed kernel version", re.IGNORECASE),
    re.compile(r"kmod-zfs-[^\s]*\.rpm.*not found", re.IGNORECASE),
    re.compile(r"Cached akmods do not cover the supported kernel", re.IGNORECASE),
    # Our own install helper fail-closed path
    re.compile(r"No kmod-zfs RPM found for the supported primary kernel", re.IGNORECASE),
    # ZFS configure-time rejection of the running kernel
    re.compile(r"configure: error: unsupported kernel version", re.IGNORECASE),
    re.compile(r"configure: error: \*{3} Please use a newer kernel", re.IGNORECASE),
    re.compile(r"Unsupported Linux [0-9]", re.IGNORECASE),
)

# Download mirrors or network services that were unreachable. These say nothing
# about kernel/ZFS compatibility, so they are only consulted when no
# upstream-compat pattern matched.
TRANSIENT_NETWORK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Curl error \((?:6|7|28|35|56)\)", re.IGNORECASE),
    re.compile(r"Could not resolve host", re.IGNORECASE),
    re.compile(r"Connection refused", re.IGNORECASE),
    re.compile(r"Temporary failure in name resolution", re.IGNORECASE),
    re.compile(r"Operation timed out after", re.IGNORECASE),
)


def kernel_major_minor(value: str) -> tuple[int, int] | None:
    """Return a comparable kernel major/minor tuple from values like `7.0.4`."""
    match = KERNEL_MAJOR_MINOR_RE.search(value)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def zfs_metadata_from_log(log_text: str) -> tuple[str, str]:
    """Extract OpenZFS version and declared max kernel from configure output."""
    version_match = ZFS_META_VERSION_RE.search(log_text)
    max_match = ZFS_META_KVER_MAX_RE.search(log_text)
    return (version_match.group(1) if version_match else "", max_match.group(1) if max_match else "")


def zfs_meta_error_from_log(log_text: str) -> str:
    """
    Return the first `META` error line in the log, safe to show in a code span.

    The line is bounded and has its backticks removed, because the log is built from a
    network error whose text this repository does not author.
    """
    match = ZFS_META_ERROR_RE.search(log_text)
    if not match:
        return ""
    line = " ".join(match.group().replace("`", "'").split())
    return line[:ZFS_META_ERROR_MAX_CHARS]


def zfs_max_kernel_is_below_resolved_kernel(log_text: str, kernel_release: str) -> bool:
    """Return true when OpenZFS metadata says the resolved kernel is too new."""
    _, max_kernel = zfs_metadata_from_log(log_text)
    resolved = kernel_major_minor(kernel_release)
    supported_max = kernel_major_minor(max_kernel)
    if resolved is None or supported_max is None:
        return False
    return resolved > supported_max


def build_failure_summary(*, failure_kind: str, kernel_release: str, log_text: str) -> str:
    """Build the human-readable reason shown in artifacts and job summaries."""
    # Ahead of every failure kind: the build stops at a failed signature check, so
    # other matches in the log, such as a mirror dnf failed over from, did not stop it.
    if OPENZFS_SIGNATURE_FAILED_RE.search(log_text):
        key_match = GPG_SIGNING_KEY_RE.search(log_text)
        key = f"key `{key_match.group(1).upper()}`" if key_match else "no key id"
        return (
            "The OpenZFS signature did not verify with a pinned OpenZFS signing key. "
            f"gpg reported {key}. Possible reasons: a corrupt or incomplete download, or a "
            "release signed with a new key. A new key needs the owner, and nothing in this "
            "pipeline adds one. The build fails closed and image promotion was skipped."
        )
    zfs_version, max_kernel = zfs_metadata_from_log(log_text)
    if (
        failure_kind == FAILURE_KIND_UPSTREAM_COMPAT
        and max_kernel
        and zfs_max_kernel_is_below_resolved_kernel(log_text, kernel_release)
    ):
        version = zfs_version or "the selected OpenZFS release"
        return (
            f"OpenZFS {version} supports Linux kernels up to {max_kernel}, "
            f"but the resolved base image uses {kernel_release}. "
            "The build is intentionally failing closed and image promotion was skipped."
        )
    if failure_kind == FAILURE_KIND_ZFS_METADATA:
        error = zfs_meta_error_from_log(log_text)
        return (
            "Choosing the OpenZFS release failed because an OpenZFS `META` file could not "
            f"be fetched or read: `{error}`. Without it the run cannot tell whether the "
            "kernel is supported, and it does not guess either way. The build fails closed "
            "and image promotion was skipped. The next run tries again."
        )
    if failure_kind == FAILURE_KIND_UPSTREAM_COMPAT:
        return (
            "The akmods build failed with a known upstream ZFS/kernel compatibility pattern. "
            "The build is intentionally failing closed and image promotion was skipped."
        )
    if failure_kind == FAILURE_KIND_TRANSIENT_NETWORK:
        return (
            "The akmods build failed and the log shows a download mirror or network service "
            "was unreachable. No known kernel/ZFS compatibility pattern matched, so this is "
            "most likely an outage, not a kernel/ZFS compatibility problem. Re-run "
            "`build.yml` or wait for the next scheduled run; if it fails the same way again, "
            "read the log, because a mirror that failed over can leave these lines behind a "
            "different error. Image promotion was skipped."
        )
    return "The akmods build failed, but no known compatibility pattern matched the log."


def classify_log_text(log_text: str, *, kernel_release: str = "") -> tuple[str, list[str]]:
    """
    Classify a failure log body.

    Returns:
    - failure_kind: one of the FAILURE_KIND_* constants
    - matched_patterns: every pattern of the winning kind whose regex found at
      least one match in the log body, preserving declaration order. Upstream-compat
      patterns (and the ZFS max-kernel mismatch) take precedence; the
      `TRANSIENT_NETWORK_PATTERNS` are consulted only when none of them matched.
    """
    if not log_text:
        return FAILURE_KIND_UNKNOWN, []

    matched: list[str] = []
    for pattern in UPSTREAM_COMPAT_PATTERNS:
        if pattern.search(log_text):
            matched.append(pattern.pattern)

    if zfs_max_kernel_is_below_resolved_kernel(log_text, kernel_release):
        matched.append(ZFS_MAX_KERNEL_MISMATCH_PATTERN)

    if matched:
        return FAILURE_KIND_UPSTREAM_COMPAT, matched

    # Before the network patterns: a failed `META` fetch carries the transport's own
    # words, such as "Temporary failure in name resolution".
    metadata_matched = [
        pattern.pattern for pattern in ZFS_METADATA_PATTERNS if pattern.search(log_text)
    ]
    if metadata_matched:
        return FAILURE_KIND_ZFS_METADATA, metadata_matched

    network_matched = [
        pattern.pattern for pattern in TRANSIENT_NETWORK_PATTERNS if pattern.search(log_text)
    ]
    if network_matched:
        return FAILURE_KIND_TRANSIENT_NETWORK, network_matched
    return FAILURE_KIND_UNKNOWN, []


def build_sticky_issue_payload(
    *,
    failure_kind: str,
    kernel_release: str,
    akmods_upstream_ref: str,
    fedora_version: str,
    run_id: str,
    run_url: str,
    matched_patterns: Iterable[str],
    summary: str = "",
    zfs_version: str = "",
    max_kernel: str = "",
) -> dict:
    """
    Build the sticky-issue payload the visibility workflow uploads as an artifact.

    Key fields:
    - `key`: identifies the distinct failure so one issue tracks one outage
      (kernel + akmods ref; kernel + OpenZFS version for upstream-compat when known)
    - `title`: human-readable title the sticky-issue workflow uses verbatim
    - `body`: pre-rendered markdown body
    - `zfs_version`/`max_kernel`: structured OpenZFS metadata (when known) so
      downstream consumers like the status badge don't need to re-parse `summary`
    """
    safe_ref = (akmods_upstream_ref or "unknown-ref")[:12]
    key = f"{failure_kind}:{kernel_release or 'unknown-kernel'}:{safe_ref}"
    if failure_kind == FAILURE_KIND_UPSTREAM_COMPAT and zfs_version:
        # The akmods ref does not change why this OpenZFS release cannot build
        # for this kernel, so key on the release to avoid a duplicate issue per
        # upstream commit.
        key = f"{failure_kind}:{kernel_release or 'unknown-kernel'}:zfs-{zfs_version}"
    if failure_kind == FAILURE_KIND_UPSTREAM_COMPAT:
        title = f"Upstream ZFS/kernel incompatibility: {kernel_release} + akmods@{safe_ref}"
    elif failure_kind == FAILURE_KIND_ZFS_METADATA:
        # No kernel or akmods ref exists yet where this fails, so neither is in the title.
        title = "OpenZFS release metadata could not be read"
    elif failure_kind == FAILURE_KIND_TRANSIENT_NETWORK:
        title = f"Transient network failure in akmods build: {kernel_release} + akmods@{safe_ref}"
    else:
        title = f"Unclassified akmods build failure: {kernel_release} + akmods@{safe_ref}"

    matched_list = "\n".join(f"- `{pat}`" for pat in matched_patterns) or "- (none)"
    summary_section = f"**Summary:** {summary}\n\n" if summary else ""
    # The run stopped before it resolved a kernel, an akmods ref or a Fedora version,
    # so there is nothing to show for them.
    inputs_section = (
        ""
        if failure_kind == FAILURE_KIND_ZFS_METADATA
        else (
            f"**Primary kernel:** `{kernel_release}`\n"
            f"**Akmods upstream ref:** `{akmods_upstream_ref}`\n"
            f"**Fedora version:** `{fedora_version}`\n\n"
        )
    )
    body = (
        f"**Failure kind:** `{failure_kind}`\n\n"
        f"{summary_section}"
        f"{inputs_section}"
        f"**Matched patterns:**\n{matched_list}\n\n"
        f"**Failing run:** [{run_id}]({run_url})\n\n"
        "This issue was opened automatically by the visibility workflow. "
        "It will auto-close on the next green `build.yml` run."
    )

    return {
        "key": key,
        "title": title,
        "body": body,
        "failure_kind": failure_kind,
        "kernel_release": kernel_release,
        "akmods_upstream_ref": akmods_upstream_ref,
        "fedora_version": fedora_version,
        "run_id": run_id,
        "run_url": run_url,
        "summary": summary,
        "zfs_version": zfs_version,
        "max_kernel": max_kernel,
    }


def build_step_summary_markdown(payload: dict) -> str:
    """Render a short GitHub Actions step summary for the failed akmods build."""
    if payload["failure_kind"] == FAILURE_KIND_ZFS_METADATA:
        # The run stopped before it resolved a kernel, a Fedora version or an akmods ref.
        lines = [
            "## OpenZFS release selection failure",
            "",
            f"- Failure kind: `{payload['failure_kind']}`",
        ]
    else:
        lines = [
            "## Akmods build failure",
            "",
            f"- Failure kind: `{payload['failure_kind']}`",
            f"- Primary kernel: `{payload['kernel_release']}`",
            f"- Fedora version: `{payload['fedora_version']}`",
            f"- Akmods upstream ref: `{payload['akmods_upstream_ref']}`",
        ]
    if payload.get("summary"):
        lines.extend(["", payload["summary"]])
    if payload.get("run_url"):
        lines.extend(["", f"Failing run: {payload['run_url']}"])
    return "\n".join(lines) + "\n"


def write_step_summary(payload: dict) -> None:
    """Append the akmods failure explanation to GitHub's job summary when available."""
    summary_path = optional_env("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with Path(summary_path).open("a", encoding="utf-8") as summary_file:
        summary_file.write(build_step_summary_markdown(payload))


def main() -> None:
    log_path = optional_env("AKMODS_FAILURE_LOG")
    kernel_release = optional_env("KERNEL_RELEASE")
    akmods_upstream_ref = optional_env("AKMODS_UPSTREAM_REF")
    fedora_version = optional_env("FEDORA_VERSION")
    run_id = optional_env("GITHUB_RUN_ID")
    server_url = optional_env("GITHUB_SERVER_URL", "https://github.com")
    repository = optional_env("GITHUB_REPOSITORY")
    run_url = f"{server_url}/{repository}/actions/runs/{run_id}" if repository and run_id else ""
    payload_out = optional_env("AKMODS_FAILURE_PAYLOAD_PATH") or "artifacts/akmods-failure.json"

    log_text = ""
    if log_path and Path(log_path).exists():
        log_text = Path(log_path).read_text(encoding="utf-8", errors="replace")

    failure_kind, matched_patterns = classify_log_text(log_text, kernel_release=kernel_release)

    # A caller that reads a log which is not an akmods build log names the one kind it
    # reports. Any other failure there already fails the run loudly and has never had a
    # sticky issue, so it gets none here either.
    only_kind = optional_env("AKMODS_FAILURE_ONLY_KIND")
    if only_kind and failure_kind != only_kind:
        print(f"Failure is {failure_kind}, not {only_kind}; no failure payload written.")
        return

    summary = build_failure_summary(
        failure_kind=failure_kind,
        kernel_release=kernel_release,
        log_text=log_text,
    )
    zfs_version, max_kernel = zfs_metadata_from_log(log_text)

    payload = build_sticky_issue_payload(
        failure_kind=failure_kind,
        kernel_release=kernel_release,
        akmods_upstream_ref=akmods_upstream_ref,
        fedora_version=fedora_version,
        run_id=run_id,
        run_url=run_url,
        matched_patterns=matched_patterns,
        summary=summary,
        zfs_version=zfs_version,
        max_kernel=max_kernel,
    )

    out_path = Path(payload_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    write_step_summary(payload)

    if os.environ.get("GITHUB_OUTPUT"):
        write_github_outputs(
            {
                "failure_kind": failure_kind,
                "sticky_key": payload["key"],
                "payload_path": str(out_path),
            }
        )

    print(f"Classified akmods failure as {failure_kind}. Payload written to {out_path}.")


if __name__ == "__main__":
    main()
