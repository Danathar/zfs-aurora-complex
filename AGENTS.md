# AGENTS.md

Behavioral guidelines for GPT-based coding agents working in this repository. Mirrors `CLAUDE.md` but tightened for failure modes typical of GPT-family models (over-eagerness, scope creep, plausible-but-wrong API usage). Merge with project-specific instructions as needed.

Source inspiration: https://github.com/forrestchang/andrej-karpathy-skills

**Tradeoff:** These rules bias toward caution and verifiability over speed. For trivial tasks (typo fix, single-line rename), use judgment.

---

## 0. This repository is in production — read this before anything else

**This is not a sandbox or a teaching demo.** The maintainer daily-drives the image this
repo publishes, on real hardware, with multi-terabyte ZFS pools attached. There is no
staging tier between this repo and that machine.

Concretely:

- A bad image that reaches `:latest` gets pulled by `bootc upgrade` onto a machine
  someone works on.
- A ZFS module that builds but misbehaves sits between the user and pooled data.
  "It compiled" is not evidence that it is safe — GPT-family models in particular tend to
  treat a green CI run as proof of correctness. It is not; see rule 4 below.
- A broken promotion or signing path can strand a machine on an unverifiable update, or
  move `:latest` to something untested.

The bar for changes here is higher than "tests pass." These rules override the general
guidance in sections 1–7 below when they conflict:

1. **Never weaken a fail-closed check to make something pass.** This codebase
   deliberately fails the build when ZFS does not match the primary kernel, when a
   signature cannot be verified, when a digest does not match, or when the akmods cache
   does not cover the required kernel and ZFS line. If one of these fires, fix the
   underlying cause or stop and report it. Do not relax the check, add a fallback, or make
   it best-effort — this is exactly the kind of "helpful" robustness section 3 (Simplicity
   First) tells you to resist, and it is more important here than usual.
2. **Treat the build, promotion, and signing path as safety-critical.** That is:
   `build.yml`, `.github/actions/publish-native-image`, `ci_tools/sign_image.py`,
   `ci_tools/promote_stable.py`, `ci_tools/check_akmods_cache.py`,
   `containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py`, and
   `files/scripts/configure_signing_policy.py`. Changes to these need an explicit
   statement of what could reach a booted machine if the change is wrong — add this to
   the confirmation you already give in section 1 below.
3. **Verify claims against reality, not memory or docs.** Docs in this repo have drifted
   from the code before. Before asserting how something behaves, read the code, check a
   real CI run's logs, or inspect the actual published artifact. Mark it `[unverified]`
   per section 1's assumption-marking convention if you have not.
4. **Distinguish "the pipeline is green" from "the image is good."** A successful run
   proves the build completed, not that the result is safe to boot. When reporting on a
   run, say which one you actually checked.
5. **Data-loss awareness for ZFS changes.** Anything touching the ZFS version, the kernel
   it is built against, or pool-facing behavior must consider rollback: an image that
   activates newer pool features can make the previous image unable to import those
   pools. Surface that risk explicitly. The build moves to a newer OpenZFS line on its
   own only when it must: the line `:latest` runs cannot build for the newest upstream
   kernel and a newer line can. It then uses that line's x.y.1 or later release, never
   an x.y.0, never moves back to an older line, and opens an informational issue saying
   so (`ci_tools/zfs_release.py`, `select_zfs_version`). Any other line change is a
   deliberate owner merge (section 9). Nothing here runs `zpool upgrade`.
6. **Do not push, promote, tag, or delete published artifacts on your own initiative.**
   Registry tags and git history here are outward-facing. Propose; let the maintainer
   decide.
7. **When you are unsure whether something is risky, stop and ask.** An interrupted task
   is cheap here. A bad published image is not.

---

## 1. Before you start (general task confirmation)

Confirm the following out loud, in one paragraph, before writing any code:

1. Restate the task in your own words.
2. List your assumptions. Mark each `[verified]` (you read the file or ran the command) or `[unverified]` (you are guessing).
3. List the files you intend to create or modify. Nothing not on this list may change.
4. State the success criteria as commands or checks (e.g., `pytest tests/test_foo.py passes`, `grep -q 'X' file.yml`).

If any item is `[unverified]`, do the verification step before continuing — do not implement on top of guesses.

---

## 2. Think before coding

**Do not assume. Do not hide confusion. Surface tradeoffs.**

- State assumptions explicitly. If uncertain, stop and ask one specific question.
- If multiple interpretations exist, list them and ask which to pick. Do not silently choose.
- If a simpler approach exists, propose it before implementing the complex one.
- If something is unclear, name what is confusing and ask. Do not invent.

**Anti-pattern to avoid:** confidently invoking a function, flag, or API that you have not seen in the repo or in linked official docs. If you cannot point to a file or URL where the API is defined, do not call it.

---

## 3. Simplicity first

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code. No helper classes, no "for future flexibility."
- No configuration knobs unless explicitly requested.
- No error handling for impossible scenarios. Trust internal callers.
- If your solution is 200 lines and could be 50, rewrite it.

