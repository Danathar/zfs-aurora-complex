"""
Script: tests/test_configure_signing_policy.py
What: Tests for the in-image signing-policy helper.
Doing: Loads the helper from its tracked script path, writes policy/discovery files into a temporary directory, and verifies the resulting content.
Why: The native image build now calls a pure Python helper instead of a shell-plus-inline-Python script.
Goal: Keep repository trust policy generation readable, deterministic, and testable.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent
    / "files"
    / "scripts"
    / "configure_signing_policy.py"
)


def load_module():
    spec = importlib.util.spec_from_file_location("configure_signing_policy", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_vendor_policy(root: Path, default: str = "reject") -> Path:
    """Write a small stand-in for the base image's `/usr/share/containers/policy.json`."""

    vendor_file = root / "vendor-policy.json"
    vendor_file.write_text(
        json.dumps(
            {
                "default": [{"type": default}],
                "transports": {"docker": {"ghcr.io/ublue-os": [{"type": "sigstoreSigned"}]}},
            }
        ),
        encoding="utf-8",
    )
    return vendor_file


ACCEPT_ANYTHING = [{"type": "insecureAcceptAnything"}]
UNIVERSAL_BLUE_TRANSPORTS = {
    "docker",
    "docker-daemon",
    "containers-storage",
    "oci",
    "oci-archive",
    "docker-archive",
    "dir",
    "tarball",
    "atomic",
}

# The policy the Aurora base ships, copied from ublue-os/packages
# `packages/ublue-os-signing/src/usr/etc/containers/policy.json`. Current Aurora
# has it at `/usr/share/containers/policy.json` and has no `/etc` copy.
AURORA_BASE_POLICY = {
    "default": [{"type": "reject"}],
    "transports": {
        "docker": {
            "registry.access.redhat.com": [
                {
                    "type": "signedBy",
                    "keyType": "GPGKeys",
                    "keyPath": "/etc/pki/rpm-gpg/RPM-GPG-KEY-redhat-release",
                }
            ],
            "registry.redhat.io": [
                {
                    "type": "signedBy",
                    "keyType": "GPGKeys",
                    "keyPath": "/etc/pki/rpm-gpg/RPM-GPG-KEY-redhat-release",
                }
            ],
            "quay.io/toolbx-images": [
                {
                    "type": "sigstoreSigned",
                    "keyPath": "/etc/pki/containers/quay.io-toolbx-images.pub",
                    "signedIdentity": {"type": "matchRepository"},
                }
            ],
            "ghcr.io/ublue-os": [
                {
                    "type": "sigstoreSigned",
                    "keyPaths": [
                        "/etc/pki/containers/ublue-os.pub",
                        "/etc/pki/containers/ublue-os-backup.pub",
                    ],
                    "signedIdentity": {"type": "matchRepository"},
                }
            ],
            "": ACCEPT_ANYTHING,
        },
        **{name: {"": ACCEPT_ANYTHING} for name in sorted(UNIVERSAL_BLUE_TRANSPORTS - {"docker"})},
    },
}

# A plain Fedora Atomic policy, which is what a `BASE_IMAGE` switched away from
# Aurora would bring: a default that accepts any image.
FEDORA_ATOMIC_POLICY = {
    "default": [{"type": "insecureAcceptAnything"}],
    "transports": {
        "docker": {
            "registry.access.redhat.com": [
                {
                    "type": "signedBy",
                    "keyType": "GPGKeys",
                    "keyPaths": ["/etc/pki/rpm-gpg/RPM-GPG-KEY-redhat-release"],
                }
            ],
        },
        "docker-daemon": {"": [{"type": "insecureAcceptAnything"}]},
        "oci-archive": {"/srv/example": [{"type": "reject"}]},
    },
}


def write_policy(root: Path, policy: dict[str, object]) -> Path:
    vendor_file = root / "vendor-policy.json"
    vendor_file.write_text(json.dumps(policy), encoding="utf-8")
    return vendor_file


