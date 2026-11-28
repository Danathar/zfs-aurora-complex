"""
Script: ci_tools/zfs_release.py
What: Resolves the newest published OpenZFS release on one configured minor line.
Doing: Queries the OpenZFS GitHub releases API and picks the highest patch number
whose (major, minor) matches the requested line exactly.
Why: OpenZFS ships maintenance releases for several minor lines in one batch (for
example zfs-2.4.3, zfs-2.3.8, and zfs-2.2.10 have been published within seconds
of each other). Trusting API result order, or matching by string prefix across
lines, can select an older line's release that merely happened to publish
later -- silently downgrading ZFS. Filtering to the exact requested line before
comparing patch numbers makes that impossible.
Goal: Give both the scheduled-build gate and the akmods cache-reuse check one
trustworthy answer to "what is the newest release on this line right now".

It also reads the kernel range one exact release declares support for
(`Linux-Minimum` and `Linux-Maximum` in the release's `META` file), and
`select_zfs_version` uses that range to move to a newer OpenZFS line only when
the line `:latest` runs cannot build for the newest upstream kernel.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import urllib.request
from collections.abc import Callable

from ci_tools.common import CiToolError

OPENZFS_RELEASES_URL = "https://api.github.com/repos/openzfs/zfs/releases"
MINOR_VERSION_RE = re.compile(r"^(\d+)\.(\d+)$")
RELEASE_TAG_RE = re.compile(r"^zfs-(\d+)\.(\d+)\.(\d+)$")
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# The `<major>.<minor>` a kernel release such as `7.2.5-200.fc45.x86_64` starts with.
KERNEL_LINE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.|-|$)")
OPENZFS_META_URL = "https://api.github.com/repos/openzfs/zfs/contents/META?ref=zfs-{version}"
# `Linux-Maximum:       7.2` in the META file at a release tag. Only a plain
# `<major>.<minor>` counts; anything else is treated as missing.
LINUX_MAXIMUM_RE = re.compile(r"^Linux-Maximum:[ \t]*(\d+\.\d+)[ \t]*$", re.MULTILINE)
LINUX_MINIMUM_RE = re.compile(r"^Linux-Minimum:[ \t]*(\d+\.\d+)[ \t]*$", re.MULTILINE)
# The image label that records the exact OpenZFS release an image was built with.
ZFS_VERSION_LABEL = "org.zfs-aurora-complex.zfs-version"

# The API caps `per_page` at 100. Five pages covers OpenZFS's entire release
# history several times over, and bounds this to at most five requests.
RELEASES_PER_PAGE = 100
MAX_RELEASE_PAGES = 5


def fetch_openzfs_releases() -> list[dict]:
    """
    Fetch the OpenZFS releases list from the GitHub API.

    Paginates rather than reading only the API's default first page. One page
    is 30 releases, and OpenZFS publishes maintenance releases for several
    minor lines at once, so a line that is not the newest can have its most
    recent release pushed past a single page by newer releases on other lines.
    Reading one page would then either find nothing for that line or -- worse --
    silently settle for an older patch that happened to fall inside the window.

    Sends the GitHub token when one is available. Unauthenticated calls to
    api.github.com are limited to 60 per hour *per IP address*, and hosted
    runners share IPs, so an unauthenticated call here can fail for reasons
    that have nothing to do with this repository. Authenticated calls get a
    far higher per-repository limit. The token is optional: local runs without
    one still work, they just use the lower shared limit.
    """
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "zfs-aurora-complex",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    releases: list[dict] = []
    for page in range(1, MAX_RELEASE_PAGES + 1):
        url = f"{OPENZFS_RELEASES_URL}?per_page={RELEASES_PER_PAGE}&page={page}"
        request = urllib.request.Request(url, headers=headers)
        # `http.client.HTTPException` too: a connection that drops while the
        # body is read raises `IncompleteRead`, which is not an `OSError`.
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                page_items = json.loads(response.read())
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise CiToolError(f"Failed to fetch OpenZFS releases from {url}: {exc}") from exc

        if not isinstance(page_items, list):
            raise CiToolError(f"Unexpected OpenZFS releases payload from {url}")

        releases.extend(page_items)
        # A short page is the last page.
        if len(page_items) < RELEASES_PER_PAGE:
            break

    return releases


def resolve_latest_zfs_version(
    minor_version: str,
    *,
    releases_fetcher: Callable[[], list[dict]] = fetch_openzfs_releases,
) -> str:
    """
    Return the newest non-draft, non-prerelease patch version on one ZFS minor line.

    `minor_version` must be exactly `<major>.<minor>` (for example `2.4`). Every
    candidate release is required to match that (major, minor) pair before its
    patch number is even considered, so this can never return a version from a
    different line -- there is no cross-line comparison for a later publish
    timestamp to win.
    """
    minor_match = MINOR_VERSION_RE.match(minor_version)
    if not minor_match:
        raise CiToolError(f"Invalid ZFS minor version: {minor_version!r}")
    minor_key = (int(minor_match.group(1)), int(minor_match.group(2)))

    best_patch: int | None = None
    for release in releases_fetcher():
        if release.get("draft") or release.get("prerelease"):
            continue
        tag_match = RELEASE_TAG_RE.match(str(release.get("tag_name") or ""))
        if not tag_match:
            continue
        release_key = (int(tag_match.group(1)), int(tag_match.group(2)))
        if release_key != minor_key:
            continue
        patch = int(tag_match.group(3))
        if best_patch is None or patch > best_patch:
            best_patch = patch

    if best_patch is None:
        raise CiToolError(f"No published OpenZFS release found for minor line {minor_version}")

    return f"{minor_key[0]}.{minor_key[1]}.{best_patch}"


def zfs_line(version: str) -> tuple[int, int] | None:
    """Return `(major, minor)` of an exact `X.Y.Z` release, or None for anything else."""
    match = VERSION_RE.match(version)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def fetch_openzfs_meta(zfs_version: str) -> str:
    """
    Return the text of OpenZFS's `META` file at the `zfs-<zfs_version>` tag.

    Read through the GitHub contents API with the raw media type, so it shares
    the authenticated rate limit `fetch_openzfs_releases` uses rather than the
    per-IP limit raw.githubusercontent.com applies to shared runners.
    """
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    headers = {
        "Accept": "application/vnd.github.raw+json",
        "User-Agent": "zfs-aurora-complex",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = OPENZFS_META_URL.format(version=zfs_version)
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise CiToolError(f"Failed to fetch OpenZFS META from {url}: {exc}") from exc


def _meta_kernel_line(
    zfs_version: str, pattern: re.Pattern[str], field: str, meta_fetcher: Callable[[str], str]
) -> str:
    if not VERSION_RE.match(zfs_version):
        raise CiToolError(f"Invalid ZFS version: {zfs_version!r}")
    match = pattern.search(meta_fetcher(zfs_version))
    if not match:
        raise CiToolError(f"OpenZFS {zfs_version} META has no {field} line")
    return match.group(1)


def resolve_linux_maximum(
    zfs_version: str,
    *,
    meta_fetcher: Callable[[str], str] = fetch_openzfs_meta,
) -> str:
    """
    Return the newest kernel line (for example `7.2`) one OpenZFS release supports.

    `zfs_version` must be an exact `<major>.<minor>.<patch>` release. A missing
    or malformed `Linux-Maximum` line raises: an unknown limit must stop the
    run rather than be guessed.
    """
    return _meta_kernel_line(zfs_version, LINUX_MAXIMUM_RE, "Linux-Maximum", meta_fetcher)


def resolve_linux_minimum(
    zfs_version: str,
    *,
    meta_fetcher: Callable[[str], str] = fetch_openzfs_meta,
) -> str:
    """
    Return the oldest kernel line (for example `4.18`) one OpenZFS release supports.

    Raises on a missing or malformed `Linux-Minimum` line, as
    `resolve_linux_maximum` does.
    """
    return _meta_kernel_line(zfs_version, LINUX_MINIMUM_RE, "Linux-Minimum", meta_fetcher)


def _line_key(line: str) -> tuple[int, int]:
    major, minor = line.split(".")
    return int(major), int(minor)


def kernel_supported(
    zfs_version: str,
    kernel_release: str,
    *,
    meta_fetcher: Callable[[str], str] = fetch_openzfs_meta,
) -> bool:
    """
    True when `Linux-Minimum` <= the kernel's `<major>.<minor>` <= `Linux-Maximum`.

    A `META` that cannot be read or parsed raises. It is never read as either
    "supported" or "unsupported".
    """
    kernel_match = KERNEL_LINE_RE.match(kernel_release)
    if not kernel_match:
        raise CiToolError(f"Cannot read a kernel version from {kernel_release!r}")
    kernel = (int(kernel_match.group(1)), int(kernel_match.group(2)))
    meta = meta_fetcher(zfs_version)

    def same_meta(_version: str) -> str:
        return meta

    minimum = _line_key(resolve_linux_minimum(zfs_version, meta_fetcher=same_meta))
    maximum = _line_key(resolve_linux_maximum(zfs_version, meta_fetcher=same_meta))
    return minimum <= kernel <= maximum


def select_zfs_version(
    *,
    configured_line: str,
    latest_zfs_version: str,
    kernel_release: str,
    releases_fetcher: Callable[[], list[dict]] = fetch_openzfs_releases,
    meta_fetcher: Callable[[str], str] = fetch_openzfs_meta,
) -> str:
    """
    Return the OpenZFS release to build for `kernel_release`.

    `configured_line` is `DEFAULT_ZFS_MINOR_VERSION`, `latest_zfs_version` is
    the `zfs-version` label of this repository's `:latest` ("" when there is no
    `:latest` or no label), and `kernel_release` is the newest upstream base's
    kernel, never `:latest`'s own.

    - The floor is the newer of the configured line and `:latest`'s line, so
      this never selects an older line than `:latest` runs. A label that is not
      an exact `X.Y.Z` leaves the configured line as the floor.
    - If the newest release on the floor line supports the kernel, it wins.
    - Otherwise each newer line is tried, oldest first, using its newest
      release with a patch number of at least 1 (never an `x.y.0`). The first
      whose `META` range covers the kernel wins.
    - If none does, the floor line's newest release is returned unchanged, and
      the build fails at the akmods `configure` step, as it did before.
    """
    configured_match = MINOR_VERSION_RE.match(configured_line)
    if not configured_match:
        raise CiToolError(f"Invalid ZFS minor version: {configured_line!r}")
    floor = (int(configured_match.group(1)), int(configured_match.group(2)))
    latest_line = zfs_line(latest_zfs_version)
    if latest_line is None:
        if latest_zfs_version:
            print(
                f"Ignoring malformed :latest ZFS version label {latest_zfs_version!r}; "
                f"the floor is the configured line {configured_line}"
            )
    elif latest_line > floor:
        floor = latest_line

    releases = releases_fetcher()
    floor_version = resolve_latest_zfs_version(
        f"{floor[0]}.{floor[1]}", releases_fetcher=lambda: releases
    )
    if kernel_supported(floor_version, kernel_release, meta_fetcher=meta_fetcher):
        return floor_version

    newer: dict[tuple[int, int], int] = {}
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        tag_match = RELEASE_TAG_RE.match(str(release.get("tag_name") or ""))
        if not tag_match:
            continue
        line = (int(tag_match.group(1)), int(tag_match.group(2)))
        patch = int(tag_match.group(3))
        if line <= floor or patch < 1:
            continue
        if patch > newer.get(line, 0):
            newer[line] = patch

    for line in sorted(newer):
        candidate = f"{line[0]}.{line[1]}.{newer[line]}"
        if kernel_supported(candidate, kernel_release, meta_fetcher=meta_fetcher):
            print(
                f"OpenZFS {floor_version} does not support kernel {kernel_release}; "
                f"moving to {candidate}, the first newer line that does"
            )
            return candidate

    print(
        f"OpenZFS {floor_version} does not support kernel {kernel_release}, and no "
        "newer line's x.y.1 or later release does; keeping it, so the build waits"
    )
    return floor_version
