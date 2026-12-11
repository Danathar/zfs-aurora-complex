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
    """Write a stand-in for the base image's `/usr/share/containers/policy.json`."""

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


class ConfigureSigningPolicyTests(unittest.TestCase):
    def run_main(self, root: Path, vendor_file: Path) -> Path:
        policy_file = root / "etc" / "policy.json"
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
            load_module().main()
        return policy_file

    def test_main_starts_from_the_vendor_policy_when_etc_has_none(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            policy_file = self.run_main(root, write_vendor_policy(root))

            policy_data = json.loads(policy_file.read_text(encoding="utf-8"))
            self.assertEqual(policy_data["default"], [{"type": "reject"}])
            self.assertIn("ghcr.io/ublue-os", policy_data["transports"]["docker"])
            self.assertIn("ghcr.io/example/zfs-aurora-complex", policy_data["transports"]["docker"])

    def test_main_refuses_when_there_is_no_base_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with self.assertRaisesRegex(SystemExit, "No base signing policy"):
                self.run_main(root, root / "absent.json")
            self.assertFalse((root / "etc" / "policy.json").exists())

    def test_main_refuses_a_permissive_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            vendor_file = write_vendor_policy(root, default="insecureAcceptAnything")
            with self.assertRaisesRegex(SystemExit, "permissive default"):
                self.run_main(root, vendor_file)
            self.assertFalse((root / "etc" / "policy.json").exists())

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

            registry_file = registries_dir / "ghcr.io-example-zfs-aurora-complex.yaml"
            registry_text = registry_file.read_text(encoding="utf-8")
            self.assertIn("ghcr.io/example/zfs-aurora-complex", registry_text)
            self.assertIn("use-sigstore-attachments: true", registry_text)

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
