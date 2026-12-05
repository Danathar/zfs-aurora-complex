"""
Script: tests/test_zfs_release.py
What: Tests for the OpenZFS minor-line release resolver.
Doing: Feeds synthetic release lists (including a same-batch, multi-line
scenario recreated from the real OpenZFS release feed) and checks which
version is selected. Also covers the fetcher's pagination and authentication
without making a live API call.
Why: A resolver that picks the wrong line can silently downgrade ZFS on pools
that have already activated newer on-disk feature flags.
Goal: Guarantee the resolver never returns a version from a different minor
line than the one requested, regardless of publish order.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.request import Request

from ci_tools.common import CiToolError
from ci_tools.zfs_release import (
    MAX_RELEASE_PAGES,
    RELEASES_PER_PAGE,
    fetch_openzfs_meta,
    fetch_openzfs_releases,
    kernel_supported,
    resolve_latest_zfs_version,
    resolve_linux_maximum,
    resolve_linux_minimum,
    select_zfs_version,
    zfs_line,
)

# Recreates the real batch observed on 2026-06-12: three minor lines published
# within 30 seconds of each other, newest-line-first in API order.
SAME_BATCH_RELEASES = [
    {"tag_name": "zfs-2.4.3", "draft": False, "prerelease": False},
    {"tag_name": "zfs-2.3.8", "draft": False, "prerelease": False},
    {"tag_name": "zfs-2.2.10", "draft": False, "prerelease": False},
    {"tag_name": "zfs-2.4.2", "draft": False, "prerelease": False},
    {"tag_name": "zfs-2.3.7", "draft": False, "prerelease": False},
]


class ResolveLatestZfsVersionTests(unittest.TestCase):
    def test_resolves_newest_patch_on_the_requested_line(self) -> None:
        version = resolve_latest_zfs_version(
            "2.4", releases_fetcher=lambda: SAME_BATCH_RELEASES
        )
        self.assertEqual(version, "2.4.3")

    def test_same_batch_different_lines_never_cross_contaminate(self) -> None:
        # This is the exact hazard the module docstring describes: if a
        # resolver ever compared "publish order" instead of filtering to one
        # line first, requesting 2.4 here could return 2.3.8 or 2.2.10.
        self.assertEqual(
            resolve_latest_zfs_version("2.4", releases_fetcher=lambda: SAME_BATCH_RELEASES),
            "2.4.3",
        )
        self.assertEqual(
            resolve_latest_zfs_version("2.3", releases_fetcher=lambda: SAME_BATCH_RELEASES),
            "2.3.8",
        )
        self.assertEqual(
            resolve_latest_zfs_version("2.2", releases_fetcher=lambda: SAME_BATCH_RELEASES),
            "2.2.10",
        )

    def test_a_later_published_older_line_release_is_never_selected(self) -> None:
        # zfs-2.3.9 publishes after zfs-2.4.4 (API returns newest-created-first).
        # Requesting the 2.4 line must still resolve 2.4.4, not 2.3.9.
        releases = [
            {"tag_name": "zfs-2.3.9", "draft": False, "prerelease": False},
            {"tag_name": "zfs-2.4.4", "draft": False, "prerelease": False},
        ]
        self.assertEqual(
            resolve_latest_zfs_version("2.4", releases_fetcher=lambda: releases), "2.4.4"
        )

    def test_ignores_prerelease_releases(self) -> None:
        releases = [
            {"tag_name": "zfs-2.4.4", "draft": False, "prerelease": True},
            {"tag_name": "zfs-2.4.3", "draft": False, "prerelease": False},
        ]
        self.assertEqual(
            resolve_latest_zfs_version("2.4", releases_fetcher=lambda: releases), "2.4.3"
        )

    def test_ignores_draft_releases(self) -> None:
        releases = [
            {"tag_name": "zfs-2.4.4", "draft": True, "prerelease": False},
            {"tag_name": "zfs-2.4.3", "draft": False, "prerelease": False},
        ]
        self.assertEqual(
            resolve_latest_zfs_version("2.4", releases_fetcher=lambda: releases), "2.4.3"
        )

    def test_ignores_tags_that_do_not_match_the_zfs_release_pattern(self) -> None:
        releases = [
            {"tag_name": "some-other-tag", "draft": False, "prerelease": False},
            {"tag_name": "zfs-2.4.3", "draft": False, "prerelease": False},
        ]
        self.assertEqual(
            resolve_latest_zfs_version("2.4", releases_fetcher=lambda: releases), "2.4.3"
        )

    def test_raises_when_no_release_matches_the_requested_line(self) -> None:
        releases = [{"tag_name": "zfs-2.3.8", "draft": False, "prerelease": False}]
        with self.assertRaises(CiToolError):
            resolve_latest_zfs_version("2.4", releases_fetcher=lambda: releases)

    def test_raises_on_malformed_minor_version(self) -> None:
        with self.assertRaises(CiToolError):
            resolve_latest_zfs_version("2", releases_fetcher=lambda: SAME_BATCH_RELEASES)

    def test_raises_on_minor_version_with_patch_component(self) -> None:
        with self.assertRaises(CiToolError):
            resolve_latest_zfs_version("2.4.3", releases_fetcher=lambda: SAME_BATCH_RELEASES)


class FetchOpenzfsReleasesTests(unittest.TestCase):
    """Covers the HTTP behaviour of the fetcher itself, without a live call."""

    def _fake_urlopen(self, pages: list[list[dict]], seen: list[Request]):
        """Return a urlopen stand-in serving `pages` in order and recording requests."""

        class FakeResponse:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *_exc) -> bool:
                return False

        def fake_urlopen(request, timeout=None):
            del timeout
            seen.append(request)
            index = len(seen) - 1
            payload = pages[index] if index < len(pages) else []
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        return fake_urlopen

    def test_follows_pagination_until_a_short_page(self) -> None:
        # A line that is not the newest can have its latest release pushed off
        # the API's first page by newer releases on other lines.
        first_page = [
            {"tag_name": f"zfs-2.9.{n}", "draft": False, "prerelease": False}
            for n in range(RELEASES_PER_PAGE)
        ]
        second_page = [{"tag_name": "zfs-2.4.9", "draft": False, "prerelease": False}]
        seen: list[Request] = []
        with patch(
            "ci_tools.zfs_release.urllib.request.urlopen",
            self._fake_urlopen([first_page, second_page], seen),
        ):
            releases = fetch_openzfs_releases()

        self.assertEqual(len(seen), 2)
        self.assertIn("page=1", seen[0].full_url)
        self.assertIn("page=2", seen[1].full_url)
        self.assertEqual(
            resolve_latest_zfs_version("2.4", releases_fetcher=lambda: releases), "2.4.9"
        )

    def test_stops_at_the_page_cap(self) -> None:
        full_page = [
            {"tag_name": f"zfs-2.9.{n}", "draft": False, "prerelease": False}
            for n in range(RELEASES_PER_PAGE)
        ]
        seen: list[Request] = []
        with patch(
            "ci_tools.zfs_release.urllib.request.urlopen",
            self._fake_urlopen([full_page] * (MAX_RELEASE_PAGES + 3), seen),
        ):
            fetch_openzfs_releases()

        self.assertEqual(len(seen), MAX_RELEASE_PAGES)

    def test_sends_the_github_token_when_one_is_available(self) -> None:
        # Unauthenticated api.github.com calls are rate limited per IP, and
        # hosted runners share IPs, so the token must actually be sent.
        seen: list[Request] = []
        with patch.dict(os.environ, {"GITHUB_TOKEN": "secret-token"}, clear=False), patch(
            "ci_tools.zfs_release.urllib.request.urlopen", self._fake_urlopen([[]], seen)
        ):
            fetch_openzfs_releases()

        self.assertEqual(seen[0].get_header("Authorization"), "Bearer secret-token")

    def test_omits_the_authorization_header_when_no_token_is_set(self) -> None:
        seen: list[Request] = []
        env_without_token = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
        with patch.dict(os.environ, env_without_token, clear=True), patch(
            "ci_tools.zfs_release.urllib.request.urlopen", self._fake_urlopen([[]], seen)
        ):
            fetch_openzfs_releases()

        self.assertIsNone(seen[0].get_header("Authorization"))

    def test_wraps_network_failures_as_ci_tool_error(self) -> None:
        with patch(
            "ci_tools.zfs_release.urllib.request.urlopen",
            side_effect=OSError("HTTP Error 403: rate limit exceeded"),
        ), self.assertRaises(CiToolError) as context:
            fetch_openzfs_releases()

        self.assertIn("rate limit exceeded", str(context.exception))


    def test_a_connection_dropped_mid_body_is_a_named_error(self) -> None:
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.side_effect = http.client.IncompleteRead(b"[", 100)
        with patch(
            "ci_tools.zfs_release.urllib.request.urlopen", return_value=response
        ), self.assertRaisesRegex(CiToolError, "Failed to fetch OpenZFS releases from"):
            fetch_openzfs_releases()

    def test_a_payload_that_is_not_a_list_is_refused(self) -> None:
        # The API answers an error with a JSON object, not a release list.
        # Treating that as "no releases" would hide the failure, so it raises.
        seen: list[Request] = []
        with patch(
            "ci_tools.zfs_release.urllib.request.urlopen",
            self._fake_urlopen([{"message": "API rate limit exceeded"}], seen),
        ), self.assertRaisesRegex(
            CiToolError, r"^Unexpected OpenZFS releases payload from .*page=1$"
        ):
            fetch_openzfs_releases()

        self.assertEqual(len(seen), 1)


def _meta(minimum: str, maximum: str) -> str:
    return (
        "Meta:          1\n"
        "Name:          zfs\n"
        f"Linux-Maximum: {maximum}\n"
        f"Linux-Minimum: {minimum}\n"
    )


def _release(tag: str, *, draft: bool = False, prerelease: bool = False) -> dict:
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease}


KERNEL_7_2 = "7.2.9-200.fc45.x86_64"
KERNEL_7_3 = "7.3.1-100.fc45.x86_64"


class FetchOpenzfsMetaTests(unittest.TestCase):
    def test_reads_meta_at_the_release_tag_with_the_token(self) -> None:
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = _meta("4.18", "7.2").encode("utf-8")
        with patch.dict(os.environ, {"GITHUB_TOKEN": "secret-token"}, clear=False), patch(
            "ci_tools.zfs_release.urllib.request.urlopen", return_value=response
        ) as urlopen:
            text = fetch_openzfs_meta("2.4.4")

        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/contents/META?ref=zfs-2.4.4"))
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")
        self.assertIn("Linux-Maximum: 7.2", text)

    def test_a_gh_token_alone_is_sent_and_the_read_is_time_bounded(self) -> None:
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = _meta("4.18", "7.2").encode("utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
        env["GH_TOKEN"] = "gh-token"
        with patch.dict(os.environ, env, clear=True), patch(
            "ci_tools.zfs_release.urllib.request.urlopen", return_value=response
        ) as urlopen:
            fetch_openzfs_meta("2.4.4")

        self.assertEqual(urlopen.call_args.args[0].get_header("Authorization"), "Bearer gh-token")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 30)

    def test_network_failure_and_dropped_body_are_named_errors(self) -> None:
        dropped = MagicMock()
        dropped.__enter__.return_value = dropped
        dropped.read.side_effect = http.client.IncompleteRead(b"Meta", 100)
        for effect in (
            {"side_effect": OSError("HTTP Error 404: Not Found")},
            {"return_value": dropped},
        ):
            with self.subTest(effect=effect), patch(
                "ci_tools.zfs_release.urllib.request.urlopen", **effect
            ), self.assertRaisesRegex(CiToolError, "Failed to fetch OpenZFS META from"):
                fetch_openzfs_meta("2.4.4")


class MetaKernelRangeTests(unittest.TestCase):
    def test_reads_both_bounds(self) -> None:
        meta = _meta("4.18", "7.2")
        self.assertEqual(resolve_linux_maximum("2.4.4", meta_fetcher=lambda _v: meta), "7.2")
        self.assertEqual(resolve_linux_minimum("2.4.4", meta_fetcher=lambda _v: meta), "4.18")

    def test_missing_or_malformed_bounds_raise(self) -> None:
        for meta in ("Name: zfs\n", "Linux-Maximum: 7.x\nLinux-Minimum: 4.18\n"):
            with self.subTest(meta=meta), self.assertRaisesRegex(
                CiToolError, "META has no Linux-Maximum line"
            ):
                resolve_linux_maximum("2.4.4", meta_fetcher=lambda _v, m=meta: m)
        with self.assertRaisesRegex(CiToolError, "META has no Linux-Minimum line"):
            resolve_linux_minimum("2.4.4", meta_fetcher=lambda _v: "Linux-Maximum: 7.2\n")

    def test_rejects_a_version_that_is_not_an_exact_release(self) -> None:
        with self.assertRaisesRegex(CiToolError, "Invalid ZFS version"):
            resolve_linux_maximum("2.4", meta_fetcher=lambda _v: _meta("4.18", "7.2"))

    def test_kernel_supported_is_inclusive_and_compares_numerically(self) -> None:
        meta = _meta("4.18", "7.2")
        fetch = MagicMock(return_value=meta)
        self.assertTrue(kernel_supported("2.4.4", KERNEL_7_2, meta_fetcher=fetch))
        # One META read covers both bounds.
        fetch.assert_called_once_with("2.4.4")
        self.assertFalse(kernel_supported("2.4.4", KERNEL_7_3, meta_fetcher=lambda _v: meta))
        self.assertTrue(kernel_supported("2.4.4", "4.18.0-1.x86_64", meta_fetcher=lambda _v: meta))
        self.assertFalse(kernel_supported("2.4.4", "4.9.0-1.x86_64", meta_fetcher=lambda _v: meta))
        self.assertTrue(
            kernel_supported("2.4.4", "6.18.16-200.fc43.x86_64", meta_fetcher=lambda _v: meta)
        )

    def test_an_unreadable_kernel_raises(self) -> None:
        with self.assertRaisesRegex(CiToolError, "Cannot read a kernel version"):
            kernel_supported("2.4.4", "", meta_fetcher=lambda _v: _meta("4.18", "7.2"))

    def test_zfs_line(self) -> None:
        self.assertEqual(zfs_line("2.5.1"), (2, 5))
        for value in ("", "2.5", "2.5.1-rc1", "zfs-2.5.1", "x"):
            with self.subTest(value=value):
                self.assertIsNone(zfs_line(value))


class SelectZfsVersionTests(unittest.TestCase):
    """The one rule for which OpenZFS release a build uses."""

    def select(
        self,
        releases: list[dict],
        metas: dict[str, str],
        *,
        configured_line: str = "2.4",
        latest_zfs_version: str = "2.4.4",
        kernel_release: str = KERNEL_7_3,
    ) -> tuple[str, list[str]]:
        read: list[str] = []

        def meta_fetcher(version: str) -> str:
            read.append(version)
            if version not in metas:
                raise AssertionError(f"unexpected META read for {version}")
            return metas[version]

        with redirect_stdout(io.StringIO()):
            selected = select_zfs_version(
                configured_line=configured_line,
                latest_zfs_version=latest_zfs_version,
                kernel_release=kernel_release,
                releases_fetcher=lambda: releases,
                meta_fetcher=meta_fetcher,
            )
        return selected, read

    def test_the_floor_line_supporting_the_kernel_is_todays_choice(self) -> None:
        releases = [_release("zfs-2.4.4"), _release("zfs-2.4.5"), _release("zfs-2.5.1")]
        selected, read = self.select(releases, {"2.4.5": _meta("4.18", "7.3")})
        self.assertEqual(selected, "2.4.5")
        self.assertEqual(read, ["2.4.5"])

    def test_a_newer_lines_x_y_1_is_chosen_when_only_it_supports_the_kernel(self) -> None:
        releases = [_release("zfs-2.4.4"), _release("zfs-2.5.0"), _release("zfs-2.5.1")]
        selected, read = self.select(
            releases, {"2.4.4": _meta("4.18", "7.2"), "2.5.1": _meta("4.18", "7.3")}
        )
        self.assertEqual(selected, "2.5.1")
        self.assertEqual(read, ["2.4.4", "2.5.1"])

    def test_an_x_y_0_alone_never_moves_the_line(self) -> None:
        releases = [_release("zfs-2.4.4"), _release("zfs-2.5.0")]
        selected, read = self.select(
            releases, {"2.4.4": _meta("4.18", "7.2"), "2.5.0": _meta("4.18", "7.3")}
        )
        self.assertEqual(selected, "2.4.4")
        self.assertEqual(read, ["2.4.4"])

    def test_no_newer_line_supporting_the_kernel_keeps_the_floor(self) -> None:
        releases = [_release("zfs-2.4.4"), _release("zfs-2.5.2"), _release("zfs-2.6.1")]
        selected, read = self.select(
            releases,
            {
                "2.4.4": _meta("4.18", "7.2"),
                "2.5.2": _meta("4.18", "7.2"),
                "2.6.1": _meta("5.10", "7.2"),
            },
        )
        self.assertEqual(selected, "2.4.4")
        self.assertEqual(read, ["2.4.4", "2.5.2", "2.6.1"])

    def test_a_newer_lines_newest_patch_wins_when_listed_newest_first(self) -> None:
        # GitHub lists releases newest first, so 2.5.1 arrives after 2.5.2 and
        # must not replace it as the line's newest patch.
        releases = [_release("zfs-2.5.2"), _release("zfs-2.5.1"), _release("zfs-2.4.4")]
        selected, read = self.select(
            releases, {"2.4.4": _meta("4.18", "7.2"), "2.5.2": _meta("4.18", "7.3")}
        )
        self.assertEqual(selected, "2.5.2")
        self.assertEqual(read, ["2.4.4", "2.5.2"])

    def test_newer_lines_are_tried_oldest_first(self) -> None:
        releases = [_release("zfs-2.6.1"), _release("zfs-2.4.4"), _release("zfs-2.5.1")]
        selected, read = self.select(
            releases,
            {
                "2.4.4": _meta("4.18", "7.2"),
                "2.5.1": _meta("4.18", "7.3"),
                "2.6.1": _meta("4.18", "7.3"),
            },
        )
        self.assertEqual(selected, "2.5.1")
        self.assertEqual(read, ["2.4.4", "2.5.1"])

    def test_latest_on_a_newer_line_never_goes_back(self) -> None:
        # :latest runs 2.5 and the config still says 2.4. Even once 2.4.x
        # supports the kernel, the floor is 2.5.
        releases = [_release("zfs-2.4.9"), _release("zfs-2.5.1"), _release("zfs-2.5.2")]
        selected, read = self.select(
            releases,
            {"2.4.9": _meta("4.18", "7.3"), "2.5.2": _meta("4.18", "7.3")},
            latest_zfs_version="2.5.1",
        )
        self.assertEqual(selected, "2.5.2")
        self.assertEqual(read, ["2.5.2"])

    def test_latest_on_a_newer_line_is_kept_even_when_it_does_not_support_the_kernel(
        self,
    ) -> None:
        releases = [_release("zfs-2.4.9"), _release("zfs-2.5.1")]
        selected, _read = self.select(
            releases,
            {"2.4.9": _meta("4.18", "7.3"), "2.5.1": _meta("4.18", "7.2")},
            latest_zfs_version="2.5.1",
        )
        self.assertEqual(selected, "2.5.1")

    def test_prerelease_and_draft_releases_are_ignored(self) -> None:
        releases = [
            _release("zfs-2.4.4"),
            _release("zfs-2.5.2", prerelease=True),
            _release("zfs-2.5.3", draft=True),
            _release("zfs-2.5.4-rc1"),
            _release("zfs-2.5.1"),
        ]
        selected, read = self.select(
            releases, {"2.4.4": _meta("4.18", "7.2"), "2.5.1": _meta("4.18", "7.3")}
        )
        self.assertEqual(selected, "2.5.1")
        self.assertEqual(read, ["2.4.4", "2.5.1"])

    def test_a_newer_line_whose_minimum_is_above_the_kernel_is_skipped(self) -> None:
        releases = [_release("zfs-2.4.4"), _release("zfs-2.5.1"), _release("zfs-2.6.1")]
        selected, _read = self.select(
            releases,
            {
                "2.4.4": _meta("4.18", "7.2"),
                "2.5.1": _meta("7.4", "7.6"),
                "2.6.1": _meta("5.10", "7.3"),
            },
        )
        self.assertEqual(selected, "2.6.1")

    def test_unreadable_meta_fails_instead_of_choosing(self) -> None:
        releases = [_release("zfs-2.4.4"), _release("zfs-2.5.1")]
        for metas, message in (
            ({"2.4.4": "Name: zfs\n"}, "META has no Linux-Minimum line"),
            ({"2.4.4": _meta("4.18", "7.2"), "2.5.1": "garbage"}, "META has no Linux-Minimum"),
        ):
            with self.subTest(metas=metas), self.assertRaisesRegex(CiToolError, message):
                self.select(releases, metas)

    def test_a_meta_fetch_error_propagates(self) -> None:
        def failing(_version: str) -> str:
            raise CiToolError("Failed to fetch OpenZFS META from x: HTTP Error 500")

        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(
            CiToolError, "Failed to fetch OpenZFS META"
        ):
            select_zfs_version(
                configured_line="2.4",
                latest_zfs_version="",
                kernel_release=KERNEL_7_2,
                releases_fetcher=lambda: [_release("zfs-2.4.4")],
                meta_fetcher=failing,
            )

    def test_a_missing_or_malformed_latest_label_uses_the_configured_line(self) -> None:
        releases = [_release("zfs-2.4.4"), _release("zfs-2.5.1")]
        for label in ("", "2.5", "garbage", "2.5.1-rc1"):
            with self.subTest(label=label):
                selected, read = self.select(
                    releases,
                    {"2.4.4": _meta("4.18", "7.3")},
                    latest_zfs_version=label,
                )
                self.assertEqual(selected, "2.4.4")
                self.assertEqual(read, ["2.4.4"])

    def test_only_a_malformed_latest_label_is_called_out(self) -> None:
        releases = [_release("zfs-2.4.4")]
        metas = {"2.4.4": _meta("4.18", "7.3")}

        def output_for(label: str) -> str:
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                select_zfs_version(
                    configured_line="2.4",
                    latest_zfs_version=label,
                    kernel_release=KERNEL_7_3,
                    releases_fetcher=lambda: releases,
                    meta_fetcher=lambda version: metas[version],
                )
            return stdout.getvalue()

        self.assertIn("Ignoring malformed :latest ZFS version label 'garbage'", output_for("garbage"))
        self.assertEqual(output_for(""), "")
        self.assertEqual(output_for("2.4.4"), "")

    def test_an_older_latest_line_does_not_lower_the_configured_floor(self) -> None:
        releases = [_release("zfs-2.3.8"), _release("zfs-2.4.4")]
        selected, _read = self.select(
            releases, {"2.4.4": _meta("4.18", "7.3")}, latest_zfs_version="2.3.8"
        )
        self.assertEqual(selected, "2.4.4")

    def test_an_invalid_configured_line_raises(self) -> None:
        with self.assertRaisesRegex(CiToolError, "Invalid ZFS minor version"):
            self.select([], {}, configured_line="2.4.4")


class KeywordOnlyFetcherTests(unittest.TestCase):
    def test_the_meta_fetcher_can_only_be_passed_by_name(self) -> None:
        # A positional fetcher would sit next to a version string and be easy to swap.
        for function, args in (
            (resolve_linux_maximum, ("2.4.4",)),
            (resolve_linux_minimum, ("2.4.4",)),
            (kernel_supported, ("2.4.4", KERNEL_7_3)),
        ):
            with self.subTest(function=function.__name__), self.assertRaises(TypeError):
                function(*args, lambda version: _meta("4.18", "7.3"))


class SafetyModelDocTests(unittest.TestCase):
    """docs/safety-model.md states the selection rule this module implements."""

    def test_the_doc_names_the_rule_and_the_code_that_enforces_it(self) -> None:
        root = Path(__file__).resolve().parent.parent
        doc = (root / "docs" / "safety-model.md").read_text(encoding="utf-8")
        section = doc.split("## How The ZFS Line Is Chosen\n", 1)[1].split("\n## ", 1)[0]
        for claim in (
            "`select_zfs_version`",
            "never selects an older line than",
            "**whose patch\n   number is at least 1**",
            "`refuse_older_zfs_line`",
            "`refuse_base_zfs_packages`",
            "A `META` that cannot be read or parsed fails the run.",
        ):
            with self.subTest(claim=claim):
                self.assertIn(claim, section)
        promote = (root / "ci_tools" / "promote_stable.py").read_text(encoding="utf-8")
        self.assertIn("def refuse_older_zfs_line(", promote)
        installer = (
            root / "containerfiles" / "zfs-akmods" / "install_zfs_from_akmods_cache.py"
        ).read_text(encoding="utf-8")
        self.assertIn("def refuse_base_zfs_packages(", installer)


if __name__ == "__main__":
    unittest.main()