class ConfigureSigningPolicyTests(unittest.TestCase):
    def run_main(self, root: Path, vendor_file: Path, module=None) -> Path:
        policy_file = root / "etc" / "policy.json"
        module = module if module is not None else load_module()
        with patch.dict(
            os.environ,
            {
                "IMAGE_REPO": "ghcr.io/example/zfs-aurora-complex",
                "SIGNING_KEY_FILENAME": "zfs-aurora-complex.pub",
                "POLICY_FILE": str(policy_file),
                "VENDOR_POLICY_FILE": str(vendor_file),
                "REGISTRIES_DIR": str(root / "registries.d"),
                "KEY_PATH": str(root / "keys" / "zfs-aurora-complex.pub"),
            },
            clear=False,
        ):
            module.main()
        return policy_file

    def this_repository_rule(self, root: Path) -> list[dict[str, object]]:
        return [
            {
                "type": "sigstoreSigned",
                "keyPath": str(root / "keys" / "zfs-aurora-complex.pub"),
                "signedIdentity": {"type": "matchRepository"},
            }
        ]

    def test_main_on_the_aurora_base_adds_only_this_repository_rule(self) -> None:
        """
        Current Aurora has its strict policy only in `/usr/share`. The image must
        ship exactly that policy plus this repository's rule: every Universal
        Blue rule and accept scope unchanged, so a machine updating from an image
        built before the policy moved gets the same policy it had then.
        """

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            policy_file = self.run_main(root, write_policy(root, AURORA_BASE_POLICY))

            expected = json.loads(json.dumps(AURORA_BASE_POLICY))
            expected["transports"]["docker"]["ghcr.io/example/zfs-aurora-complex"] = (
                self.this_repository_rule(root)
            )
            self.assertEqual(json.loads(policy_file.read_text(encoding="utf-8")), expected)

    def test_main_prefers_an_existing_etc_policy_over_the_vendor_one(self) -> None:
        """
        An older Aurora base shipped the policy in `/etc`. When it is there it is
        the policy in force, so the build extends it and does not fall back to
        the `/usr/share` copy.
        """

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            policy_file = root / "etc" / "policy.json"
            policy_file.parent.mkdir(parents=True)
            policy_file.write_text(json.dumps(AURORA_BASE_POLICY), encoding="utf-8")
            vendor_file = write_vendor_policy(root)

            self.run_main(root, vendor_file)

            docker = json.loads(policy_file.read_text(encoding="utf-8"))["transports"]["docker"]
            self.assertIn("quay.io/toolbx-images", docker)
            self.assertEqual(docker[""], ACCEPT_ANYTHING)

    def test_main_starts_from_the_vendor_policy_when_etc_has_none(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            policy_file = self.run_main(root, write_vendor_policy(root))

            policy_data = json.loads(policy_file.read_text(encoding="utf-8"))
            self.assertEqual(policy_data["default"], [{"type": "reject"}])
            self.assertIn("ghcr.io/ublue-os", policy_data["transports"]["docker"])
            self.assertIn("ghcr.io/example/zfs-aurora-complex", policy_data["transports"]["docker"])

    def test_main_refuses_when_there_is_no_base_policy(self) -> None:
        """
        This is the fault that broke updates: with no policy in `/etc`, the old
        helper invented one that accepted any image. Now the build stops.
        """

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with self.assertRaisesRegex(SystemExit, "No base signing policy"):
                self.run_main(root, root / "absent.json")
            self.assertFalse((root / "etc" / "policy.json").exists())

    def test_main_converts_a_fedora_atomic_permissive_default(self) -> None:
        """
        A plain Fedora Atomic base ships a default that accepts any image, and
        `rpm-ostree` refuses signed updates under it. The build converts it to
        the Universal Blue layout: a `reject` default, a `""` scope that accepts
        any image on each of the nine Universal Blue transports, and the base
        policy's specific scopes.
        """

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            policy_file = self.run_main(root, write_policy(root, FEDORA_ATOMIC_POLICY))

            policy_data = json.loads(policy_file.read_text(encoding="utf-8"))
            transports = policy_data["transports"]
            self.assertEqual(policy_data["default"], [{"type": "reject"}])
            self.assertEqual(set(transports), UNIVERSAL_BLUE_TRANSPORTS)
            for name in UNIVERSAL_BLUE_TRANSPORTS - {"docker-daemon"}:
                self.assertEqual(transports[name][""], ACCEPT_ANYTHING, name)
            self.assertEqual(transports["docker-daemon"], {"": ACCEPT_ANYTHING})
            self.assertEqual(
                transports["docker"]["registry.access.redhat.com"],
                FEDORA_ATOMIC_POLICY["transports"]["docker"]["registry.access.redhat.com"],
            )
            self.assertEqual(transports["oci-archive"]["/srv/example"], [{"type": "reject"}])
            self.assertEqual(
                transports["docker"]["ghcr.io/example/zfs-aurora-complex"],
                self.this_repository_rule(root),
            )

    def test_main_keeps_an_existing_empty_scope_when_converting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            custom = [{"type": "reject"}]
            vendor_file = write_policy(
                root,
                {
                    "default": [{"type": "insecureAcceptAnything"}],
                    "transports": {"containers-storage": {"": custom}},
                },
            )
            policy_file = self.run_main(root, vendor_file)

            transports = json.loads(policy_file.read_text(encoding="utf-8"))["transports"]
            self.assertEqual(transports["containers-storage"], {"": custom})
            self.assertEqual(transports["docker"][""], ACCEPT_ANYTHING)
            self.assertEqual(set(transports), UNIVERSAL_BLUE_TRANSPORTS)
            self.assertEqual(transports["oci"], {"": ACCEPT_ANYTHING})

    def test_main_is_idempotent_on_a_converted_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            vendor_file = write_policy(root, FEDORA_ATOMIC_POLICY)
            policy_file = self.run_main(root, vendor_file)
            first = policy_file.read_text(encoding="utf-8")

            self.run_main(root, vendor_file)
            self.assertEqual(policy_file.read_text(encoding="utf-8"), first)

    def test_main_leaves_a_strict_default_without_empty_scopes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            policy_file = self.run_main(root, write_vendor_policy(root))

            docker = json.loads(policy_file.read_text(encoding="utf-8"))["transports"]["docker"]
            self.assertNotIn("", docker)

    def test_main_refuses_an_empty_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            vendor_file = write_policy(root, {"default": [], "transports": {}})
            with self.assertRaisesRegex(SystemExit, "no default"):
                self.run_main(root, vendor_file)
            self.assertFalse((root / "etc" / "policy.json").exists())

    def test_main_writes_nothing_when_the_default_stays_permissive(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            module = load_module()
            with (
                patch.object(module, "harden_permissive_default", lambda policy_data: policy_data),
                self.assertRaisesRegex(SystemExit, "permissive default"),
            ):
                self.run_main(root, write_policy(root, FEDORA_ATOMIC_POLICY), module=module)
            self.assertFalse((root / "etc" / "policy.json").exists())

    def test_main_writes_nothing_when_this_repository_rule_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            module = load_module()
            with (
                patch.object(module, "update_policy", lambda **kwargs: kwargs["policy_data"]),
                self.assertRaisesRegex(SystemExit, "without a sigstoreSigned rule"),
            ):
                self.run_main(root, write_policy(root, FEDORA_ATOMIC_POLICY), module=module)
            self.assertFalse((root / "etc" / "policy.json").exists())

    def test_strict_policy_refuses_a_rule_list_holding_only_non_dict_entries(self) -> None:
        module = load_module()
        policy_data = {
            "default": [{"type": "reject"}],
            "transports": {"docker": {"ghcr.io/example/image": ["insecureAcceptAnything"]}},
        }

        with self.assertRaisesRegex(SystemExit, "without a sigstoreSigned rule"):
            module.require_strict_policy(policy_data=policy_data, image_repo="ghcr.io/example/image")

    def test_main_writes_policy_and_registry_discovery_files(self) -> None:
        module = load_module()

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            policy_file = temp_root / "policy.json"
            vendor_file = write_vendor_policy(temp_root)
            registries_dir = temp_root / "registries.d"
            key_path = temp_root / "keys" / "zfs-aurora-complex.pub"
            key_path.parent.mkdir(parents=True, exist_ok=True)
            key_path.write_text("public-key", encoding="utf-8")
            # A build with a strict umask must not leave files only root can
            # read: a rootless podman pull reads all three.
            key_path.chmod(0o600)
            registry_file = registries_dir / "ghcr.io-example-zfs-aurora-complex.yaml"
            registries_dir.mkdir()
            registry_file.touch(mode=0o600)

            with patch.dict(
                os.environ,
                {
                    "IMAGE_REPO": "ghcr.io/example/zfs-aurora-complex",
                    "SIGNING_KEY_FILENAME": "zfs-aurora-complex.pub",
                    "POLICY_FILE": str(policy_file),
                    "VENDOR_POLICY_FILE": str(vendor_file),
                    "REGISTRIES_DIR": str(registries_dir),
                    "KEY_PATH": str(key_path),
                },
                clear=False,
            ):
                module.main()

            policy_data = json.loads(policy_file.read_text(encoding="utf-8"))
            self.assertEqual(
                policy_data["transports"]["docker"]["ghcr.io/example/zfs-aurora-complex"][0]["keyPath"],
                str(key_path),
            )

            registry_text = registry_file.read_text(encoding="utf-8")
            self.assertIn("ghcr.io/example/zfs-aurora-complex", registry_text)
            self.assertIn("use-sigstore-attachments: true", registry_text)
            for path in (policy_file, registry_file, key_path):
                with self.subTest(path=path.name):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_main_writes_the_policy_when_the_key_is_not_there_yet(self) -> None:
        # The policy names the key path whether or not the key has been copied
        # in yet. A missing key must not stop the policy being written, and the
        # helper must not create an empty file in its place.
        module = load_module()

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            policy_file = temp_root / "policy.json"
            vendor_file = write_vendor_policy(temp_root)
            registries_dir = temp_root / "registries.d"
            key_path = temp_root / "keys" / "zfs-aurora-complex.pub"

            with patch.dict(
                os.environ,
                {
                    "IMAGE_REPO": "ghcr.io/example/zfs-aurora-complex",
                    "SIGNING_KEY_FILENAME": "zfs-aurora-complex.pub",
                    "POLICY_FILE": str(policy_file),
                    "VENDOR_POLICY_FILE": str(vendor_file),
                    "REGISTRIES_DIR": str(registries_dir),
                    "KEY_PATH": str(key_path),
                },
                clear=False,
            ):
                module.main()

            self.assertFalse(key_path.exists())
            self.assertTrue(key_path.parent.is_dir())
            policy_data = json.loads(policy_file.read_text(encoding="utf-8"))
            self.assertEqual(
                policy_data["transports"]["docker"]["ghcr.io/example/zfs-aurora-complex"][0]["keyPath"],
                str(key_path),
            )
            self.assertEqual(policy_file.stat().st_mode & 0o777, 0o644)

    def test_main_merges_into_existing_policy_and_keeps_other_rules(self) -> None:
        # Inside the image the base layer already ships policy.json, so the
        # merge path is the one a booted machine gets. A rule for another
        # registry and the default must survive; a stale rule for this
        # repository must be replaced, not appended to.
        module = load_module()

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            policy_file = temp_root / "policy.json"
            vendor_file = write_vendor_policy(temp_root)
            registries_dir = temp_root / "registries.d"
            key_path = temp_root / "keys" / "zfs-aurora-complex.pub"
            key_path.parent.mkdir(parents=True, exist_ok=True)
            key_path.write_text("public-key", encoding="utf-8")
            image_repo = "ghcr.io/example/zfs-aurora-complex"
            other_rule = [{"type": "sigstoreSigned", "keyPath": "/etc/pki/containers/other.pub"}]
            policy_file.write_text(
                json.dumps(
                    {
                        "default": [{"type": "reject"}],
                        "transports": {
                            "docker": {
                                "ghcr.io/other/image": other_rule,
                                image_repo: [{"type": "insecureAcceptAnything"}],
                            },
                            "docker-daemon": {"": [{"type": "insecureAcceptAnything"}]},
                        },
                    }
                ),
                encoding="utf-8",
            )

            with patch.dict(
                os.environ,
                {
                    "IMAGE_REPO": image_repo,
                    "SIGNING_KEY_FILENAME": "zfs-aurora-complex.pub",
                    "POLICY_FILE": str(policy_file),
                    "VENDOR_POLICY_FILE": str(vendor_file),
                    "REGISTRIES_DIR": str(registries_dir),
                    "KEY_PATH": str(key_path),
                },
                clear=False,
            ):
                module.main()

            policy_data = json.loads(policy_file.read_text(encoding="utf-8"))
            self.assertEqual(policy_data["default"], [{"type": "reject"}])
            self.assertEqual(policy_data["transports"]["docker"]["ghcr.io/other/image"], other_rule)
            self.assertEqual(
                policy_data["transports"]["docker-daemon"],
                {"": [{"type": "insecureAcceptAnything"}]},
            )
            self.assertEqual(
                policy_data["transports"]["docker"][image_repo],
                [
                    {
                        "type": "sigstoreSigned",
                        "keyPath": str(key_path),
                        "signedIdentity": {"type": "matchRepository"},
                    }
                ],
            )
            self.assertEqual(policy_file.stat().st_mode & 0o777, 0o644)

    def test_main_refuses_when_a_required_variable_is_blank(self) -> None:
        module = load_module()

        for name in ("IMAGE_REPO", "SIGNING_KEY_FILENAME"):
            with self.subTest(name=name):
                env = {
                    "IMAGE_REPO": "ghcr.io/example/zfs-aurora-complex",
                    "SIGNING_KEY_FILENAME": "zfs-aurora-complex.pub",
                    name: "   ",
                }
                with patch.dict(os.environ, env, clear=False), self.assertRaises(SystemExit) as ctx:
                    module.main()
                self.assertEqual(
                    str(ctx.exception),
                    f"Missing required environment variable: {name}",
                )

    def test_registry_file_path_uses_full_repo_path(self) -> None:
        module = load_module()
        registries_dir = Path("/tmp/registries.d")

        first = module.registry_file_path(
            image_repo="ghcr.io/danathar/zfs-aurora-complex",
            registries_dir=registries_dir,
        )
        second = module.registry_file_path(
            image_repo="ghcr.io/other/zfs-aurora-complex",
            registries_dir=registries_dir,
        )

        self.assertEqual(first.name, "ghcr.io-danathar-zfs-aurora-complex.yaml")
        self.assertEqual(second.name, "ghcr.io-other-zfs-aurora-complex.yaml")
        self.assertNotEqual(first, second)

    def test_registry_file_path_preserves_dots_and_hyphens(self) -> None:
        module = load_module()
        registry_file = module.registry_file_path(
            image_repo="registry.example.io/org-name/zfs.aurora-complex",
            registries_dir=Path("/tmp/registries.d"),
        )

        self.assertEqual(
            registry_file.name,
            "registry.example.io-org-name-zfs.aurora-complex.yaml",
        )


if __name__ == "__main__":
    unittest.main()
