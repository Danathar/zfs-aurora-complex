"""
Script: tests/test_security_ai_doc.py
What: Joins docs/SECURITY-AI.md to the workflows, actions and tools its claims about secrets, workflow triggers and the safety-critical file list rest on.
Doing: Reads the workflows as text, and for the signing-key guard also as decoded YAML. Checks that the seven files the page lists as needing a human decision are the ones AGENTS.md section 0 rule 2 names, that `SIGNING_SECRET` is read only by build.yml jobs (as PyYAML parses them) that declare the `production-signing` environment and by nothing in build.yml outside `jobs`, that a job with that environment reads it outside its steps only as the `HAS_SIGNING_SECRET` presence check and in exactly one step (its `with:` inputs counted), as that step's `env.COSIGN_PRIVATE_KEY`, in a `run` that never names `COSIGN_PRIVATE_KEY` and whose last line runs `python3 -I ci_tools/sign_image.py`, that no secret other than `SIGNING_SECRET` and `GITHUB_TOKEN` is referenced anywhere, and that each workflow's trigger is what the trigger table says. The workflows and composite actions are read whether they end `.yml` or `.yaml`. A workflow or composite action other than build.yml may not reach the key by any spelling: it may not contain an `environment` key at all (any indent, quoted or not, block or flow mapping), the word `inherit` (`secrets: inherit`), or a reusable workflow from another repository (`owner/repo/.github/workflows/`); every file, build.yml included, uses the `secrets` context only as `secrets.NAME` (not `secrets[...]`, `toJSON(secrets)` or the bare context; lower case only, so not `Secrets.NAME`) anywhere in its text, a `secrets:` key that opens its line aside. Each of the first three is a whole-line match on any line that is not comment-only, so a trailing comment such as `# environment: x` is refused too: reword it. The same rules then run on the file as PyYAML's BaseLoader decodes it, so an escape (`"\\x65nvironment"`), an explicit `? key`, an alias used as a key or a double-quoted line continuation cannot spell a forbidden word the text checks do not see; a file that does not parse is refused. A workflow that really needs an environment is a change to this test, which the owner makes.
Why: The page is the statement of what an agent may touch and what a branch can cause. Its secret inventory and trigger table are copies of workflow facts; a second secret, a signing step outside the protected environment, or a changed trigger makes the page understate the blast radius.
Goal: Make a new secret, an unprotected use of the signing secret or a changed trigger fail here until the page says so.

The agent-permission table is joined to `.claude/settings.json` in tests/test_agent_permission_boundary.py; the label vocabulary is joined to the labeler in tests/test_labeler_config.py; the ruleset is joined in tests/test_branch_protection.py. This file covers the rest.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_labeler_config import resolve, rule_2_paths, tracked_files

# Optional to import, so the suite still loads with nothing installed. Not optional to the
# signing-key guard: decoded_violations() fails, never skips, without it. test.yml installs it.
try:
    import yaml
except ImportError:  # pragma: no cover - exercised only where PyYAML is absent
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC = REPO_ROOT / "docs" / "SECURITY-AI.md"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
ACTIONS = REPO_ROOT / ".github" / "actions"

SECRET_REF_RE = re.compile(r"secrets\.([A-Za-z0-9_]+)", re.IGNORECASE)
# Secrets the page's inventory lists.
INVENTORY = {"SIGNING_SECRET", "GITHUB_TOKEN"}


def doc_text() -> str:
    return DOC.read_text(encoding="utf-8")


def flat(text: str) -> str:
    return " ".join(text.split())


def workflow(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def uncommented(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


BUILD_KEY = "workflows/build.yml"
SIGNING_ENV = "production-signing"
SIGNER = "python3 -I ci_tools/sign_image.py"
# The signing script's last line: the signer, after nothing but `NAME="${NAME}"` assignments.
SIGNER_LINE_RE = re.compile(r'(?:[A-Z_]+="\$\{[A-Z_]+\}" )*' + re.escape(SIGNER))
KEY_VALUE = "${{ secrets.SIGNING_SECRET }}"
# A signing job's `env` may test that the secret is set: that yields a boolean, not the key.
PRESENCE_CHECK = "${{ secrets.SIGNING_SECRET != '' }}"
KEY_READ_RE = re.compile(r"secrets\.SIGNING_SECRET", re.IGNORECASE)
# `secrets` as a word that is not the start of `secrets.NAME`: `secrets[`, `toJSON(secrets)`, `secrets ` and so on.
# Any other capitalisation (`Secrets.NAME`) is refused too: the checks for a named secret match lower case only.
# A leading dot is a property of something else (`needs.x.outputs.secrets`), not the context.
SECRETS_CONTEXT_MISUSE_RE = re.compile(r"(?<![.\w])(?!(?-i:secrets)\.[A-Za-z_])secrets\b", re.IGNORECASE)
# Whole-line checks, applied to every line that is not comment-only; no YAML structure is parsed.
ENVIRONMENT_KEY_RE = re.compile(r"""["']?\benvironment\b["']?\s*:""")
INHERIT_RE = re.compile(r"\binherit\b")
REMOTE_WORKFLOW_RE = re.compile(r"[\w.-]+/[\w.-]+/\.github/workflows/")


def ci_texts() -> dict[str, str]:
    """Every workflow and composite action, keyed by its path under .github, as written.

    Comment lines stay in: the YAML check must parse the file GitHub parses, and dropping a line
    that starts with `#` inside a quoted string changes what the rest of the file decodes to.
    signing_boundary_violations() drops them for the text checks itself.
    """

    texts = {
        f"workflows/{path.name}": path.read_text(encoding="utf-8")
        for pattern in ("*.yml", "*.yaml")
        for path in sorted(WORKFLOWS.glob(pattern))
    }
    for pattern in ("*/action.yml", "*/action.yaml"):
        for path in sorted(ACTIONS.glob(pattern)):
            texts[f"actions/{path.parent.name}/{path.name}"] = path.read_text(encoding="utf-8")
    return texts


def secrets_context_misuses(text: str) -> list[str]:
    """Each line that uses the secrets context other than as `secrets.NAME`, anywhere in the text.

    The whole text, not only `${{ }}` bodies: a bare `if:` condition is an expression too, in a block
    or a flow mapping. A `secrets:` key that opens its line (a `workflow_call` declaration, a job's
    `secrets:` block) is not a read; the inherit check refuses `secrets: inherit`.
    """

    found = []
    for match in SECRETS_CONTEXT_MISUSE_RE.finditer(text):
        start = text.rfind("\n", 0, match.start()) + 1
        if text[match.end() : match.end() + 1] == ":" and not text[start : match.start()].strip():
            continue
        end = text.find("\n", match.end())
        found.append(text[start : end if end != -1 else len(text)].strip())
    return found


def decoded_scalars(text: str) -> list[tuple[str, bool]]:
    """Each mapping key and scalar of the text as YAML decodes it -> (the string, whether it is a key).

    BaseLoader resolves escapes, explicit keys, aliases and line continuations and keeps every
    scalar a string. A container an alias reaches twice is walked once.
    """

    return node_scalars(yaml.load(text, Loader=yaml.BaseLoader))


def node_scalars(root: object) -> list[tuple[str, bool]]:
    """decoded_scalars() for a node that is already decoded."""

    found: list[tuple[str, bool]] = []
    pending = [root]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            found.append((node, False))
        elif id(node) not in seen:
            seen.add(id(node))
            if isinstance(node, dict):
                found += [(key, True) for key in node]
                pending += node.values()
            elif isinstance(node, list):
                pending += node
    return found


def decoded_violations(text: str, outside_build: bool) -> list[str]:
    """What the decoded YAML of one file spells that the text checks refuse, as reasons."""

    if yaml is None:
        raise AssertionError("PyYAML is not installed, so the decoded-YAML signing-key check cannot run")
    try:
        scalars = decoded_scalars(text)
    except yaml.YAMLError as error:
        detail = " ".join(str(error).split())
        return [f"does not parse as YAML, so its decoded keys and values cannot be checked: {detail}"]
    found = []
    for scalar, is_key in scalars:
        if SECRETS_CONTEXT_MISUSE_RE.search(scalar) and not (is_key and scalar == "secrets"):
            found.append(f"decoded YAML uses secrets other than as secrets.NAME: {scalar!r}")
        if not outside_build:
            continue
        if is_key and scalar == "environment":
            found.append("decoded YAML has an environment key")
        if scalar == "inherit":
            found.append("decoded YAML uses inherit")
        if REMOTE_WORKFLOW_RE.search(scalar):
            found.append(f"decoded YAML calls a workflow from another repository: {scalar!r}")
        for word in (SIGNING_ENV, "cosign_private_key", "signing_secret"):
            if word in scalar.lower():
                found.append(f"decoded YAML names {word}: {scalar!r}")
    return found


def reads_key(node: object) -> bool:
    return any(KEY_READ_RE.search(scalar) for scalar, _ in node_scalars(node))


def jobs_reading_key_without_environment(build_text: str) -> list[str]:
    """The build.yml jobs that read the signing secret without `environment: production-signing`.

    The jobs are the ones YAML parses, not a split of the text: a header spelled `"leak":`, `leak :`
    or `leak: &a` would be missed by a split, and its job would pass as part of the one above.
    """

    if yaml is None:
        raise AssertionError("PyYAML is not installed, so build.yml's jobs cannot be checked")
    return [
        name
        for name, job in yaml.load(build_text, Loader=yaml.BaseLoader)["jobs"].items()
        if reads_key(job) and job.get("environment") != SIGNING_ENV
    ]


def build_keys_reading_key_outside_jobs(build_text: str) -> list[str]:
    """The build.yml top-level keys other than `jobs` under which the signing secret is read.

    A workflow-level `env` reaches every step of every job, with no job naming the secret.
    """

    if yaml is None:
        raise AssertionError("PyYAML is not installed, so build.yml's top level cannot be checked")
    return [
        key
        for key, value in yaml.load(build_text, Loader=yaml.BaseLoader).items()
        if key != "jobs" and reads_key(value)
    ]


def without_allowed_env(node: dict, name: str, value: str) -> dict:
    """The job or step without `env.<name>`, if that entry is exactly `value`."""

    env = node.get("env")
    if not isinstance(env, dict) or env.get(name) != value:
        return node
    return {**node, "env": {key: other for key, other in env.items() if key != name}}


def signing_key_placement_violations(build_text: str) -> list[str]:
    """Where a signing job of build.yml holds the key other than in its one signing step.

    A signing job is one that declares the production-signing environment. Outside `steps` it may
    read the secret only as the presence check: a job-level `env` or a `container` block reaches
    every step, the third-party actions included. Exactly one step reads it, a plain script, as
    `env.COSIGN_PRIVATE_KEY` and nowhere else in that step. Its script names neither the secret nor
    `COSIGN_PRIVATE_KEY`, in any letter case, and its last line runs the isolated signer. This is
    not a reading of the shell: a script that reaches the value without naming it
    (`env >> "$GITHUB_ENV"`) still passes.
    """

    if yaml is None:
        raise AssertionError("PyYAML is not installed, so build.yml's signing jobs cannot be checked")
    found = []
    for name, job in yaml.load(build_text, Loader=yaml.BaseLoader)["jobs"].items():
        if job.get("environment") != SIGNING_ENV:
            continue
        outside = without_allowed_env(job, "HAS_SIGNING_SECRET", PRESENCE_CHECK)
        if reads_key({key: value for key, value in outside.items() if key != "steps"}):
            found.append(f"{name}: reads the key outside its steps")
        readers = [step for step in job.get("steps", []) if reads_key(step)]
        if len(readers) != 1:
            found.append(f"{name}: {len(readers)} steps read the key, not one")
            continue
        step = readers[0]
        if "uses" in step or "with" in step:
            found.append(f"{name}: the step holding the key is not a plain script")
        if reads_key(without_allowed_env(step, "COSIGN_PRIVATE_KEY", KEY_VALUE)):
            found.append(f"{name}: the signing step reads the key other than as env.COSIGN_PRIVATE_KEY")
        run = step.get("run", "")
        # In any case: `${{ env.cosign_private_key }}` is the same value to GitHub.
        for word in ("SIGNING_SECRET", "COSIGN_PRIVATE_KEY"):
            if word in run.upper():
                found.append(f"{name}: the signing script names {word}")
        lines = [line.strip() for line in run.rstrip().split("\n")]
        continued = len(lines) > 1 and lines[-2].endswith("\\")
        if continued or not SIGNER_LINE_RE.fullmatch(lines[-1]):
            found.append(f"{name}: the step holding the key does not end in the isolated signer")
    return found


def signing_boundary_violations(texts: dict[str, str]) -> list[str]:
    """What keeps a file other than build.yml from reaching the signing key, as `path: reason` lines.

    The secrets-context rule covers build.yml too, so the inventory check sees every read there.
    """

    found = []
    for key, raw in sorted(texts.items()):
        found += [f"{key}: {reason}" for reason in decoded_violations(raw, key != BUILD_KEY)]
        text = uncommented(raw)
        for body in secrets_context_misuses(text):
            found.append(f"{key}: secrets used other than as secrets.NAME: {body}")
        if key == BUILD_KEY:
            continue
        lowered = text.lower()
        for word in (SIGNING_ENV, "cosign_private_key", "signing_secret"):
            if word in lowered:
                found.append(f"{key}: names {word}")
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            if ENVIRONMENT_KEY_RE.search(line):
                found.append(f"{key}: names an environment: {line.strip()}")
            if INHERIT_RE.search(line):
                found.append(f"{key}: uses inherit: {line.strip()}")
            if REMOTE_WORKFLOW_RE.search(line):
                found.append(f"{key}: calls a workflow from another repository: {line.strip()}")
    return found


class SafetyCriticalListTests(unittest.TestCase):
    def test_the_human_decision_list_is_rule_2(self) -> None:
        section = doc_text().split("Changing what gets signed, how tags propagate, or the promotion path", 1)[1]
        sentence = flat(section).split("- **Widening", 1)[0]
        named = re.findall(r"`([^`]+\.(?:py|yml))`|`(publish-native-image)`", sentence)
        names = [a or f".github/actions/{b}" for a, b in named]
        tracked = tracked_files()
        ours = sorted(resolve(n, tracked) for n in names)
        self.assertEqual(len(ours), 7, names)
        self.assertEqual(ours, sorted(resolve(p, tracked) for p in rule_2_paths("AGENTS.md")))

    def test_the_four_files_of_the_permission_boundary_exist(self) -> None:
        table = doc_text().split("## The agent permission boundary", 1)[1].split("What that boundary does", 1)[0]
        paths = re.findall(r"\]\((\.\./[^)]+)\)", table)
        self.assertEqual(len(paths), 4)
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue((DOC.parent / path).exists())


class SecretInventoryTests(unittest.TestCase):
    def test_no_secret_is_referenced_beyond_the_inventory(self) -> None:
        used: set[str] = set()
        for text in ci_texts().values():
            used.update(SECRET_REF_RE.findall(uncommented(text)))
        self.assertEqual(used - INVENTORY, set(), "the page's inventory says nothing else in CI is secret")
        self.assertIn("SIGNING_SECRET", used)

    def test_the_inventory_table_lists_exactly_those_two(self) -> None:
        table = doc_text().split("### Secret inventory", 1)[1].split("\n\n", 3)[1]
        listed = set(re.findall(r"(?m)^\| `([A-Z_]+)` \|", table))
        self.assertEqual(listed, INVENTORY)

    def test_only_build_yml_reads_the_signing_secret(self) -> None:
        readers = [key for key, text in ci_texts().items() if "secrets.SIGNING_SECRET" in uncommented(text)]
        self.assertEqual(readers, [BUILD_KEY])
        # The composite action receives it as an input, from build.yml's job.
        action = (ACTIONS / "publish-native-image" / "action.yml").read_text("utf-8")
        self.assertNotIn("secrets.", uncommented(action))

    def test_every_job_that_reads_it_declares_the_production_signing_environment(self) -> None:
        self.assertEqual(jobs_reading_key_without_environment(workflow("build.yml")), [])

    def test_build_yml_does_not_read_it_outside_its_jobs(self) -> None:
        self.assertEqual(build_keys_reading_key_outside_jobs(workflow("build.yml")), [])

    def test_each_signing_job_holds_the_key_only_in_its_signing_step(self) -> None:
        build = workflow("build.yml")
        # Named here so the check cannot pass by finding no signing job.
        jobs = yaml.load(build, Loader=yaml.BaseLoader)["jobs"]
        gated = sorted(name for name, job in jobs.items() if job.get("environment") == SIGNING_ENV)
        self.assertEqual(gated, ["sign-akmods-cache", "sign-candidate-image"])
        self.assertEqual(signing_key_placement_violations(build), [])

    def test_no_file_other_than_build_yml_reaches_the_signing_key_by_any_spelling(self) -> None:
        self.assertEqual(signing_boundary_violations(ci_texts()), [])

    def test_the_secret_command_the_page_calls_good_names_this_repository(self) -> None:
        self.assertIn("gh secret set SIGNING_SECRET -R Danathar/zfs-aurora-complex < cosign.key", doc_text())


class SigningKeyPlacementNegativeTests(unittest.TestCase):
    """The placement check fails on each way a signing job can hand the key to more than its signer."""

    PRESENCE = "      HAS_SIGNING_SECRET: ${{ secrets.SIGNING_SECRET != '' }}\n"
    LOGIN = "          password: ${{ github.token }}\n"
    SIGN = "          python3 -I ci_tools/sign_image.py\n"
    BUILD = (
        "jobs:\n  sign:\n    environment: production-signing\n    env:\n"
        + PRESENCE
        + "    steps:\n      - uses: docker/login-action@abc\n        with:\n"
        + LOGIN
        + "      - env:\n          COSIGN_PRIVATE_KEY: ${{ secrets.SIGNING_SECRET }}\n        run: |\n"
        + SIGN
    )
    OUTSIDE = "sign: reads the key outside its steps"
    NOT_PLAIN = "sign: the step holding the key is not a plain script"
    NOT_AS_ENV = "sign: the signing step reads the key other than as env.COSIGN_PRIVATE_KEY"
    NOT_SIGNER = "sign: the step holding the key does not end in the isolated signer"

    def changed(self, old: str, new: str) -> list[str]:
        self.assertEqual(self.BUILD.count(old), 1, old)
        return signing_key_placement_violations(self.BUILD.replace(old, new))

    def test_the_synthetic_signing_job_passes(self) -> None:
        self.assertEqual(signing_key_placement_violations(self.BUILD), [])

    def test_the_key_in_the_job_level_env_is_refused(self) -> None:
        for line in (
            "      COSIGN_PRIVATE_KEY: ${{ secrets.SIGNING_SECRET }}\n",
            "      K: ${{ secrets.signing_secret }}\n",
            "      K: \"${{ secrets.SIGNING\\x5fSECRET }}\"\n",
        ):
            with self.subTest(line=line):
                self.assertEqual(self.changed(self.PRESENCE, self.PRESENCE + line), [self.OUTSIDE])
        value = "      HAS_SIGNING_SECRET: ${{ secrets.SIGNING_SECRET }}\n"
        self.assertEqual(self.changed(self.PRESENCE, value), [self.OUTSIDE])

    def test_the_key_in_a_job_container_is_refused(self) -> None:
        block = "    container:\n      image: x\n      env:\n        K: ${{ secrets.SIGNING_SECRET }}\n"
        self.assertEqual(self.changed("    steps:\n", block + "    steps:\n"), [self.OUTSIDE])

    def test_a_second_step_reading_the_key_through_with_is_refused(self) -> None:
        leak = "          password: ${{ secrets.SIGNING_SECRET }}\n"
        self.assertEqual(self.changed(self.LOGIN, leak), ["sign: 2 steps read the key, not one"])

    def test_a_signing_job_with_no_step_reading_the_key_is_refused(self) -> None:
        key = "COSIGN_PRIVATE_KEY: ${{ secrets.SIGNING_SECRET }}"
        self.assertEqual(self.changed(key, "X: y"), ["sign: 0 steps read the key, not one"])

    def test_the_signing_step_reading_the_key_anywhere_else_is_refused(self) -> None:
        echo = "          echo ${{ secrets.SIGNING_SECRET }}\n"
        self.assertEqual(
            self.changed(self.SIGN, echo + self.SIGN),
            [self.NOT_AS_ENV, "sign: the signing script names SIGNING_SECRET"],
        )
        self.assertEqual(self.changed("COSIGN_PRIVATE_KEY:", "OTHER_NAME:"), [self.NOT_AS_ENV])

    def test_a_key_step_that_does_not_end_in_the_signer_is_refused(self) -> None:
        self.assertEqual(self.changed(self.SIGN, self.SIGN + "          echo done\n"), [self.NOT_SIGNER])

    def test_a_last_line_that_only_mentions_the_signer_is_refused(self) -> None:
        for script in (
            "          true  # python3 -I ci_tools/sign_image.py\n",
            "          # python3 -I ci_tools/sign_image.py\n",
            "          echo python3 -I ci_tools/sign_image.py\n",
            "          echo \\\n" + self.SIGN,
        ):
            with self.subTest(script=script):
                self.assertEqual(self.changed(self.SIGN, script), [self.NOT_SIGNER])

    def test_a_key_step_that_takes_uses_or_with_is_refused(self) -> None:
        for line in ("        uses: a/b@c\n", "        with:\n          x: y\n"):
            with self.subTest(line=line):
                self.assertEqual(self.changed("        run: |\n", line + "        run: |\n"), [self.NOT_PLAIN])

    def test_a_signing_script_that_names_the_key_is_refused_in_any_letter_case(self) -> None:
        for line, word in (
            ('echo "K=${COSIGN_PRIVATE_KEY}" >> "${GITHUB_ENV}"', "COSIGN_PRIVATE_KEY"),
            ('echo "K=${{ env.cosign_private_key }}" >> "${GITHUB_ENV}"', "COSIGN_PRIVATE_KEY"),
            ("echo SIGNING_SECRET", "SIGNING_SECRET"),
            ("echo signing_secret", "SIGNING_SECRET"),
        ):
            with self.subTest(line=line):
                self.assertEqual(
                    self.changed(self.SIGN, f"          {line}\n" + self.SIGN),
                    [f"sign: the signing script names {word}"],
                )

    def test_another_letter_case_is_a_read_for_the_job_and_top_level_checks(self) -> None:
        read = "${{ secrets.signing_secret }}"
        build = f"env:\n  K: {read}\njobs:\n  leak:\n    env:\n      K: {read}\n"
        self.assertEqual(jobs_reading_key_without_environment(build), ["leak"])
        self.assertEqual(build_keys_reading_key_outside_jobs(build), ["env"])


class YamlSuffixNegativeTests(unittest.TestCase):
    """The secret-inventory and model-key checks read `.yaml` files, not only `.yml`."""

    PATHS = ("workflows/extra.yaml", "actions/extra/action.yaml")

    def failure(self, check: unittest.TestCase, path: str, text: str) -> str:
        """What `check` fails with on a tree holding build.yml and `path`."""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {BUILD_KEY: "run: ${{ secrets.SIGNING_SECRET }}\n", path: text}
            for name, body in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(body, encoding="utf-8")
            with (
                mock.patch(f"{__name__}.WORKFLOWS", root / "workflows"),
                mock.patch(f"{__name__}.ACTIONS", root / "actions"),
                self.assertRaises(AssertionError) as caught,
            ):
                check.debug()
        return str(caught.exception)

    def test_an_unlisted_secret_in_a_yaml_file_is_refused(self) -> None:
        check = SecretInventoryTests("test_no_secret_is_referenced_beyond_the_inventory")
        for path in self.PATHS:
            with self.subTest(path=path):
                self.assertIn("NEW_TOKEN", self.failure(check, path, "run: ${{ secrets.NEW_TOKEN }}\n"))

    def test_a_model_provider_key_in_a_yaml_file_is_refused(self) -> None:
        check = NoModelKeyTests("test_no_workflow_or_action_references_a_model_provider_key")
        for path in self.PATHS:
            with self.subTest(path=path):
                self.assertIn("MODEL_API_KEY", self.failure(check, path, "env: MODEL_API_KEY\n"))


class SigningSecretBoundaryNegativeTests(unittest.TestCase):
    """The boundary check fails on each spelling that reaches the key from a file other than build.yml."""

    BUILD = (
        "name: Build\non:\n  push:\n\njobs:\n  sign:\n    runs-on: x\n    environment: production-signing\n"
        "    steps:\n      - run: echo ${{ secrets.SIGNING_SECRET }}\n"
    )
    CLEAN = "name: Other\non:\n  push:\n\njobs:\n  ok:\n    runs-on: x\n    steps:\n      - run: echo hi\n"

    def tree(self, other: str) -> dict[str, str]:
        return {BUILD_KEY: self.BUILD, "workflows/other.yml": other}

    def job(self, extra: str) -> str:
        return "name: Other\non:\n  push:\n\njobs:\n  leak:\n" + extra

    def refused(self, other: str) -> list[str]:
        return signing_boundary_violations(self.tree(other))

    def test_the_synthetic_tree_without_a_leak_passes(self) -> None:
        self.assertEqual(self.refused(self.CLEAN), [])
        self.assertEqual(signing_boundary_violations({BUILD_KEY: self.BUILD}), [])

    def test_the_environment_built_by_an_expression_is_refused(self) -> None:
        for value in (
            "${{ format('production-{0}', 'signing') }}",
            "production-${{ 'signing' }}",
            "${{ vars.X }}",
            "'${{ vars.X }}'",
            "{ name: ${{ vars.X }} }",
            "*alias",
            "|",
        ):
            with self.subTest(short=value):
                other = self.job(f"    runs-on: x\n    environment: {value}\n    steps:\n      - run: echo hi\n")
                self.assertTrue(self.refused(other))
            with self.subTest(named=value):
                body = f"    environment:\n      name: {value}\n"
                self.assertTrue(self.refused(self.job(f"    runs-on: x\n{body}    steps:\n      - run: echo hi\n")))

    def test_the_environment_named_literally_is_refused_in_both_forms(self) -> None:
        for body in (
            "    environment: production-signing\n",
            "    environment: 'production-signing'  # why\n",
            "    environment: Production-Signing\n",
            "    environment:\n      name: production-signing\n",
            "    environment:\n      url: https://example.invalid\n      name: \"production-signing\"\n",
        ):
            with self.subTest(body=body):
                self.assertTrue(self.refused(self.job(f"    runs-on: x\n{body}    steps:\n      - run: echo hi\n")))

    def test_any_environment_is_refused_even_a_plain_literal(self) -> None:
        for body in (
            "    environment: github-pages\n",
            "    environment:\n      name: github-pages\n      url: ${{ steps.d.outputs.page_url }}\n",
        ):
            with self.subTest(body=body):
                self.assertTrue(self.refused(self.job(f"    runs-on: x\n{body}    steps:\n      - run: echo hi\n")))

    def test_the_environment_key_is_refused_at_every_indent_and_spelling(self) -> None:
        for line in (
            "environment: x",
            "  environment: x",
            "    environment: x",
            "      environment: x",
            "        environment: x",
            '    "environment": x',
            "    'environment': x",
            "    environment : x",
            "    runs-on: x  # environment: x",
            "    - environment: x",
            "    needs: { environment: x }",
        ):
            with self.subTest(line=line):
                self.assertTrue(self.refused(self.job(f"    runs-on: x\n{line}\n    steps:\n      - run: echo hi\n")))
        flow = "name: Other\non:\n  push:\n\njobs:\n  j: {runs-on: x, environment: production-signing}\n"
        self.assertTrue(self.refused(flow))
        flow_quoted = 'name: Other\non:\n  push:\n\njobs:\n  j: {"environment": ${{ vars.X }}}\n'
        self.assertTrue(self.refused(flow_quoted))

    def test_the_environment_is_refused_under_a_header_with_a_trailing_comment(self) -> None:
        for header in ("jobs:  # the jobs", "jobs: # c"):
            for job_header in ("  leak:  # c", "  leak: # c"):
                with self.subTest(header=header, job=job_header):
                    head = f"name: Other\non:\n  push:\n\n{header}\n{job_header}\n"
                    self.assertTrue(self.refused(head + "    environment: production-signing\n"))

    def test_a_word_that_only_contains_environment_is_not_refused(self) -> None:
        other = self.job("    runs-on: x\n    steps:\n      - run: echo hi\n        env:\n          environments: x\n")
        self.assertEqual(self.refused(other), [])

    def test_the_secrets_context_read_without_dot_name_is_refused(self) -> None:
        for expression in (
            "${{ secrets['SIGNING_SECRET'] }}",
            "${{ secrets[format('SIGNING_{0}', 'SECRET')] }}",
            "${{ toJSON(secrets) }}",
            "${{ tojson(SECRETS) }}",
            "${{ format('{0}', secrets) }}",
            "${{ secrets == '' }}",
            "${{ secrets . X }}",
            "${{ secrets.* }}",
            "${{ Secrets.SIGNING_SECRET }}",
            "${{ SECRETS.GITHUB_TOKEN }}",
        ):
            with self.subTest(expression=expression):
                other = self.job(f"    runs-on: x\n    steps:\n      - run: echo {expression}\n")
                self.assertTrue(self.refused(other))
        multiline = self.job("    runs-on: x\n    steps:\n      - run: echo ${{\n          toJSON(secrets)\n          }}\n")
        self.assertTrue(self.refused(multiline))

    def test_a_job_without_the_environment_is_caught_however_its_header_is_spelled(self) -> None:
        self.assertEqual(jobs_reading_key_without_environment(self.BUILD), [])
        body = "\n    runs-on: x\n    steps:\n      - run: echo ${{ secrets.SIGNING_SECRET }}\n"
        for header in ("  leak:", "  leak:  # c", "  leak: ", '  "leak":', "  'leak':", "  leak :", "  leak: &a"):
            with self.subTest(header=header):
                self.assertEqual(jobs_reading_key_without_environment(self.BUILD + header + body), ["leak"])

    def test_the_key_read_outside_the_jobs_of_build_yml_is_caught(self) -> None:
        self.assertEqual(build_keys_reading_key_outside_jobs(self.BUILD), [])
        for key, block in (
            ("env", "env:\n  K: ${{ secrets.SIGNING_SECRET }}\n"),
            ("env", 'env: {K: "${{ secrets.SIGNING\\x5fSECRET }}"}\n'),
            ("run-name", "run-name: ${{ secrets.SIGNING_SECRET }}\n"),
        ):
            with self.subTest(block=block):
                self.assertEqual(build_keys_reading_key_outside_jobs(block + self.BUILD), [key])

    def test_the_secrets_context_in_a_bare_if_condition_is_refused(self) -> None:
        other = self.job("    runs-on: x\n    steps:\n      - if: toJSON(secrets) != ''\n        run: echo hi\n")
        self.assertTrue(self.refused(other))

    def test_the_secrets_context_is_refused_in_build_yml_and_a_composite_action_too(self) -> None:
        leaky = self.BUILD + "      - run: echo ${{ toJSON(secrets) }}\n"
        self.assertTrue(signing_boundary_violations({BUILD_KEY: leaky}))
        action = "runs:\n  using: composite\n  steps:\n    - run: echo ${{ secrets['X'] }}\n      shell: bash\n"
        self.assertTrue(signing_boundary_violations({BUILD_KEY: self.BUILD, "actions/x/action.yml": action}))

    def test_the_plain_secret_forms_and_look_alikes_are_not_refused(self) -> None:
        other = self.job(
            "    runs-on: x\n    steps:\n      - run: echo ${{ secrets.GITHUB_TOKEN }} ${{ needs.a.outputs.secrets }}"
            " ${{ github.token != '' }}\n"
        )
        self.assertEqual(self.refused(other), [])

    def test_a_reusable_workflow_from_another_repository_is_refused(self) -> None:
        for target in ("owner/repo/.github/workflows/x.yml@main", "'owner/repo/.github/workflows/x.yml@v1'"):
            with self.subTest(target=target):
                self.assertTrue(self.refused(self.job(f"    uses: {target}\n")))

    def test_a_remote_reusable_workflow_is_refused_at_every_indent_and_spelling(self) -> None:
        target = "owner/repo/.github/workflows/x.yml@main"
        for line in (
            f"  uses: {target}",
            f"    uses: {target}  # why",
            f"      uses: {target}",
            f'    "uses": "{target}"',
            f"    'uses': '{target}'",
        ):
            with self.subTest(line=line):
                self.assertTrue(self.refused(self.job(f"{line}\n")))
        self.assertTrue(self.refused(f"name: Other\non:\n  push:\n\njobs:  # c\n  j:  # c\n    uses: {target}\n"))
        self.assertTrue(self.refused(f"name: Other\non:\n  push:\n\njobs:\n  j: {{uses: {target}}}\n"))
        self.assertTrue(self.refused(f'name: Other\non:\n  push:\n\njobs:\n  j: {{"uses": "{target}"}}\n'))

    def test_a_local_reusable_workflow_is_not_refused(self) -> None:
        self.assertEqual(self.refused(self.job("    uses: ./.github/workflows/other.yml\n")), [])

    def test_a_step_level_remote_action_is_not_a_reusable_workflow(self) -> None:
        other = self.job("    runs-on: x\n    steps:\n      - uses: actions/checkout@abc\n")
        self.assertEqual(self.refused(other), [])

    def test_inherit_is_refused_at_every_indent_and_spelling(self) -> None:
        for line in (
            "  secrets: inherit",
            "    secrets: inherit",
            "      secrets: inherit",
            "    secrets: inherit  # why",
            '    "secrets": "inherit"',
            "    'secrets': inherit",
            "    secrets:\n      inherit",
        ):
            with self.subTest(line=line):
                self.assertTrue(self.refused(self.job(f"    uses: ./.github/workflows/called.yml\n{line}\n")))
        flow = "name: Other\non:\n  push:\n\njobs:\n  j: {uses: ./.github/workflows/called.yml, secrets: inherit}\n"
        self.assertTrue(self.refused(flow))
        self.assertTrue(self.refused(self.job("    runs-on: x\n    secrets: inherit\n")))

    def test_inherit_is_refused_even_toward_a_scanned_local_workflow(self) -> None:
        local = "    uses: ./.github/workflows/called.yml\n    secrets: inherit\n"
        tree = {**self.tree(self.job(local)), "workflows/called.yml": self.CLEAN}
        self.assertTrue(signing_boundary_violations(tree))

    def test_a_comment_naming_none_of_this_is_not_a_violation(self) -> None:
        comments = (
            "# environment: ${{ vars.X }}\n# secrets['X']\n"
            "# uses: owner/repo/.github/workflows/x.yml@main\n# secrets: inherit\n"
        )
        self.assertEqual(self.refused(uncommented(comments + self.CLEAN)), [])
        self.assertEqual(self.refused(comments + self.CLEAN), [], "comment-only lines are skipped by the check too")

    def test_the_old_literal_checks_still_fire(self) -> None:
        for word in ("production-signing", "COSIGN_PRIVATE_KEY", "SIGNING_SECRET"):
            with self.subTest(word=word):
                other = self.job(f"    runs-on: x\n    steps:\n      - run: echo {word}\n")
                self.assertTrue(self.refused(other))

    def test_the_secrets_context_in_a_flow_mapping_if_condition_is_refused_by_the_text_scan(self) -> None:
        line = "- {run: x, if: \"contains(toJSON(secrets), 'a')\"}"
        other = self.job(f"    runs-on: x\n    steps:\n      {line}\n")
        self.assertIn(f"workflows/other.yml: secrets used other than as secrets.NAME: {line}", self.refused(other))

    def test_a_secrets_key_that_opens_its_line_is_not_a_read(self) -> None:
        other = self.job("    uses: ./.github/workflows/called.yml\n    secrets:\n      X: ${{ secrets.GITHUB_TOKEN }}\n")
        self.assertEqual(self.refused(other), [])


class DecodedYamlNegativeTests(unittest.TestCase):
    """Each spelling here is valid YAML that the text checks pass; only the decoded check refuses it.

    Each test pins the exact refusal list, so it fails if the decoded rule is lost and also if the
    text checks start catching the spelling (then the test no longer shows what the decoded check adds).
    """

    BUILD = SigningSecretBoundaryNegativeTests.BUILD
    CLEAN = SigningSecretBoundaryNegativeTests.CLEAN
    OTHER = "workflows/other.yml"

    def refused(self, other: str) -> list[str]:
        return signing_boundary_violations({BUILD_KEY: self.BUILD, self.OTHER: other})

    def job(self, extra: str) -> str:
        return "name: Other\non:\n  push:\n\njobs:\n  leak:\n    runs-on: x\n" + extra + "    steps:\n      - run: echo hi\n"

    def test_an_environment_key_spelled_with_an_escape_is_refused(self) -> None:
        other = self.job("    \"\\x65nvironment\": ${{ format('production-{0}','signing') }}\n")
        self.assertEqual(self.refused(other), [f"{self.OTHER}: decoded YAML has an environment key"])

    def test_an_environment_key_written_as_an_explicit_key_is_refused(self) -> None:
        other = self.job("    ? environment\n    : ${{ vars.X }}\n")
        self.assertEqual(self.refused(other), [f"{self.OTHER}: decoded YAML has an environment key"])

    def test_an_environment_key_written_as_an_alias_is_refused(self) -> None:
        other = self.job("    *k : ${{ vars.X }}\n").replace("name: Other\n", "name: Other\nx: &k environment\n")
        self.assertEqual(self.refused(other), [f"{self.OTHER}: decoded YAML has an environment key"])

    def test_inherit_spelled_with_an_escape_is_refused(self) -> None:
        other = self.job("    uses: ./.github/workflows/called.yml\n    secrets: \"inh\\x65rit\"\n")
        self.assertEqual(self.refused(other), [f"{self.OTHER}: decoded YAML uses inherit"])

    def test_a_remote_reusable_workflow_spelled_with_an_escape_or_a_line_continuation_is_refused(self) -> None:
        expected = [
            (
                f"{self.OTHER}: decoded YAML calls a workflow from another repository:"
                " 'owner/repo/.github/workflows/x.yml@main'"
            )
        ]
        for value in (
            '"owner/repo/\\x2egithub/workflows/x.yml@main"',
            '"owner/repo/.git\\\n      hub/workflows/x.yml@main"',
        ):
            with self.subTest(value=value):
                self.assertEqual(self.refused(self.job(f"    uses: {value}\n")), expected)

    def test_a_signing_word_spelled_with_an_escape_is_refused(self) -> None:
        for escaped, word, decoded in (
            ("production\\x2dsigning", "production-signing", "production-signing"),
            ("COSIGN\\x5fPRIVATE_KEY", "cosign_private_key", "COSIGN_PRIVATE_KEY"),
            ("SIGNING\\x5fSECRET", "signing_secret", "SIGNING_SECRET"),
        ):
            with self.subTest(word=word):
                other = self.job(f"    env:\n      X: \"echo {escaped}\"\n")
                self.assertEqual(self.refused(other), [f"{self.OTHER}: decoded YAML names {word}: 'echo {decoded}'"])

    def test_the_secrets_context_spelled_with_an_escape_is_refused_in_build_yml_too(self) -> None:
        step = "      - run: \"echo ${{ toJSON(\\x73ecrets) }}\"\n"
        reason = "decoded YAML uses secrets other than as secrets.NAME: 'echo ${{ toJSON(secrets) }}'"
        self.assertEqual(self.refused(self.CLEAN + step), [f"{self.OTHER}: {reason}"])
        self.assertEqual(signing_boundary_violations({BUILD_KEY: self.BUILD + step}), [f"{BUILD_KEY}: {reason}"])

    def test_the_decoded_check_reads_the_file_before_comment_lines_are_dropped(self) -> None:
        # Dropped, the two `#` lines would turn the alias line into part of a quoted string.
        other = self.job('    name: "x\n      #"\n    *k : ${{ vars.X }}\n    timeout-minutes: "\n      #"\n')
        other = other.replace("name: Other\n", "name: Other\nx: &k environment\n", 1)
        self.assertEqual(self.refused(other), [f"{self.OTHER}: decoded YAML has an environment key"])
        self.assertEqual(decoded_violations(uncommented(other), True), [])

    def test_a_file_that_does_not_parse_is_refused(self) -> None:
        refused = self.refused("jobs: [\n")
        self.assertEqual(len(refused), 1, refused)
        self.assertTrue(refused[0].startswith(f"{self.OTHER}: does not parse as YAML"), refused)


class TriggerTableTests(unittest.TestCase):
    def table(self) -> dict[str, str]:
        section = doc_text().split("## What a branch or pull request can actually cause here", 1)[1]
        section = section.split("So a branch pushed", 1)[0]
        rows = {}
        for line in section.splitlines():
            match = re.match(r"^\| `([\w.-]+\.yml)` \| (.*?) \| (.*) \|$", line)
            if match:
                rows[match.group(1)] = match.group(2)
        return rows

    def test_the_table_has_the_two_build_workflows(self) -> None:
        self.assertEqual(sorted(self.table()), ["build-pr.yml", "build.yml"])

    def test_each_trigger_is_the_workflows(self) -> None:
        on = {name: workflow(name).split("\njobs:\n", 1)[0] for name in self.table()}
        self.assertRegex(on["build.yml"], r"(?m)^  schedule:")
        self.assertRegex(on["build.yml"], r"(?ms)^  push:\n    branches:\n      - main")
        self.assertRegex(on["build.yml"], r"(?m)^  workflow_dispatch:")
        self.assertRegex(on["build-pr.yml"], r"(?m)^  pull_request:")

    def test_the_pull_request_workflow_stops_before_push_or_signing(self) -> None:
        text = uncommented(workflow("build-pr.yml"))
        self.assertNotIn("sign_image", text)
        self.assertNotIn("promote-stable", text)
        self.assertNotRegex(text, r"(?m)^\s+packages: write")


class NoModelKeyTests(unittest.TestCase):
    def test_no_workflow_or_action_references_a_model_provider_key(self) -> None:
        self.assertIn("No workflow here holds a model API key", doc_text())
        for key, text in ci_texts().items():
            with self.subTest(path=key):
                self.assertNotRegex(text, r"(?i)anthropic|openai|_api_key")


if __name__ == "__main__":
    unittest.main()
