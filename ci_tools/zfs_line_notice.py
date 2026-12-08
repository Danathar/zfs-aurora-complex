"""
Script: ci_tools/zfs_line_notice.py
What: Decides whether a finished build moved `:latest` to a newer OpenZFS line, and words the notice.
Doing: Reads the run's build-inputs manifest and whether its promote-stable job succeeded, then
writes `notify`, `title` and `body` step outputs and a step summary.
Why: `ci_tools/zfs_release.py` moves to a newer OpenZFS line on its own when only that line
supports the newest kernel. That changes what a newly created pool gets, so the owner must hear
about it, but it asks for no action.
Goal: Open the informational issue exactly when a promoted build is on a newer line than the
`:latest` before it, and never otherwise.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ci_tools.common import optional_env, write_github_outputs

LINE_RE = re.compile(r"^(\d+)\.(\d+)$")


def _line(value: object) -> tuple[int, int] | None:
    match = LINE_RE.match(str(value or ""))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _plain(value: object) -> str:
    """A manifest value as one plain line that cannot close a code span."""
    return re.sub(r"[`\r\n]", "", str(value or ""))


def line_move(inputs: dict, *, promoted: bool) -> tuple[str, str] | None:
    """
    Return `(previous line, new line)` when this build moved `:latest` to a newer line.

    Both lines come from the manifest: `latest_zfs_minor_version` is the line
    `:latest` ran before this build, and `zfs_minor_version` is the line this
    build selected. A build-inputs manifest also exists for a run that never
    promoted, so `promoted` (the run's promote-stable job succeeded) is
    required too. An unknown previous line is no move: there is nothing to
    compare against.
    """
    if not promoted:
        return None
    previous = _line(inputs.get("latest_zfs_minor_version"))
    selected = _line(inputs.get("zfs_minor_version"))
    if previous is None or selected is None or selected <= previous:
        return None
    return f"{previous[0]}.{previous[1]}", f"{selected[0]}.{selected[1]}"


def notice_title(previous: str, selected: str) -> str:
    return f"OpenZFS moved from {previous} to {selected}"


def notice_body(
    *,
    previous: str,
    selected: str,
    zfs_version: str,
    kernel_release: str,
    replayed_lock: bool,
    locked_zfs_version: bool = False,
    run_url: str,
) -> str:
    """
    Word the notice from what the manifest records, not from a guessed cause.

    There are three causes. A replay whose lock pinned an OpenZFS version took
    it from the lock. A replay whose lock named no version chose it as usual
    for the replayed base's kernel. Any other run either moved on its own
    because only the newer line supports the kernel, or built after a change to
    the configured line was merged.
    """
    facts = (
        f"`:latest` now runs OpenZFS `{zfs_version}`, on the {selected} line. The image "
        f"before it ran the {previous} line."
    )
    if replayed_lock and locked_zfs_version:
        cause = (
            "This build replayed a lock file, so the OpenZFS version came from the lock, "
            "not from a new choice."
        )
    elif replayed_lock:
        cause = (
            "This build replayed a lock file that names no OpenZFS version, so the version "
            f"was chosen as usual for kernel `{kernel_release}`, not taken from the lock."
        )
    else:
        cause = (
            f"The build used kernel `{kernel_release}`. Either the build moved on its own "
            f"because the {previous} line cannot build for that kernel and the {selected} "
            "line can, or a change to the configured line was merged."
        )
    return "\n".join(
        [
            f"{facts} {cause}".strip(),
            "",
            "This is a notice. Nothing needs to be done.",
            "",
            "- Existing pools are untouched. Importing a pool does not enable new features.",
            (
                "- Do not run `zpool upgrade` while you want to be able to roll back. It enables "
                f"the {selected} line's features, and the previous image cannot import a pool "
                "that has them."
            ),
            (
                f"- A pool *created* from now on gets the {selected} line's features and will not "
                "import on the previous image."
            ),
            "",
            f"Promoted by {run_url}.",
        ]
    )


def main() -> None:
    manifest_path = Path(
        optional_env("BUILD_INPUTS_PATH", "artifacts/build-inputs/build-inputs.json")
    )
    promoted = optional_env("PROMOTED") == "true"
    run_url = optional_env("RUN_URL")

    inputs: dict = {}
    if manifest_path.is_file():
        inputs = json.loads(manifest_path.read_text(encoding="utf-8")).get("inputs") or {}
    else:
        print(f"No build inputs manifest at {manifest_path}; no OpenZFS line notice.")

    move = line_move(inputs, promoted=promoted)
    if move is None:
        write_github_outputs({"notify": "false", "title": "", "body": ""})
        print("No OpenZFS line move was promoted by this run.")
        return

    previous, selected = move
    title = notice_title(previous, selected)
    body = notice_body(
        previous=previous,
        selected=selected,
        zfs_version=_plain(inputs.get("zfs_version")),
        kernel_release=_plain(inputs.get("kernel_release")) or "unknown",
        replayed_lock=inputs.get("use_input_lock") is True,
        locked_zfs_version=inputs.get("zfs_version_locked") is True,
        run_url=run_url,
    )
    write_github_outputs({"notify": "true", "title": title, "body": body})
    summary_path = optional_env("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary_file:
            summary_file.write(f"## {title}\n\n{body}\n")
    print(title)


if __name__ == "__main__":
    main()