**GPT-specific reminder:** resist the urge to add "robustness" — retries, fallbacks, defensive `try/except`, extra logging — unless the task requires them. Default to the boring direct path.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

---

## 4. Surgical changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Do not "improve" adjacent code, comments, formatting, or imports.
- Do not refactor things that are not broken.
- Match existing style even if you would write it differently.
- If you notice unrelated dead code or bugs, mention them in your final reply. Do not fix them.

When your changes create orphans:
- Remove imports, variables, or functions that YOUR changes made unused.
- Do not remove pre-existing dead code unless explicitly asked.

**The test:** every changed line must trace directly to the user's request. If you cannot justify a line by pointing to the prompt, delete it.

---

## 5. Goal-driven execution

**Define success criteria up front. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan and execute it:

```
1. [Step]  → verify: [exact command or check]
2. [Step]  → verify: [exact command or check]
3. [Step]  → verify: [exact command or check]
```

After each step, run the verification before moving on. If verification fails, stop and report. Do not silently continue with broken state.

**Strong success criteria let you loop independently.** Weak criteria ("make it work") require constant back-and-forth.

---

## 6. Tooling discipline (this repo)

- Python CI logic lives in [ci_tools/](ci_tools/) and is invoked through [ci_tools/cli.py](ci_tools/cli.py). Add new commands by registering them there and writing a paired test under [tests/](tests/). The exception is tooling that checks the tests themselves, such as `tests/check_coverage.py` and `tests/mutation_check.py`: it lives in [tests/](tests/) and is run directly, because `ci_tools/` is standard library only and that tooling is not part of the build.
- Workflow YAML lives in [.github/workflows/](.github/workflows/); reusable pieces go in [.github/actions/](.github/actions/) as composite actions.
- Do not edit `cosign.key` (gitignored anyway) or alter signing logic without explicit instruction.
- Run `python3 tests/run_tests.py` from repo root. Tests must pass before you declare success. It is the test command `.claude/settings.json` allows unattended, and it confines collection to [tests/](tests/) — a runner imports every module it collects, so an unrestricted one is unbounded code execution. (`python3 -m pytest tests/ -v` is what CI runs and is still fine for a human.)
- Session continuity: read [.claude/session-summary.md](.claude/session-summary.md) before starting and update it before finishing if you leave work unfinished. Record a belief that turned out wrong and cost time in [.claude/memory/corrections.md](.claude/memory/corrections.md). Recurring procedures live in [.github/prompts/](.github/prompts/). `.github/copilot-instructions.md` and `.cursor/rules/zfs-aurora-complex.mdc` are short pointers at this file for Copilot and Cursor; they do not restate section 0.
- Match the existing style in `ci_tools/`: small modules, `argparse`, write outputs to `GITHUB_OUTPUT` rather than stdout-parsing.

---

## 7. Reporting back

When finished:
1. List the files you changed (paths only).
2. State which success criteria pass and how you verified them.
3. List anything you noticed but did not change.
4. List anything you skipped or could not do, and why.

Do not pad the report with summaries of code you wrote — the diff speaks for itself. Do not claim verification you did not perform.

## 8. Findings about the Bash guard hook: what is in scope

The Bash guard, `.claude/hooks/gate-git-diff.sh`, re-gates the commands
`.claude/settings.json` allows without a prompt. It refuses the ways `git diff`,
`git log`, `git show` and `git blame` can print a file the Read deny rules
protect or write over one, and the same writes through the other allow-listed
commands. It does not guard every command. It catches **mistakes by an agent
that is following these rules**. It is not a sandbox against an agent that is
trying to get around it. A shell can spell a command in endless ways, and a
reader in a hook cannot keep up with all of them. Do not file, and do not fix
unprompted, findings of this kind:

- **Disguised spellings.** A blocked command gets through only when its name
  or arguments are written in a form nobody types in ordinary work: quote
  marks inside a word (`g"i"t`), brace, wildcard or extended-glob names
  (`{git,}`, `g?t`, `g@(i)t`), backslash-newline splits, `$'...'` escapes,
  variables or command substitution that build the name, or the same tricks
  inside a command string handed to another shell or wrapper program.

These are still in scope. File them as usual:

- **The hook fails open.** It crashes, times out, or is missing a tool, and
  the command runs unchecked.
- **An ordinary spelling gets through.** The command is written the way an
  agent would type it doing normal work: the plain name, its full path
  (`/usr/bin/git`), a documented short option or alias (`git blame -S`, `git
  annotate`), or the plain command behind a wrapper program (`timeout`,
  `xargs`, `flock`, `watch`). Wrapped commands stay in scope under the
  ruling on Danathar/atomic-image-builder#772.
- **A regression.** A case the hook's tests already cover stops being
  refused.
- **The hook blocks normal work it should allow.**

This is a standing ruling, not a gap to report: an agent that has to disguise
a command to run it is already breaking the rules in this file.

---

**These guidelines are working if:** diffs stay small, no invented APIs appear, verification commands are run before "done", and clarifying questions come before implementation rather than after mistakes.

