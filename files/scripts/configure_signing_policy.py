"""
Script: files/scripts/configure_signing_policy.py
What: Writes trust policy for this repository's signed image path.
Doing: Adds one `policy.json` rule and one `registries.d` discovery file for
the final image repository, starting from the base image's own policy.
Why: After the first boot into this image family, future `bootc upgrade`
operations should verify signatures from this repository automatically.
Goal: Keep the single-repository signing story boring and predictable.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

DEFAULT_POLICY_FILE = Path("/etc/containers/policy.json")
# Where the base image ships its policy when `/etc` holds none. A file written
# to `/etc` takes precedence over this one, so it has to start from its rules.
DEFAULT_VENDOR_POLICY_FILE = Path("/usr/share/containers/policy.json")
DEFAULT_REGISTRIES_DIR = Path("/etc/containers/registries.d")
DEFAULT_KEYS_DIR = Path("/etc/pki/containers")
REGISTRY_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
PERMISSIVE_RULE = {"type": "insecureAcceptAnything"}
# The transports the Universal Blue policy gives a `""` accept scope. A
# `reject` default turns away any transport without one, including local
# `containers-storage` and archive loads, so each is listed even when the base
# policy does not mention it.
UNSIGNED_TRANSPORTS = (
    "docker",
    "docker-daemon",
    "containers-storage",
    "oci",
    "oci-archive",
    "docker-archive",
    "dir",
    "tarball",
    "atomic",
)


def required_env(name: str) -> str:
    """Return one required environment variable or raise a clear error."""

    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


def key_path_from_env(*, signing_key_filename: str) -> Path:
    """
    Resolve the public-key path used in the trust policy.

    Tests can override `KEY_PATH` directly. Normal image builds only need
    `SIGNING_KEY_FILENAME`.
    """

    override = os.environ.get("KEY_PATH", "").strip()
    if override:
        return Path(override)
    return DEFAULT_KEYS_DIR / signing_key_filename


def policy_file_from_env() -> Path:
    """Return the target `policy.json` path, allowing test overrides."""

    override = os.environ.get("POLICY_FILE", "").strip()
    return Path(override) if override else DEFAULT_POLICY_FILE


def vendor_policy_file_from_env() -> Path:
    """Return the base image's own `policy.json` path, allowing test overrides."""

    override = os.environ.get("VENDOR_POLICY_FILE", "").strip()
    return Path(override) if override else DEFAULT_VENDOR_POLICY_FILE


def registries_dir_from_env() -> Path:
    """Return the target `registries.d` directory, allowing test overrides."""

    override = os.environ.get("REGISTRIES_DIR", "").strip()
    return Path(override) if override else DEFAULT_REGISTRIES_DIR


def registry_file_path(*, image_repo: str, registries_dir: Path) -> Path:
    """Return the discovery-file path for one image repository."""

    filename = REGISTRY_FILENAME_SAFE_RE.sub("-", image_repo).strip("-")
    return registries_dir / f"{filename}.yaml"


def load_policy(*, policy_path: Path, vendor_policy_path: Path) -> dict[str, object]:
    """
    Load the policy currently in force: `policy_path`, else the base image's own.

    Neither existing is an error. Inventing a policy here would shadow whatever
    the base image meant to enforce.
    """

    for candidate in (policy_path, vendor_policy_path):
        if candidate.exists():
            return json.loads(candidate.read_text(encoding="utf-8"))
    raise SystemExit(f"No base signing policy at {policy_path} or {vendor_policy_path}")


def is_permissive(rules: object) -> bool:
    """Return whether a list of policy rules accepts any image."""

    return isinstance(rules, list) and any(
        isinstance(rule, dict) and rule.get("type") == PERMISSIVE_RULE["type"] for rule in rules
    )