## 9. Owner's standing decisions

The owner has already decided the cases below. Do not park them on
`stage/045-needs-decision` and do not ask the owner again. Decide, write
`Decision taken by hive: per AGENTS.md "Owner's standing decisions" (<case>)`
in the issue or PR body, and do the work. Risk tiers, review and merge rules
still apply to the pull request; this section only removes the question.

- **Adding or widening a check.** A gate proposal, or a gap in an existing
  check, where the change only adds a check or makes an existing one catch
  more (a policy pattern, a test, a lint rule, a read-only CI step). It must
  need no new permission, secret or token scope. Take your own
  recommendation. Between options, pick the stricter one that still passes
  the current tree, and fix any existing hits in the same PR.
  This holds even when the narrower behavior is written down or pinned by a
  test (a README sentence, a code comment, a "passes by design" test row, a
  note such as "a human edits this file"): turning a documented pass into a
  hit is widening, not overturning an owner decision. Only adding an
  allow-list entry or exception, removing a rule, or narrowing a match is
  loosening.
- **Repeating an earlier decision.** A change the owner already approved in
  another `Danathar/*` repository: the same check, the same workflow fix, the
  same signature or record-line rollout. It is approved here too. Link the
  earlier issue or PR.
- **Routine updates.** Patch and minor updates of GitHub Actions and
  dependencies, digest and SHA pin updates included, with green CI.
  A major update counts too when another `Danathar/*` repository already
  runs the same version (the same release, or the same pinned SHA) on its
  default branch with green CI and this repository's CI is green on it.
  Name that repository and file in the pull request.
- **Fixing a red scheduled run.** When a scheduled or nightly run fails and
  the cause is in this repository (a script, a test, a pin, a timeout), fix
  it. File for the owner only when the fix needs something in the list below.
- **Narrowing a check so a fix can land.** A bug fix that cannot land without
  narrowing an existing check (a test, a policy pattern, a lint rule): changing
  the check's own condition (a pattern, match or threshold) so it stops refusing
  what the fix needs, without naming that input. The narrowed check must still
  refuse everything else it refused before, a test must show it still refuses
  the rest, and the hive's review must approve. A change that names one file,
  path, ID, string or test case to skip is an exception, not narrowing. Say in
  the pull request what was narrowed and why. This does not cover a check that
  guards secrets, signing keys, permissions, the agents' own safety rules (the
  command-refusal list, hooks, `.claude/settings.json`), the checks that
  oversee agent work (the agent audit trail and signature checks, risk-tier,
  labeler and code-owner coverage, review and merge gates), or anything this file
  or the security docs say must not be loosened or weakened (a hard rule, a
  fail-safe, the image's security model). Nor does it cover turning a check off
  or adding an exception or allow-list entry: those still go to the owner.
- **Waiting for the next scheduled run.** When the fix for a failing
  scheduled or nightly run has merged and only the next scheduled run can
  show it works, leave the issue open for that run. Do not ask the owner to
  run the workflow by hand or to approve the wait. When the run passes,
  close the issue with a link to the green run, unless the workflow already
  closed it. If the run fails again, keep working the same issue.
- **Version bump for a scheduled release.** In a repository whose release
  runs on a schedule, when user-facing fixes have merged since the last
  release and CI on the default branch is green, open the version-bump
  pull request before the release run and let it merge like any other pull
  request, so the release publishes on its own. A major version, a breaking
  change, or anything about licensing still goes to the owner.
- **cosign updates (2026-11-30).** cosign patch updates go to the hive; minor
  and major updates wait for the owner.

**OpenZFS line bumps are the exception.** This overrides every case above,
"Routine updates", "Repeating an earlier decision" and "Fixing a red scheduled
run" included. A red nightly is never a reason to hand-write a line bump:

- An OpenZFS line bump (`DEFAULT_ZFS_MINOR_VERSION`, for example `2.4` to
  `2.5`) is never a routine update, and another repository's choice never
  counts as approval here.
- The hive may merge a Renovate OpenZFS line-bump pull request only when this
  repository's own `:latest` already runs exactly that line (its
  `org.zfs-aurora-complex.zfs-version` label), and the diff changes only
  `DEFAULT_ZFS_MINOR_VERSION` to that line. That records a move the build
  already made on its own; it changes nothing that ships.
- Otherwise it waits for the owner.

Always ask the owner first for:

- the configured OpenZFS line (`DEFAULT_ZFS_MINOR_VERSION`) and the
  line-selection rule in `ci_tools/zfs_release.py` (except the Renovate case
  above);
- signing keys, and anything that reads, moves or rotates a secret;
- a new permission, token scope, secret or repository setting;
- turning a check off, loosening it (except "Narrowing a check so a fix can
  land" above), or adding an exception or allow-list entry to one;
- upstream syncs or updates that are a major release or marked breaking
  (`!`), except a major update another repository already runs (see
  "Routine updates");
- publishing a release outside the schedule, or a major or breaking release
  on it (see "Version bump for a scheduled release" above), and anything
  about licensing.