def harden_permissive_default(policy_data: dict[str, object]) -> dict[str, object]:
    """
    Turn a permissive default into the Universal Blue layout.

    `rpm-ostree` will not run a signed update under a default that accepts any
    image, and the Fedora Kinoite base ships exactly that. The default becomes
    `reject`, and each transport in `UNSIGNED_TRANSPORTS`, plus any other
    transport the base policy uses, gets a `""` scope that accepts any image,
    unless it already sets one. Unsigned `podman` pulls and local loads keep
    working, and every specific scope from the base policy is kept. This matches
    ublue-os/packages `packages/ublue-os-signing/src/usr/etc/containers/policy.json`.

    A missing or empty default is an error: it is not clear what the base
    image meant, so it is not rewritten.
    """

    default = policy_data.get("default")
    if not default:
        raise SystemExit(f"Refusing to write a signing policy with no default: {default}")
    if not is_permissive(default):
        return policy_data

    policy_data["default"] = [{"type": "reject"}]
    transports = policy_data.setdefault("transports", {})
    for name in UNSIGNED_TRANSPORTS:
        transports.setdefault(name, {})
    for scopes in transports.values():
        if isinstance(scopes, dict) and "" not in scopes:
            scopes[""] = [dict(PERMISSIVE_RULE)]
    return policy_data


def require_strict_policy(*, policy_data: dict[str, object], image_repo: str) -> None:
    """
    Refuse a policy that still accepts any image by default, or lacks this
    repository's signature rule.

    `rpm-ostree` will not run a signed update under a permissive default, and
    without the rule this repository's images would not be verified.
    """

    default = policy_data.get("default")
    if not default or is_permissive(default):
        raise SystemExit(f"Refusing to write a signing policy with a permissive default: {default}")

    transports = policy_data.get("transports")
    docker_transport = transports.get("docker") if isinstance(transports, dict) else None
    rules = docker_transport.get(image_repo) if isinstance(docker_transport, dict) else None
    if not isinstance(rules, list) or not any(
        isinstance(rule, dict) and rule.get("type") == "sigstoreSigned" for rule in rules
    ):
        raise SystemExit(f"Refusing to write a signing policy without a sigstoreSigned rule for {image_repo}")


def update_policy(*, policy_data: dict[str, object], image_repo: str, key_path: Path) -> dict[str, object]:
    """Insert or replace the repo-specific trust rule inside one policy document."""

    transports = policy_data.setdefault("transports", {})
    docker_transport = transports.setdefault("docker", {})
    docker_transport[image_repo] = [
        {
            "type": "sigstoreSigned",
            "keyPath": str(key_path),
            "signedIdentity": {"type": "matchRepository"},
        }
    ]
    return policy_data


def write_registry_discovery_file(*, image_repo: str, registry_file: Path) -> None:
    """Write the sigstore-discovery file for one image repository."""

    registry_file.write_text(
        "# Sigstore attachment discovery for the published image repository.\n"
        "docker:\n"
        f"  {image_repo}:\n"
        "    use-sigstore-attachments: true\n",
        encoding="utf-8",
    )


def main() -> None:
    image_repo = required_env("IMAGE_REPO")
    signing_key_filename = required_env("SIGNING_KEY_FILENAME")

    policy_path = policy_file_from_env()
    registries_dir = registries_dir_from_env()
    key_path = key_path_from_env(signing_key_filename=signing_key_filename)
    registry_file = registry_file_path(image_repo=image_repo, registries_dir=registries_dir)

    key_path.parent.mkdir(parents=True, exist_ok=True)
    registries_dir.mkdir(parents=True, exist_ok=True)
    policy_path.parent.mkdir(parents=True, exist_ok=True)

    policy_data = load_policy(
        policy_path=policy_path,
        vendor_policy_path=vendor_policy_file_from_env(),
    )
    updated_policy = update_policy(
        policy_data=harden_permissive_default(policy_data),
        image_repo=image_repo,
        key_path=key_path,
    )
    require_strict_policy(policy_data=updated_policy, image_repo=image_repo)
    policy_path.write_text(json.dumps(updated_policy, indent=2) + "\n", encoding="utf-8")
    write_registry_discovery_file(image_repo=image_repo, registry_file=registry_file)

    os.chmod(policy_path, 0o644)
    os.chmod(registry_file, 0o644)
    if key_path.exists():
        os.chmod(key_path, 0o644)


if __name__ == "__main__":
    main()
