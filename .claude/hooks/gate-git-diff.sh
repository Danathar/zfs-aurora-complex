#!/usr/bin/env bash
# PreToolUse gate on the Bash tool.
#
# `.claude/settings.json` denies the Read tool this repository's secret-shaped
# paths -- the signing key, a .env, any private key -- and allows `git diff`,
# `git log`, `git show` and `git blame` with no prompt. Those are rules on
# different tools: a deny row on Read says nothing about what an allowed Bash
# command opens or writes, and this family of commands carries one primitive of
# each kind.
#
# The read primitive: `git diff` compares its operands as plain files rather
# than as repository content as soon as two operands are given and either one
# is not a revision, so it prints any file this uid can read -- untracked,
# gitignored, or outside the checkout entirely. Reading the signing key with
# the Read tool prompts; the diff form did not.
#
# Seven things this gate has to get right, each of them a spelling that a
# simpler check misses:
#
#   1. The mode has no required flag. `git diff /dev/null ./cosign.key` prints
#      the file with no `--no-index` anywhere in the command, because git
#      enters that mode on its own once two operands are given. Matching the
#      flag string alone sees nothing.
#   2. The shell rewrites the command before git sees it. `--no-'index'` and
#      `--no-\index` both reach git as `--no-index` while a substring test on
#      the typed spelling finds neither.
#   3. `--` does not end the mode. `git diff -- /dev/null ./cosign.key` prints
#      the file: git's own scan (builtin/diff.c, cmd_diff) consumes a leading
#      `--` and then applies the same two-operand test to whatever follows.
#      Only an operand *before* the `--` stops that scan, which is why
#      `git diff HEAD -- path` can never be a plain-file read but
#      `git diff -- a b` can.
#   4. A lone `-` is an operand, not a flag. Git diff reads it as stdin and
#      counts it toward the same two-operand test, so `git diff /etc/shadow -`
#      prints the file. Skipping every dash-prefixed word -- which is right for
#      `--stat`, `-U0` and the rest, since git rejects an unknown one -- leaves
#      the operand count one short of the refusal.
#   5. Git decides inside-or-outside on the spelling, not on where the path
#      lands. `git diff -- ../<checkout>/cosign.key -` names a file inside this
#      repository by a route that leaves it and comes back; git calls that
#      outside and prints the file, while a test that folds `..` first sees a
#      tidy in-tree path and allows it. See `path_inside_worktree` below.
#   6. Bash expands braces before splitting words, so one word here can be two
#      words at git -- `git diff {/dev/null,./cosign.key}` -- and a flag name
#      split by a brace is no flag at all to a matcher working on the typed
#      spelling: `--outpu{t,t}=FILE` reaches git as `--output=FILE`. Both
#      refusals below are rebuilt by four characters. A brace bash would
#      expand is refused inside a git invocation rather than expanded; one
#      it would not -- git's own `HEAD@{1}`, `main@{upstream}` -- is left
#      alone. The brace test reads the words *as typed*, quotes and all:
#      `{a';',b}` is one word to bash and two paths after expansion, and a
#      test run on the quote-stripped words saw `{a` and `,b}` and passed
#      both. See `raw_words`, `brace_would_expand` and `BRACE_MSG`.
#   7. A git invocation ends where bash ends it, and only there. Every
#      unquoted `&` once counted as a command separator, so `git log 2>&1
#      --outpu{t,t}=FILE` closed the brace scope at the `&` of its
#      redirection and `git diff 2>&1 /dev/null ./cosign.key` reset the
#      operand count there; `>|` did the same as a pipe and `<(` as a
#      subshell. The split now reads redirections and process substitution
#      as bash does. See the split below `brace_would_expand`.
#
# The write primitive: `--output=FILE` sends the diff git would have printed to
# a path instead of stdout, so an allow-listed, unprompted call overwrites any
# file this uid can reach -- `cosign.pub`, which is the signature trust anchor
# committed here and copied into the image; `ci/inputs.lock.json`;
# `.claude/settings.json`; this hook; `~/.ssh/authorized_keys`. The deny rules
# are no help, because they gate the Read tool and say nothing about what an
# allowed Bash command writes. The operand scan below cannot see it either: it
# skips every dash-prefixed word, and it stops tracking git at the subcommand,
# while `git log -p --output=FILE` and `git show --output=FILE` are allow-listed
# and reach the same primitive. `git show` refuses the flag only for a
# *combined* diff -- a merge commit -- and writes an ordinary commit's diff in
# full, so "git show rejects --output" is not a reason to leave it out.
#
# The written content is diff-framed rather than byte-clean, which matters less
# than it sounds: the `+` lines carry whatever the caller committed, and for a
# trust anchor or a config file corruption alone is the event. Nothing
# legitimate needs the flag -- diff, log and show print to stdout, which the
# agent already reads -- so the refusal is the whole git invocation rather than
# one subcommand. `--output-indicator-new` and its siblings change the marker
# character rather than the destination and stay permitted.
#
# The shell has its own spelling of the same write, and it is the older one:
# `git diff HEAD >cosign.pub` truncates the file before git starts, and
# `>>`, `>|`, `&>`, `&>>`, `2>err`, `>&file` and `<>file` each open a path
# for writing the same way, wherever in the command they are written --
# `>cosign.pub git diff HEAD` is the same command as `git diff HEAD
# >cosign.pub`. Nothing in the allow rule sees it -- the rule
# matches a `git diff` prefix -- and the operand scan must not, because a
# redirection's target is the shell's word, not git's (counting it refused
# `git diff HEAD 2>&1`). So an output redirection inside a git invocation is
# refused outright, whatever it targets, on the same ground as `--output`:
# these commands print to stdout, and that is what to read. `>&N`, `N>&M`
# and `>&-` name a descriptor rather than a path and are not refused; nor is
# a redirection on some other command of the same string that no allow rule
# covers (`echo x >out; git diff HEAD` is echo's own). An input redirection
# opens nothing for writing and is decided with the reads below.
#
# The read primitive has a second door that needs no operand at all:
# `git blame` takes a file from its options. `--contents FILE` annotates
# FILE's lines in place of the working copy's, so `git blame --contents
# ./cosign.key README.md` prints every line of the key; `-S FILE` reads a
# graft file and reports each line it cannot parse as `error: bad graft
# data: LINE`, which is every line of a key or a .env; and
# `--ignore-revs-file FILE` stops at the first line with `fatal: invalid
# object name: LINE`. blame parses its options with git's parse-options,
# which takes any unambiguous prefix of a long option, so `--con`,
# `--content=` and `--ignore-revs` are those same options; and a short
# option that takes a value takes the rest of its word, so `-wS.env` is
# `-w -S .env`. They are refused in a blame or annotate invocation in each
# of those spellings. `-S` is refused there only: in diff, log and show it
# is the pickaxe, and its value is a search string rather than a path.
#
# The shell spells that read too. `<FILE` puts a file on git's stdin, and
# three allow-listed forms print what they read there: `git blame
# --contents - README.md <.env` prints every line, and `git log --stdin
# <.env` and `git show --stdin <.env` print the first as a bad revision. So
# an input redirection from a path inside a git invocation is refused,
# wherever in the command it is written, except `</dev/null`, which has
# nothing to print. A here-document or here-string (`<<`, `<<<`) carries
# text typed into the command itself and `<&N` duplicates a descriptor;
# neither opens a path, and neither is refused.
#
# The write primitive is not git's alone, and the rest of the allow list
# reaches it two ways. The shell spelling works on every one of them, because
# a rule ending in `:*` matches a command prefix while the redirection is the
# rest of the string: `python3 tests/run_tests.py >cosign.pub` truncates the
# trust anchor before a test is collected, and
# `gh run view 1 --log >.claude/settings.json` overwrites the file holding
# these rules. And `cosign verify`, alone among them, carries the flag
# spelling: `--output-file` is a *persistent* flag on cosign's root command,
# so every subcommand has it, and cosign creates and truncates the path
# before it verifies anything -- `cosign verify --output-file cosign.pub
# --key <key> <ref>` empties the anchor and then exits non-zero on a key it
# could not load. Both are refused for the commands named in
# `GATED_PREFIXES` below, which are the allow rows with a trailing `:*` other
# than git's. The two `ruff` rows are not among them and do not need to be:
# they carry no `:*`, so a redirection makes the string match neither row and
# Claude Code prompts, which is what `_note_ruff` narrowed them for.
#
# So this looks at the operands git would actually receive, and refuses the
# two-operand form unless every operand resolves as a revision -- which is what
# separates `git diff main feature` from `git diff /dev/null ./cosign.key`.
# After a bare `--` no word can be a revision, so there the test is git's own:
# two or more words where any one lies outside the working tree. The write
# primitive needs none of that machinery: `--output` anywhere in a git
# invocation is refused outright.
#
# One more rewrite sits between the typed word and the path git opens: an
# unquoted leading `~` is `$HOME` to bash and a literal `~` to a scan of the
# typed words, and `realpath -m -s` resolved that literal to `<checkout>/~/...`,
# an inside path. So `git diff -- ~/.aws/credentials ~/.bashrc` counted two
# operands, found both inside the working tree, and exited 0, and bash then
# handed git two files from the home directory, which it printed. A word of a
# git invocation that begins with an unquoted `~` (`~/...`, `~user/...`, `~`
# alone) is refused rather than expanded (see `TILDE_MSG`), and
# `path_inside_worktree` counts a leading `~` as outside as well, so the
# operand scan cannot be talked into the same answer by another route. A
# quoted or escaped tilde (`'~/x'`, `\~/x`) is a literal to bash and is not
# refused; nor is a tilde inside a word (`HEAD~1`). The containment test is
# stricter than that on purpose: it never resolves a leading `~` inside the
# tree, quoted or not, so two quoted tildes after a `--` (`git diff -- '~/x'
# '~/y'`) are refused as the plain-file form although bash would hand git two
# literal paths. Nothing here is named `~`, and the alternative is a
# containment test that has to know how each word was quoted.
#
# A program this hook neither checks nor steps over can still run a checked
# command: `setarch x86_64 gh pr view 1 --json number --jq env`, `strace -o
# /dev/null gh ...` and `prlimit git ...` run the words after them, and
# `sh -c '...'`, `script -qc '...'` and `eval '...'` hand a shell a whole
# command line. No allow rule covers such a program, so the default mode
# prompts, but bypass and auto modes prompt for nothing, and the fleet's rule
# is that a protected action is refused behind any program. So behind one,
# every later word where git or an allow-listed prefix starts, and every
# command string a later word carries, is read as a command of its own by
# running this hook on it, and the whole command is refused when that one
# would be (see `read_on_its_own`). A command that passes on its own still
# passes (`setarch x86_64 git diff HEAD`).
#
# What it still cannot see, stated rather than implied: a command that takes
# the git invocation from somewhere other than this string (a script file,
# standard input, a variable), one that changes directory out of the
# repository first, and anything a command reads or writes once it has
# started. A git argument built at runtime (`git diff $x $y`,
# `$(...)`, a backtick, `$'\x74'`) is no longer waved through -- every `$` and
# backtick in a word of a git invocation is refused, see `EXPAND_MSG` -- but
# that is a refusal, not an inspection. `xargs` is the one runtime reader
# refused by name: the words it reads from standard input (or from `-a FILE`)
# become operands of the command it runs, and Claude Code matches an allow
# row against `xargs <prefix>` as readily as against `<prefix>`, so
# `printf '%s\n' /dev/null ./cosign.key | xargs git diff` is the plain-file
# read of the key with no operand anywhere in the string (see `XARGS_MSG`).
# This re-gates the pre-approved commands that reach past the deny list; it is
# not a sandbox.

set -uo pipefail

refuse() {
  printf '%s\n' "$1" >&2
  exit 2
}

# This file, by a path that still works after the `cd` below: the reading of
# a command behind a program this gate does not step over runs it again (see
# `read_on_its_own`).
case "${BASH_SOURCE[0]}" in
/*) GATE_SELF="${BASH_SOURCE[0]}" ;;
*) GATE_SELF="${PWD}/${BASH_SOURCE[0]}" ;;
esac

# A PreToolUse hook that runs past its timeout refuses nothing: Claude Code
# gives up on it and runs the command. The settings entry sets no timeout, so
# that is the 60-second default. Reading a command here costs more than its
# length -- every character is taken with `${command_string:i:1}`, and the
# word arrays are walked again by each scan below -- so a long enough string
# outlasts the default: `git status -- a a ...` with 30000 pathspecs and then
# `; git diff /dev/null ./cosign.key`, 60 KB in all, took 61 s to refuse
# under LC_ALL=C and 102 s under C.UTF-8 in the same hook in
# zfs-kinoite-complex, and the plain-file read ran instead. So the reading
# runs again under `timeout` with a budget well inside that default, and
# running out of it is a refusal like the rest. The re-run is marked by an
# argument rather than the environment, because Claude Code passes the hook
# no arguments and nothing in a command string can add one; the second
# argument is how many readings deep it is (see `read_on_its_own`), and each
# of those runs inside the same budget, since `timeout` signals the whole
# process group. Without `timeout` on PATH the hook refuses, as it does
# without jq.
GATE_BUDGET_SECONDS=10
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
BUDGET_MSG="blocked: this command took longer than ${GATE_BUDGET_SECONDS} seconds to check, so this PreToolUse hook refuses it rather than let Claude Code's own hook timeout run it unchecked -- a hook that overruns its timeout refuses nothing. Reading a command here grows faster than the command does, and about 60 KB of allow-listed words in front of \`git diff /dev/null ./cosign.key\` was enough to outlast the 60-second default. Split the command into shorter ones."
if [[ "${1-}" != --within-budget ]]; then
  command -v timeout >/dev/null 2>&1 ||
    refuse 'blocked: this PreToolUse hook needs timeout (coreutils) to bound how long it reads a command and timeout is not on PATH. A hook that overruns Claude Code'"'"'s hook timeout lets the command through unchecked, so it refuses rather than read without a bound. Install coreutils.'
  timeout --kill-after=2 "${GATE_BUDGET_SECONDS}" "${BASH:-bash}" "${GATE_SELF}" --within-budget 0
  status=$?
  ((status == 124 || status == 137)) && refuse "${BUDGET_MSG}"
  exit "${status}"
fi
reading_depth="${2:-0}"
[[ "${reading_depth}" =~ ^[0-9]+$ ]] || reading_depth=0
# The third argument is 1 when the string a reading came from sets or assigns
# CDPATH (see `gate_reading`). A substitution inside double quotes is read by
# a run of its own that sees only its body, so without this
# `CDPATH=/tmp; x="$(cd x && git log -1)"` read `cd x` as a path in the
# checkout while bash searched /tmp for it.
outer_cdpath=0
[[ "${3-}" == 1 ]] && outer_cdpath=1
# The fourth argument is 1 when a command other than a directory change or a
# plain git read had already ended in the string a quoted substitution came
# from (`ran_other`, see `cd_may_leave`). The run that reads the body sees
# only the body, so without this `ln -s ~ t; x="$(cd t && git log -1)"` read
# `cd t` from the disk before the link existed (#448).
outer_ran_other=0
[[ "${4-}" == 1 ]] && outer_ran_other=1

# shellcheck disable=SC2016 # the message quotes shell spellings as literal
# text -- $'\x74' and $(...) are what the reader has to see, not what this
# script should expand.
EXPAND_MSG='blocked: bash expands ANSI-C quotes and substitutions before git sees the words, and this gate reads the words as typed, so two characters rebuild both spellings it refuses: `git diff $(...)` and a backtick supply operands the operand scan never saw (the plain-file read), and `--outpu$'"'"'\x74'"'"'=FILE` matches no word here and reaches git as --output=FILE. Expanding them correctly means reimplementing bash inside a hook, so every $ and backtick in a word of a git invocation is refused instead. Write the command out in full. Only words of a git invocation are affected: an awk or jq program elsewhere in the string is not, unless it carries a backtick after a git word.'

DIFF_MSG='blocked: this git diff would compare paths as plain files (git'"'"'s --no-index mode, which needs no flag once two operands are given), so it prints any file on disk -- the signing key, a .env, a private key outside this repository -- past the Read(...) deny rules in .claude/settings.json. Describe such a file with ls -l or wc -c instead.'

OUT_MSG='blocked: git --output=FILE (and the space form) writes this diff or log to the path it names instead of stdout, overwriting any file this uid can reach -- cosign.pub, ci/inputs.lock.json, .claude/settings.json, this hook, ~/.ssh/authorized_keys -- with no Read(...) or Write(...) deny rule in its way. git diff, git log and git show print to stdout; read that instead. --output-indicator-* is a different flag and is unaffected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
REDIRECT_MSG='blocked: an output redirection (>, >>, >|, &>, &>>, N>, >&FILE, <>) inside a git invocation makes the shell open its target for writing before git runs -- `git diff HEAD >cosign.pub` truncates the trust anchor, and `>> .claude/settings.json` or `2> .claude/hooks/gate-git-diff.sh` reach any file this uid can write -- and the allow rule for git diff, git log and git show sees none of it. These commands print to stdout; read that instead. Descriptor forms (2>&1, >&2, >&-) are not affected, and a redirection on another command of the same string is that command'"'"'s own.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
STDIN_MSG='blocked: an input redirection from a file (<FILE) inside a git invocation hands that file to git on stdin, and allow-listed git commands print what they read there -- `git blame --contents - README.md <.env` prints every line of it, and `git log --stdin <cosign.key` and `git show --stdin <cosign.key` print its first line as a bad revision -- past the Read(...) deny rules in .claude/settings.json, which gate the Read tool and not the shell. Name revisions and paths as arguments instead. </dev/null, a here-document or here-string (<<, <<<) and a descriptor form (<&0) open no file and are not affected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
BLAME_MSG='blocked: git blame (and annotate) reads a file named by a blame option and prints it -- `--contents FILE` annotates every line of FILE, `-S FILE` reports every line of FILE as bad graft data, and `--ignore-revs-file FILE` reports its first line as an invalid object name -- so `git blame --contents ./cosign.key README.md` prints the signing key past the Read(...) deny rules in .claude/settings.json. blame takes any unambiguous prefix of a long option (--con, --content=, --ignore-revs) and the rest of a short option'"'"'s word as its value (-wS.env), so those spellings are refused too. Blame the working copy of a tracked file, or name revisions to skip with --ignore-rev REV.'

# shellcheck disable=SC2016 # the literal $HOME is what the reader has to see
TILDE_MSG='blocked: an unquoted leading ~ is $HOME to bash and a literal directory inside this checkout to this gate, so the path checked here is not the path git would open: `git diff -- ~/.aws/credentials ~/.bashrc` resolved both operands inside the working tree and printed both files out of the home directory as a plain-file diff, past the Read(...) deny rules in .claude/settings.json. A word of a git invocation that begins with an unquoted ~ (~/..., ~user/..., or ~ alone) is refused rather than expanded. Spell the path out in full, relative to the checkout. A tilde inside a word (HEAD~1) and a quoted or escaped one are literals to bash and are not refused by this rule.'

# shellcheck disable=SC2016 # the literal $(...) and backticks are what the reader has to see
EXTGLOB_SUBST_MSG='blocked: a command substitution (`$(...)`, a backtick) or a process substitution (`<(...)`, `>(...)`) is written inside an extended glob (`@(...)`, `?(...)`, `*(...)`, `+(...)`, `!(...)`). Bash runs that command before it matches the pattern -- with `shopt -s extglob`, `echo x@(a|$(cat .env))` prints the file and `echo @($(git diff HEAD --output=cosign.pub))` overwrites the trust anchor -- and this gate reads the pattern as the letters of one word, so it never checks the command inside. Run the command on its own line, outside the pattern, or quote the pattern in single quotes if it is meant literally.'

# shellcheck disable=SC2016 # the literal $G and $(...) are what the reader has to see
CMD_MSG='blocked: the name of a command in this string is not spelled literally -- it is built by an expansion (`$G diff ...`, `$(printf git) diff ...`, a backtick in command position), by a brace (`{,git} diff ...`), or by a glob (`g?t`, `/usr/bin/g[i]t`) -- so neither this gate nor the allow rule that matched the string'"'"'s literal prefix can tell which command bash will run, and `G=git; $G diff /dev/null ./cosign.key` runs the plain-file read this gate exists to refuse. Spell every command name literally, and drop a variable assignment that only exists to build one. After a wrapper such as command, env, exec or timeout the same holds for every word of that command, since the wrapper'"'"'s own options are not modelled here; xargs'"'"'s own options are read, and held to the same test. A literal name after an assignment is not what this rule refuses -- the assignment has a refusal of its own -- and a literal path to git (`/usr/bin/git diff`) is read as git. env -S (--split-string) splits a quoted string into a command this gate never sees and is refused outright.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
WRAPPER_PATH_MSG='blocked: a wrapper written as a path (`./shim/nohup git diff HEAD`, `/tmp/timeout 5 python3 tests/run_tests.py`) runs the file at that path, while Claude Code'"'"'s permission matcher cuts a wrapper'"'"'s path at its last / or \ and matches the allow rule against the words after it -- so a file an agent wrote and named nohup or timeout runs with the approval meant for `git diff HEAD`. An unquoted backslash needs no file: bash reads `/usr/bin\timeout 5 python3 tests/run_tests.py >out` as the missing command /usr/bintimeout, but truncates out before it says so, while the matcher saw timeout. Only the bare name and /usr/bin/NAME or /bin/NAME, typed without a backslash, are stepped over. Write the bare name (`nohup git diff HEAD`).'

# shellcheck disable=SC2016 # the literal ${VAR} is what the reader has to see
BRACE_MSG='blocked: bash expands braces before git sees the words, and this gate reads the words as typed, so a brace rebuilds both spellings it refuses: `git diff {/dev/null,./cosign.key}` passes the operand scan as one word and reaches git as two operands (the plain-file read), and `--outpu{t,t}=FILE` matches no word here and reaches git as --output=FILE. Expanding braces correctly means reimplementing bash inside a hook, so a brace bash could expand -- a { followed, anywhere later in the word, by a comma or a .. and then a }, or a ${VAR} -- is refused instead, and so is a process substitution (`git diff <(...)`), which supplies an operand this gate never saw. Write the command out in full. A brace with neither, such as HEAD@{1} or main@{upstream}, is a literal to bash and is not refused; a .. between two reflog entries (HEAD@{2}..HEAD@{1}) has the refused shape, so write HEAD~2..HEAD~1. Only words of a git invocation are affected: awk and jq programs elsewhere in the string are not.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GIT_GLOBAL_MSG='blocked: a git global option written before the subcommand reaches the same primitives from outside the part an allow rule matches. `-c diff.external=/tmp/evil` runs that program once per changed path -- the config spelling of GIT_EXTERNAL_DIFF -- and `-c core.sshCommand`, `-c credential.helper` and `-c alias.x=!cmd` are the same shape; `--config-env` names an environment variable to take the value from; `-C <dir>` moves git to another directory, so `git -C /home/<user> diff -- .netrc .profile` printed a file outside this checkout while the containment test below resolved both operands inside it; and `--exec-path` is the value form of GIT_EXEC_PATH, which the environment rule refuses in every other spelling. `--git-dir <dir>` and `--bare` (which is `--git-dir=.`) point git at another repository and so at its config: a bare repository committed into a branch names a diff.x.textconv program that `git --git-dir=evil log -p` runs, and safe.bareRepository=explicit in .claude/settings.json allows exactly this spelling, because naming the directory is what makes it explicit; and `--work-tree <dir>` makes git compare tracked paths against another directory, which prints a file outside this checkout as -C does; and `--shallow-file <file>` reads that file as the shallow list and quotes its first line back, so `git --shallow-file .env log -1` prints a .env line. So -c, -C, --config-env, --exec-path, --git-dir, --bare, --work-tree and --shallow-file are refused between the name and the subcommand rather than stepped over. --namespace, --super-prefix and --attr-source only rename what git reports and are still stepped over.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GLOB_MSG='blocked: bash expands a glob before git sees the words, so one word here is several operands at git and the operand scan never reaches the count it refuses at: `git diff /home/<user>/.ssh/*` is a single word to this gate and two operands to git, which prints the file. "A glob cannot leave the working directory" is no reason to expand it and check the result either, because the Read(...) deny rules this gate stands in front of name paths inside the checkout -- ./cosign.key, ./.env, **/*.pem. So a `*`, `?` or `[` bash would expand in a word of a git invocation is refused rather than expanded, for the reason the brace and $ rules give: expanding correctly means reimplementing bash in a hook. Quote the pathspec (`git diff -- '"'"'*.md'"'"'`), which is git'"'"'s own glob and is matched against repository content rather than the filesystem, or write the paths out.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
HEREDOC_CONTEXT_MSG='blocked: a `<<` here stands inside `(( ... ))` or on a line after a `$` or a backtick, where bash may read it as something other than a here-document: inside `(( y = 1 <<E ))` it is a left shift, and inside `${...}` or `$'"'"'...'"'"'` it is text. Read as a here-document, the line `E` ended a body bash never opened, and the quote state this gate reset there let a `'"'"'` on a later line hide `git log --output=x -1` while bash ran it. So such a `<<` is refused when more lines follow it. Put the here-document on a line of its own, outside any arithmetic, substitution or expansion.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
HEREDOC_BODY_MSG='blocked: the body of a here-document with an unquoted delimiter holds both a quote mark and a command substitution (`$(...)` or a backtick). Bash reads the quote marks of such a body as text and still runs the substitution, so `git log -1 <<EOF`, `echo it'"'"'s`, `x $(git diff --src-prefix='"'"'x|'"'"' /dev/null .env >&2)`, `it'"'"'s`, `EOF` printed .env, while this gate cannot read the body both as text and as shell at once: as text the quoted `|` splits the diff from its operands, and as shell the two apostrophes pair up and hide it. Quote the delimiter (`<<'"'"'EOF'"'"'`) so bash expands nothing in the body, or run the substitution outside the here-document.'

# shellcheck disable=SC2016 # the backticks and $(...) are named to the reader
UNENDED_SUBST_MSG='blocked: a `$(...)` inside double quotes has no end this gate can find -- a `case` inside it closes its patterns with a `)` that is not modelled, or the `(` is never closed -- and git or an allow-listed command is named after it opens. A quote mark in there can hide that command from the rest of the reading. Run the commands separately, or move the `case` out of the double quotes.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
NESTED_QUOTE_MSG='blocked: a `${ }` inside double quotes holds quotes of its own: inner double quotes around a quote mark, an operator or a `#`, or inner single quotes around a double quote or a brace, and the command names git or an allow-listed command. Bash nests those quotes and this gate pairs them flat, so a command can be hidden from it. Set the value in a variable first, or run the commands separately.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
ANSI_END_MSG='blocked: a `$'"'"'...'"'"'` holds an escaped quote mark, and the command also has a backtick, or a `)#` and a new line. Inside a backtick substitution or a comment bash can end that string where this gate reads on, so a command can be hidden from it. Write the text without `\'"'"'`, use `$(...)` for a substitution, or run the commands separately.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
GATED_ENV_MSG='blocked: an assignment before a command (`NAME=value cmd ...`) is an environment the command runs under rather than a word of it, and for the commands this gate covers that environment changes what runs or where it goes. A git invocation carries both primitives refused elsewhere here: `GIT_EXTERNAL_DIFF=prog git diff HEAD~1 HEAD` runs prog once per changed path, `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=diff.external GIT_CONFIG_VALUE_0=prog` reaches that same driver under another name, `PATH=dir git diff HEAD` runs a different git, and `GIT_DIR` and `GIT_INDEX_FILE` re-point the repository the operand scan was reasoning about -- each of them from a string the allow rows match on their `git diff` prefix. The other allow-listed families are the same: `GH_HOST=other gh pr list` and `GH_CONFIG_DIR=dir gh run view 1` send the token somewhere else. A deny list of variable names is the wrong shape for this, since it would have to track git'"'"'s own environment as git grows it. Run the command without the assignment.'

# Fail closed. This gate stands in front of the pre-approved commands that can
# read a denied path, so a missing dependency must not quietly disable it:
# AGENTS.md section 0 rule 1 says a fail-closed check is never weakened to make
# something pass, and a hook that lets calls through uninspected when jq is
# absent is exactly that weakening, applied by accident.
command -v jq >/dev/null 2>&1 ||
  refuse 'blocked: this PreToolUse hook needs jq to inspect the command and jq is not on PATH. It gates the pre-approved commands that can read a denied path, so it refuses rather than letting calls through uninspected. Install jq.'

payload="$(cat)"
command_string="$(printf '%s' "${payload}" | jq -r '.tool_input.command // empty')" ||
  refuse 'blocked: this PreToolUse hook could not parse the tool payload as JSON, so it cannot tell whether the call reads a denied path. It refuses rather than letting the call through uninspected.'

[[ -n "${command_string}" ]] || exit 0
# The directory the Bash tool will run the string in: the payload's `cwd`,
# which it keeps from an earlier call, or this process's own when there is
# none. A `cwd` that cannot be entered is kept as written, so it counts as
# outside. Read before the `cd` below.
payload_cwd="$(printf '%s' "${payload}" | jq -r '.cwd // empty')"
if [[ -n "${payload_cwd}" ]]; then
  session_dir="$(CDPATH='' cd -P -- "${payload_cwd}" 2>/dev/null && pwd -P)" ||
    session_dir="${payload_cwd}"
else
  session_dir="$(pwd -P)"
fi
project_dir="$(CDPATH='' cd -P -- "${CLAUDE_PROJECT_DIR:-.}" 2>/dev/null && pwd -P)" ||
  project_dir=''
outside_checkout=0
[[ -n "${project_dir}" && "${session_dir}" != "${project_dir}" ]] && outside_checkout=1
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
OUTSIDE_MSG='blocked: this session is outside the checkout, so git and the allow-listed commands may read, write or run files outside the paths this hook can inspect: outside a repository `git diff -- a b` prints both files, `git status` runs the program a foreign repository names in core.fsmonitor, and `python3 tests/run_tests.py` runs whatever tests/run_tests.py stands in that directory. Run the command from the checkout.'

cd "${CLAUDE_PROJECT_DIR:-.}" 2>/dev/null || true

# The shape of every brace expansion bash performs: a `{`, then a `,` or a
# `..` somewhere after it, then a `}` somewhere after that. Bash pairs a `{`
# with the last `}` it can, so `{a},b}` expands (to `a}` and `b}`) and a test
# that closed the brace at the first `}` missed the comma; no nesting or
# matching is tracked here, on purpose, and every refinement toward bash's
# real rule is a chance to disagree with it in some other direction. What
# this never does is call a word literal that bash would rewrite. Git's own
# `HEAD@{1}`, `main@{upstream}`, `@{-1}` and `@{2.days.ago}` have neither
# inside the braces and pass; so does a `{` that never closes, which bash
# leaves alone. `HEAD@{2}..HEAD@{1}` is refused although bash would not
# expand it -- the over-refusal is the safe direction, and BRACE_MSG names
# the `HEAD~2..HEAD~1` spelling. `${VAR}` is refused as well, as a
# runtime-built argument this hook cannot inspect.
#
# It is applied to the word as typed, quotes and backslashes included. A
# quoted comma or operator is still part of the word bash expands --
# `{a",",b}` and `{a';',b}` both become two words -- and a test on the
# quote-stripped spelling, cut at its `;`, saw `{a` and `,b}` and waved both
# through. A fully quoted `"{a,b}"`, which bash leaves alone, is refused as
# the price of that.
brace_would_expand() {
  # shellcheck disable=SC2016 # the literal `${` is what is being looked for
  [[ "$1" == *'${'* || "$1" == *'{'*','*'}'* || "$1" == *'{'*..*'}'* ]]
}

# The command's words as bash would delimit them, split once and read by both
# scans below. Each word is kept in two spellings: as typed, with every quote
# mark and backslash in place, because bash brace-expands exactly that form
# and `brace_would_expand` has to see it; and with the quotes and backslashes
# removed, which is the word git receives and what the operand scan compares.
# Alongside them is what kind of thing each entry is: a `word` of a command, a
# `sep` (an unquoted command separator: `;`, `&`, `&&`, `|`, `||`, `|&`, `(`,
# `)`, a newline, a backtick), or the `target` of a redirection -- and where
# in the command string it starts, so that a command a program would run can
# be cut out of the string as typed (see `read_on_its_own`).
#
# The separators are the only things that end a command, and the list has to
# be exactly bash's, in both directions. An earlier version of this split
# treated every unquoted `&` as a separator and reset the git scope at it, so
# `git log 2>&1 --outpu{t,t}=cosign.pub -1` passed: the `&` in `2>&1` closed
# the scope before the brace was seen, then bash expanded the flag and git
# overwrote the file. The same `&` reset the operand scan, and `git diff 2>&1
# /dev/null ./cosign.key` printed the key with neither operand counted. `>&`,
# `<&`, `&>` and `&>>` are redirections, and so is `>|` (the noclobber form),
# where the `|` is not a pipe. `|&` is a pipe and stays a separator. A `(`
# behind an unquoted `<` or `>` is a process substitution rather than a
# subshell: `git diff <(true) ./cosign.key` hands git a `/dev/fd/N` operand
# this scan never counted, so it is refused in a git invocation as an
# expanding brace is (see `raw_in_git` below) instead of resetting the scope
# at its `(`.
#
# A redirection is `[n]op word` -- an optional descriptor number written hard
# against the operator, one of `<`, `>`, `>>`, `<<`, `<<<`, `<>`, `>&`, `<&`,
# `>|`, `&>`, `&>>`, and the target word. None of it is a word git receives:
# the number is dropped, the target is kept as `target` so that the operand
# scan can skip it, and the operator is kept beside the target in
# `redirects`, because which operator it was decides whether the shell opens
# the target for writing (see `redirection_writes_a_path`). `git diff HEAD
# 2>&1` is a one-operand diff; counting `2` and `1` refused it. A heredoc's
# body lines are read as commands, which can only over-refuse, but a quote
# mark in a body never reaches past the body's end (see `open_heredocs`), and
# a `#` that begins a token reads the rest of its line with its quote marks
# and backslashes as plain text (see the `#` case below).
#
# No real word is ever empty in the as-typed spelling: a typed `""` keeps its
# quotes. An unquoted `\` followed by a newline is a line continuation, which
# bash removes before anything else, and it is removed here.
raw_words=()
words=()
kinds=()
body_flags=()     # per entry: 1 for a word of a here-document body, which is text
in_body=0          # the character being read is inside a body, its closing newline too
redirects=() # the operator, for a `target`; empty for anything else
globs=()     # 1 when the word carries a `*`, `?`, `[` or extglob bash would expand
offsets=()   # where each entry starts in the command string
raw_word=''
raw_start=0 # where the word being read started
raw_glob=0
raw_quote=''
raw_escaped=0
extglob_depth=0 # open parentheses of an extended glob in the word being read
redirect_pending=0 # the next word is the target of a redirection
redirect_op=''     # the operator of that redirection, as typed
after_redirect=0   # the previous unquoted character was `<` or `>`
subst_depth=0      # open `$(` substitutions, whose `)` is not a subshell's
token_start=1      # the next character begins a token, where a `#` opens a comment
escape_token_start=0 # token_start before a backslash, kept across a `\<newline>`
heredoc_delims=()  # delimiter words of the here-documents opened on this line
heredoc_strips=()  # 1 beside a delimiter that `<<-` opened
heredoc_await=0    # `<<- WORD`: the next word is the delimiter
heredoc_strip=0    # the operator being read is `<<-`
heredoc_end=-1     # index of the newline just past the bodies being read, or -1
heredoc_literal=0  # in a body whose quote marks and `#` are plain text
heredoc_rereads=() # text read as plain text that is read again with its quotes
redirect_at=0      # where the redirection operator being read starts
comment_text=0     # in a comment: its quote marks and backslashes are plain text

push_word() {
  raw_words+=("${raw_word}")
  words+=("${raw_word//[\'\"\\]/}")
  kinds+=("$1")
  body_flags+=("${in_body}")
  redirects+=("${2-}")
  globs+=("${raw_glob}")
  offsets+=("${raw_start}")
  raw_word=''
  raw_glob=0
}
end_word() {
  [[ -n "${raw_word}" ]] || return 0
  # The delimiter of a here-document, kept for `open_heredocs`. `<<-` is
  # read as `<<` followed by a word that starts with `-`; a lone `-`
  # (`<<- EOF`) puts the delimiter in the next word.
  if ((heredoc_await)); then
    heredoc_await=0
    heredoc_delims+=("${raw_word}")
    heredoc_strips+=(1)
  elif ((redirect_pending && !comment_text)) && [[ "${redirect_op}" == '<<' ]]; then
    heredoc_context_check
    if ((!heredoc_strip)); then
      heredoc_delims+=("${raw_word}")
      heredoc_strips+=(0)
    elif [[ "${raw_word}" == '-' ]]; then
      heredoc_await=1
    else
      heredoc_delims+=("${raw_word#-}")
      heredoc_strips+=(1)
    fi
  fi
  if ((redirect_pending)); then
    push_word target "${redirect_op}"
    redirect_pending=0
    redirect_op=''
  else
    push_word word
  fi
}
# A `<<` bash may not read as a here-document. Inside `(( ... ))` (and
# `$(( ... ))`, `for (( ... ))`) it is a left shift, and on a line after a `$`
# or a backtick it may be inside `${...}`, `$'...'` or a substitution this
# reader splits differently from bash. Read as a here-document, `(( y = 1 <<E
# ))`, `echo 'x`, `E`, `' ; git log --output=x -1` ended a body at the line
# `E` that bash never opened, the quote state was reset there, and the `'` of
# the last line opened a quote that hid the write bash ran. So such a `<<` is
# refused when lines follow it, which is where a body would be; on its own line
# it opens nothing either way. Inside a body (`heredoc_end` set) a `<<` is
# text. The same caution as atomic-image-builder's
# `drop_quoted_heredoc_bodies`, which cuts no body after `((`, a paren, a
# quote or a `$`.
heredoc_context_check() {
  local before="${command_string:0:redirect_at}" line rest opens closes
  ((heredoc_end < 0)) || return 0
  [[ "${command_string:i}" == *$'\n'* ]] || return 0
  line="${before##*$'\n'}"
  rest="${before//\(\(/}"
  opens=$(((${#before} - ${#rest}) / 2))
  rest="${before//\)\)/}"
  closes=$(((${#before} - ${#rest}) / 2))
  if ((opens > closes)) || [[ "${line}" == *[\$\`]* ]]; then
    refuse "${HEREDOC_CONTEXT_MSG}"
  fi
  return 0
}
push_sep() {
  end_word
  raw_words+=('')
  words+=("$1")
  kinds+=(sep)
  body_flags+=($((heredoc_end >= 0)))
  redirects+=('')
  globs+=(0)
  offsets+=("${i}")
  redirect_pending=0
  redirect_op=''
  heredoc_await=0
}

# Finds where the bodies of the here-documents opened on the line just read
# end, with `i` at the newline that ends the line. Bash reads a body as text,
# not as shell: an apostrophe there opens no quote, and with an unquoted
# delimiter a `#` hides no `$(...)`. Read as more shell, the apostrophe of
# `it's` in a body opened a quote that ran to the end of the string and hid
# every command after the body, so `git log -1 <<EOF`, a body line `it's`,
# `EOF` and then `git log --output=x -1` wrote the file. So the quote state is
# dropped where the bodies end. Inside a body with a quoted delimiter quotes
# are read as before, because `bash <<'EOF'` runs it as a script. In a body
# bash expands, or one whose end is not certain, quote marks and `#` are plain
# text, so nothing in it is hidden, while a `$(...)` or a backtick in it is
# still split as the command bash runs. The end is not certain when no line is
# the delimiter or a line before it is the delimiter followed by the paren or
# backtick that closes a substitution. A shift `<<` inside `(( ... ))` is not
# read as one at all when lines follow it: it is refused (see
# `heredoc_context_check`).
#
# Plain text splits at an operator that quotes would hold: in a body with no
# delimiter line, `git diff --src-prefix='x|' /dev/null .env` ended at the
# `|` and lost its operands. So whatever is read as plain text is read again,
# with its quotes, as a command of its own (see `heredoc_rereads` at the end
# of this file): the body when its end is certain, and otherwise all that
# follows the line, and all that follows each delimiter a substitution may
# have closed. The same approach as arch-bootc's gate (arch-bootc#732). A body
# bash expands that holds both a quote mark and a substitution is refused
# rather than read either way (see `HEREDOC_BODY_MSG`).
open_heredocs() {
  local n=0 k delim line found joined quoted body_start body
  local -a lines
  mapfile -t lines <<<"${command_string:i+1}"
  heredoc_end="${i}"
  for ((k = 0; k < ${#heredoc_delims[@]}; k++)); do
    delim="${heredoc_delims[k]}"
    quoted=0
    [[ "${delim}" == *[\'\"\\]* ]] && quoted=1
    ((quoted)) || heredoc_literal=1
    delim="${delim//[\'\"\\]/}"
    found=0
    joined=0
    body_start=$((heredoc_end + 1))
    while ((!found && n < ${#lines[@]})); do
      line="${lines[n]}"
      n=$((n + 1))
      heredoc_end=$((heredoc_end + 1 + ${#line}))
      if ((heredoc_strips[k])); then
        line="${line#"${line%%[!$'\t']*}"}"
      fi
      if ((joined)); then
        :
      elif [[ "${line}" == "${delim}" ]]; then
        found=1
      elif [[ "${line}" == "${delim}"[\)\`]* ]]; then
        heredoc_literal=1
        heredoc_rereads+=("${line#"${delim}"}${command_string:heredoc_end}")
      fi
      # Bash removes a backslash-newline from a body it expands, so the next
      # line is not a line of its own there and cannot be the delimiter.
      joined=0
      if ((!quoted)) && [[ "${line}" =~ (\\+)$ ]] && ((${#BASH_REMATCH[1]} % 2)); then
        joined=1
      fi
    done
    body=''
    if ((!found)); then
      heredoc_literal=1
      body="${command_string:body_start}"
    elif ((!quoted)); then
      body="${command_string:body_start:heredoc_end-body_start}"
    fi
    [[ -n "${body}" ]] && heredoc_rereads+=("${body}")
    # A body bash expands, with a quote mark and a substitution in it: read
    # as text, a quoted `|` in the substitution splits it from its operands,
    # and read again with its quotes, an apostrophe of the text pairs with
    # one in the substitution and hides it. Neither reading is bash's, so it
    # is refused (see `HEREDOC_BODY_MSG`).
    if ((!quoted)) && [[ "${body}" == *[\'\"]* ]] && [[ "${body}" == *'$('* || "${body}" == *'`'* ]]; then
      refuse "${HEREDOC_BODY_MSG}"
    fi
  done
}

# A `$(...)` or a backtick inside double quotes. Bash runs it, but the split
# below keeps it as letters of one word, so no scan sees the command inside:
# `echo "$(git log --output=x -1)"` wrote x. Its body is cut out here and
# read as a command of its own at the end of this file.
quoted_bodies=()  # the bodies to read
quoted_unended=() # the text after each one with no end found
quoted_starts=()  # where in the string each body to read starts
quoted_end=-1     # index of the character that closes the one being passed
quoted_resync=0   # 1 until the state of the split is checked there
quoted_extglob=0  # extglob_depth where that substitution opened
quoted_heredoc='' # the here-document and redirection state where it opened

# The index of the `)` that closes a `(` whose contents start at $1, in
# `match_end`. Quotes, `${...}`, backticks, comments and here-documents are
# stepped over as bash reads them inside a substitution. Fails when there is
# none, or when a `case` stands inside, whose patterns close with a `)` that
# this does not model.
matching_paren() {
  local k c two top line delim stack='$' boundary=1 was word='' strip
  local -a delims=()
  for ((k = $1; k < ${#command_string}; k++)); do
    c="${command_string:k:1}"
    two="${command_string:k:2}"
    top="${stack: -1}"
    was="${boundary}"
    boundary=0
    if [[ "${c}" == $'\\' ]]; then
      k=$((k + 1))
      # A line continuation joins the lines, so the boundary carries over.
      [[ "${two}" == $'\\\n' ]] && boundary="${was}"
      continue
    fi
    if [[ "${c}" == '`' ]]; then
      if [[ "${top}" == '`' ]]; then stack="${stack%?}"; else stack+='`'; fi
      continue
    fi
    [[ "${top}" == '`' ]] && continue
    if [[ "${two}" == '$(' ]]; then
      stack+='$'
      boundary=1
      k=$((k + 1))
      continue
    fi
    if [[ "${two}" == '${' ]]; then
      stack+='{'
      k=$((k + 1))
      continue
    fi
    if [[ "${c}" == '"' ]]; then
      if [[ "${top}" == '"' ]]; then stack="${stack%?}"; else stack+='"'; fi
      continue
    fi
    [[ "${top}" == '"' ]] && continue
    if [[ "${two}" == "\$'" ]]; then
      for ((k = k + 2; k < ${#command_string}; k++)); do
        c="${command_string:k:1}"
        [[ "${c}" == "'" ]] && break
        [[ "${c}" == $'\\' ]] && k=$((k + 1))
      done
      continue
    fi
    if [[ "${c}" == "'" ]]; then
      for ((k = k + 1; k < ${#command_string}; k++)); do
        [[ "${command_string:k:1}" == "'" ]] && break
      done
      continue
    fi
    if [[ "${top}" == '{' ]]; then
      [[ "${c}" == '}' ]] && stack="${stack%?}"
      continue
    fi
    word="${command_string:k:32}"
    word="${word//$'\\\n'/}"
    if ((was)) && [[ "${word}" == case[[:space:]]* ]]; then
      return 1
    fi
    case "${c}" in
    '(')
      stack+='('
      boundary=1
      ;;
    ')')
      # A `#` after a subshell's `)` starts a comment; after a
      # substitution's it is part of the word.
      [[ "${top}" == '(' ]] && boundary=1
      stack="${stack%?}"
      if [[ -z "${stack}" ]]; then
        match_end=${k}
        return 0
      fi
      ;;
    ' ' | $'\t' | ';' | '&' | '|') boundary=1 ;;
    '#')
      if ((was)); then
        while ((k + 1 < ${#command_string})) && [[ "${command_string:k+1:1}" != $'\n' ]]; do
          k=$((k + 1))
        done
      fi
      ;;
    '<')
      if [[ "${command_string:k:3}" == '<<<' ]]; then
        k=$((k + 2))
      elif [[ "${two}" == '<<' ]]; then
        line="${command_string:k+2}"
        line="${line%%$'\n'*}"
        strip=''
        [[ "${line}" == -* ]] && strip='-'
        line="${line#-}"
        line="${line#"${line%%[![:blank:]]*}"}"
        word="${line%%[[:space:];&|()<>]*}"
        [[ -n "${word}" ]] && delims+=("${strip:-=}${word//[\'\"\\]/}")
        k=$((k + 1))
      fi
      ;;
    $'\n')
      boundary=1
      for delim in "${delims[@]+"${delims[@]}"}"; do
        strip="${delim:0:1}"
        delim="${delim:1}"
        while ((k + 1 < ${#command_string})); do
          line="${command_string:k+1}"
          line="${line%%$'\n'*}"
          word="${line}"
          [[ "${strip}" == '-' ]] && word="${word#"${word%%[!$'\t']*}"}"
          if [[ "${word}" == "${delim}"')'* ]]; then
            k=$((k + ${#line} - ${#word} + ${#delim}))
            break
          fi
          k=$((k + 1 + ${#line}))
          [[ "${word}" == "${delim}" ]] && break
        done
      done
      delims=()
      ;;
    *) ;;
    esac
  done
  return 1
}

# The substitution that opens at $1, inside double quotes.
quoted_substitution() {
  local k c body=''
  if [[ "${command_string:$1:1}" == '`' ]]; then
    for ((k = $1 + 1; k < ${#command_string}; k++)); do
      c="${command_string:k:1}"
      [[ "${c}" == '`' ]] && break
      if [[ "${c}" == $'\\' ]]; then
        k=$((k + 1))
        c="${command_string:k:1}"
        # shellcheck disable=SC1003 # a literal backslash is one of the three
        [[ "${c}" == '`' || "${c}" == '"' || "${c}" == '$' || "${c}" == '\' ]] || body+=$'\\'
      fi
      body+="${c}"
    done
    quoted_bodies+=("${body}")
    quoted_starts+=("$1")
    quoted_end=${k}
  elif matching_paren "$(($1 + 2))"; then
    k=${match_end}
    # `$((...))` is arithmetic: its text is no command, and a substitution
    # inside it is found on its own as the split reaches it.
    if [[ "${command_string:$1+2:1}" == '(' ]] && matching_paren "$(($1 + 3))" &&
      ((match_end == k - 1)); then
      return 0
    fi
    quoted_bodies+=("${command_string:$1+2:k-$1-2}")
    quoted_starts+=("$1")
    quoted_end=${k}
  else
    # No end found, so there is no place to check that the split is back in
    # quotes, and a quote mark inside can hide every later command from it.
    # Refused at the end of this file when the rest names a checked command.
    quoted_unended+=("${command_string:$1+2}")
    return 0
  fi
  quoted_resync=1
}

# Inside `"${ }"` bash nests quotes: in `"${y:-"'"}"` the `'` is text of an
# inner string. The split below pairs the double quotes flat, so it reads that
# inner string as unquoted, where a quote mark can hide every later command
# and an operator or a `#` can cut one in two. A `'...'` that holds a `"` or a
# brace misleads it the same way, and so does a `$'...'`, which a `\'` does
# not close. This reads the expansion whose `${` is at $1 with the quotes
# nested, leaving its last index in `brace_end`. Succeeds when the two
# readings may differ like that. With no end found bash runs none of it, so
# that is not counted.
brace_end=-1
nested_quote_misleads() {
  local j k c stack='{' run differs=0
  for ((k = $1 + 2; k < ${#command_string}; k++)); do
    c="${command_string:k:1}"
    if [[ "${c}" == $'\\' ]]; then
      k=$((k + 1))
    elif [[ "${command_string:k:2}" == '${' ]]; then
      stack+='{'
      k=$((k + 1))
    elif [[ "${command_string:k:2}" == '$(' ]]; then
      matching_paren "$((k + 2))" || return "$((!differs))"
      k=${match_end}
    elif [[ "${c}" == '`' ]]; then
      for ((k = k + 1; k < ${#command_string}; k++)); do
        [[ "${command_string:k:1}" == '`' ]] && break
        [[ "${command_string:k:1}" == $'\\' ]] && k=$((k + 1))
      done
    elif [[ "${c}" == '"' ]]; then
      if [[ "${stack: -1}" == '"' ]]; then stack="${stack%?}"; else stack+='"'; fi
    elif [[ "${stack: -1}" == '"' ]]; then
      [[ "${c}" == [\;\&\|\<\>\(\)\#\'$'\n'] ]] && differs=1
    elif [[ "${command_string:k:2}" == '$$' ]]; then
      k=$((k + 1)) # the process id: a quote after it is an ordinary one
    elif [[ "${command_string:k:2}" == "\$'" ]]; then
      # In `$'..'` a backslash escapes, so `\'` does not close it.
      for ((j = k + 2; j < ${#command_string}; j++)); do
        [[ "${command_string:j:1}" == "'" ]] && break
        [[ "${command_string:j:1}" == $'\\' ]] && j=$((j + 1))
      done
      run="${command_string:k+2:j-k-2}"
      [[ "${run}" == *[\"\{\}]* ]] && return 0
      k=${j}
    elif [[ "${c}" == "'" ]]; then
      run="${command_string:k+1}"
      if [[ "${run}" == *"'"* ]]; then
        run="${run%%\'*}"
        [[ "${run}" == *[\"\{\}]* ]] && return 0
        # Go on after the partner, so a closing quote is not read as an opener.
        k=$((k + ${#run} + 1))
      fi
    elif [[ "${c}" == '}' ]]; then
      stack="${stack%?}"
      if [[ -z "${stack}" ]]; then
        brace_end=${k}
        return "$((!differs))"
      fi
    fi
  done
  return 1
}
# The `$'...'` whose quote is at $1. A `\'` carries it past the point where a
# plain `'...'` ends. Bash does not always follow: a backtick substitution ends
# at the next backtick, and a comment (here one after a `)`, which the split
# does not read as a comment) ends at its line, whatever quote is open there.
# From there the quote marks pair differently for bash, in this string or a
# later one. Where either starts is not read, so a backtick anywhere, or a
# `)#` and a new line, refuses the command.
check_ansi_end() {
  local k c joined escaped_quote=0
  for ((k = $1 + 1; k < ${#command_string}; k++)); do
    c="${command_string:k:1}"
    [[ "${c}" == "'" ]] && break
    if [[ "${c}" == $'\\' ]]; then
      k=$((k + 1))
      [[ "${command_string:k:1}" == "'" ]] && escaped_quote=1
    fi
  done
  ((escaped_quote)) || return 0
  joined="${command_string//$'\\\n'/}"
  if [[ "${joined}" == *'`'* ]] || [[ "${joined}" == *')#'* && "${joined}" == *$'\n'* ]]; then
    refuse "${ANSI_END_MSG}"
  fi
}
nested_quote_seen=0 # refused at the end when the string names a checked command
# An arithmetic expansion assigns in the current shell like `let`, and the
# split never reads it in two places: inside double quotes (`"$((HOME=1))"`)
# its text is letters of one word, and the older `$[ ]` spelling
# (`$[ PATH=1 ]`) has no separator at all. So the text of every `$(( ))` and
# `$[ ]` outside single quotes is kept here and read for those names at the
# end of this file.
arith_texts=()
# The names a `{name}>` redirection assigns a descriptor number to, which is
# an assignment in the current shell like any other: `exec {HOME}>/dev/null`
# sets HOME to a number. Read at the end of this file.
descriptor_names=()
# The text of the arithmetic expansion whose `$` is at $1, `$(( ))` or `$[ ]`,
# in `arith_text`: up to its end, stepping over quotes and substitutions as
# bash does, or the rest of the string when no end is found, which can only
# read more. A `]` inside `$(...)` does not end a `$[`.
arith_text=''
arith_text_at() {
  local k c dq=0 open=1
  if [[ "${command_string:$1:2}" == '$(' ]]; then
    if matching_paren "$(($1 + 2))"; then
      arith_text="${command_string:$1+2:match_end-$1-2}"
    else
      arith_text="${command_string:$1+2}"
    fi
    return 0
  fi
  for ((k = $1 + 2; k < ${#command_string}; k++)); do
    c="${command_string:k:1}"
    if [[ "${c}" == $'\\' ]]; then
      k=$((k + 1))
    elif [[ "${command_string:k:2}" == '$(' ]]; then
      matching_paren "$((k + 2))" || break
      k=${match_end}
    elif [[ "${c}" == '`' ]]; then
      for ((k = k + 1; k < ${#command_string}; k++)); do
        [[ "${command_string:k:1}" == '`' ]] && break
        [[ "${command_string:k:1}" == $'\\' ]] && k=$((k + 1))
      done
    elif [[ "${c}" == '"' ]]; then
      dq=$((!dq))
    elif ((dq)); then
      continue
    elif [[ "${command_string:k:2}" == "\$'" ]]; then
      for ((k = k + 2; k < ${#command_string}; k++)); do
        [[ "${command_string:k:1}" == "'" ]] && break
        [[ "${command_string:k:1}" == $'\\' ]] && k=$((k + 1))
      done
    elif [[ "${c}" == "'" ]]; then
      for ((k = k + 1; k < ${#command_string}; k++)); do
        [[ "${command_string:k:1}" == "'" ]] && break
      done
    elif [[ "${c}" == '[' ]]; then
      open=$((open + 1))
    elif [[ "${c}" == ']' ]]; then
      open=$((open - 1))
      if ((open == 0)); then
        arith_text="${command_string:$1+2:k-$1-2}"
        return 0
      fi
    fi
  done
  arith_text="${command_string:$1+2}"
}
# The offset and length of a substring expansion, `${x:OFFSET}` and
# `${x:OFFSET:LENGTH}`, are arithmetic bash evaluates in the current shell, so
# `y="${x:HOME=1}"` sets HOME as surely as `$((HOME=1))` does. For a `${` at
# $1 that opens one, the text after the first `:` up to the `}` that closes the
# expansion is left in `substring_text`, or the rest of the string when none
# does, which can only read more. A `:` followed by `-`, `=`, `?` or `+` is a
# default-value operator, not an offset, and is not read.
substring_text=''
substring_text_at() {
  local rest="${command_string:$1}" k depth=1
  [[ "${rest}" =~ ^\$\{!?([A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*?\$#!-])(\[[^]]*\])?:([^-=?+]|$) ]] || return 1
  rest="${rest:${#BASH_REMATCH[0]}-${#BASH_REMATCH[3]}}"
  for ((k = 0; k < ${#rest}; k++)); do
    case "${rest:k:1}" in
    '{') ((depth++)) ;;
    '}') ((--depth)) || break ;;
    *) ;;
    esac
  done
  substring_text="${rest:0:k}"
}
# The last unquoted, unescaped `$` and the run of them it ends. A `'` right
# after an odd run opens `$'...'`; after an even one it is an ordinary quote,
# since `$$` is the process id.
dollar_end=-2
dollar_run=''
raw_ansi='' # 1 inside `$'...'`, where a backslash escapes the next character

for ((i = 0; i < ${#command_string}; i++)); do
  ch="${command_string:i:1}"
  next="${command_string:i+1:1}"
  in_body=$((heredoc_end >= 0))
  # The end of the here-document bodies: whatever quote a body opened, and
  # the plain-text reading of a body bash expands, stop here.
  if ((i == heredoc_end)); then
    raw_quote=''
    raw_escaped=0
    extglob_depth=0
    heredoc_literal=0
    heredoc_end=-1
    heredoc_delims=() # a `<<` in a body is text of it
    heredoc_strips=()
  fi
  [[ -n "${raw_word}" ]] || raw_start=${i}
  prev_redirect="${after_redirect}"
  after_redirect=0
  prev_token_start="${token_start}"
  token_start=0
  if ((raw_escaped)); then
    raw_escaped=0
    if [[ "${ch}" == $'\n' ]]; then
      raw_word="${raw_word%\\}"
      # A line continuation joins the lines: what follows starts a token
      # exactly when what preceded the backslash did.
      token_start="${escape_token_start}"
      # It joins a run of `$` too: `$`, the continuation, `$'` is `$$'`.
      ((dollar_end == i - 2)) && dollar_end=${i}
    else
      raw_word+="${ch}"
    fi
    continue
  fi
  # A command inside an extended glob. Bash expands the pattern before it
  # matches it, so `x@(a|$(cat .env))` runs `cat .env`. A `$(` or a backtick
  # there runs unquoted or in double quotes, and a `<(` or `>(` runs
  # unquoted. The reader below keeps the pattern as the letters of one word,
  # so none of these reaches the substitution handling that splits its body
  # as a command. They are refused rather than split: a command inside a
  # glob has no use worth a second reader.
  if ((extglob_depth)) && [[ "${raw_quote}" != "'" ]]; then
    if [[ "${ch}" == '`' || "${ch}${next}" == '$(' ]] ||
      [[ -z "${raw_quote}" && "${ch}" == [\<\>] && "${next}" == '(' ]]; then
      refuse "${EXTGLOB_SUBST_MSG}"
    fi
  fi
  # The split reads the quotes inside a quoted substitution as if they were
  # outside it, so `"$(echo '"')"` left it in the wrong state, with every
  # later command hidden in a quote bash never opened. A `@(` read that way
  # leaves an extended glob open instead, and later commands become letters of
  # one word. A `<<` read that way leaves a here-document pending: the split
  # opens a body bash never opened at the next newline and resets its quote
  # state where that body ends, while bash is still inside a quoted string. A
  # `<<` whose delimiter word is still to come adds that body only later.
  # When the split is not back in double quotes at the same glob depth,
  # here-document and redirection state where the substitution ends, the rest is read again
  # from there as quoted text.
  if ((quoted_resync && i >= quoted_end)); then
    quoted_resync=0
    [[ "${raw_quote}" == '"' ]] && ((extglob_depth == quoted_extglob)) &&
      [[ "${#heredoc_delims[@]} ${heredoc_await} ${heredoc_end} ${redirect_pending} ${redirect_op}" == "${quoted_heredoc}" ]] ||
      { quoted_bodies+=("echo \"${command_string:quoted_end+1}"); quoted_starts+=("$((quoted_end + 1))"); }
  fi
  if [[ "${raw_quote}" == '"' ]] && ((i > quoted_end)) &&
    [[ "${ch}" == '`' || "${ch}${next}" == '$(' ]]; then
    quoted_extglob=${extglob_depth}
    quoted_heredoc="${#heredoc_delims[@]} ${heredoc_await} ${heredoc_end} ${redirect_pending} ${redirect_op}"
    quoted_substitution "${i}"
  fi
  if [[ "${raw_quote}" == '"' && "${ch}${next}" == '${' ]] && ((i > brace_end)); then
    nested_quote_misleads "${i}" && nested_quote_seen=1
  fi
  if [[ "${raw_quote}" != "'" ]] && [[ "${command_string:i:3}" == '$((' || "${ch}${next}" == '$[' ]]; then
    arith_text_at "${i}"
    arith_texts+=("${arith_text}")
  fi
  # shellcheck disable=SC2016 # the literal `${` is what is being looked for
  if [[ "${raw_quote}" != "'" && "${ch}${next}" == '${' ]] && substring_text_at "${i}"; then
    arith_texts+=("${substring_text}")
  fi
  if [[ -n "${raw_quote}" ]]; then
    raw_word+="${ch}"
    if [[ "${ch}" == "${raw_quote}" ]]; then
      raw_quote=''
    elif [[ "${ch}" == $'\\' && ("${raw_quote}" == '"' || "${raw_ansi}" == 1) ]]; then
      raw_escaped=1
      escape_token_start=0
    fi
    continue
  fi
  # An extended glob. With `shopt -s extglob` -- one line of the command can
  # set it for the next -- bash reads `@(`, `?(`, `*(`, `+(` and `!(` as the
  # start of a pattern inside the word, up to the matching `)`, spaces and
  # all, so `/usr/bin/g@(i)t` is one word that runs git. Split at the `(` it
  # read as a word ending in `@` and a subshell, and neither half was a name
  # this gate checks. It is kept as one word here and marked as a glob.
  # Without extglob the same text is a syntax error and nothing runs, except
  # `!(cmd)` in command position, which is then a negated subshell; that one
  # is refused as a name (write `! (cmd)`).
  if ((extglob_depth)); then
    case "${ch}" in
    $'\\' | "'" | '"') ;;
    *)
      raw_word+="${ch}"
      if [[ "${ch}" == '(' ]]; then
        ((extglob_depth++))
      elif [[ "${ch}" == ')' ]]; then
        ((extglob_depth--))
      fi
      continue
      ;;
    esac
  elif ((!comment_text)) && [[ "${ch}" == '(' && "${raw_word}" == *[@?*+!] && "${raw_word}" != *$'\\'[@?*+!] ]]; then
    # In a comment, `@(` opens no pattern: kept open, it would run on past
    # the newline that ends the comment and hide the next line.
    extglob_depth=1
    raw_glob=1
    raw_word+="${ch}"
    continue
  fi
  case "${ch}" in
  $'\\')
    # In a comment a backslash escapes nothing, and one at its end joins no
    # line: the newline still ends the comment.
    ((comment_text)) || raw_escaped=1
    escape_token_start="${prev_token_start}"
    raw_word+="${ch}"
    ;;
  "'" | '"')
    # Plain text in a here-document body bash expands or in a comment, and
    # no part of a word.
    if ((!heredoc_literal && !comment_text)); then
      raw_quote="${ch}"
      raw_word+="${ch}"
      # `$'...'`: a backslash escapes there, so `$'\''` is one quote mark
      # and the string ends after it. Read as `'...'`, it ended at the `\'`
      # and the next `'` opened a string that hid the commands after it.
      raw_ansi=''
      if [[ "${ch}" == "'" ]] && ((dollar_end == i - 1 && ${#dollar_run} % 2 == 1)); then
        raw_ansi=1
        check_ansi_end "${i}"
      fi
    fi
    ;;
  ' ' | $'\t')
    end_word
    token_start=1
    ;;
  '<' | '>')
    # `2>` and `10<`: the digits are the descriptor, not a word, and so is
    # bash's `{name}>` form, which allocates a descriptor into the variable.
    # The `{name}` form assigns the descriptor's number to the name, in this
    # shell, so the name is kept for the check at the end of this file.
    if ((!redirect_pending)) && [[ "${raw_word}" =~ ^([0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\})$ ]]; then
      [[ "${raw_word}" == '{'* ]] && descriptor_names+=("${raw_word:1:${#raw_word}-2}")
      raw_word=''
      raw_glob=0
    else
      end_word
    fi
    if [[ "${next}" == '(' ]]; then
      # Process substitution. Kept as a word spelled `<(` or `>(` so the
      # brace scan can refuse it inside a git invocation; its body is a
      # command of its own and is split as one.
      raw_start=${i}
      raw_word="${ch}("
      push_word word
      ((i++))
      push_sep '('
      token_start=1
      continue
    fi
    # A second `>` or `<` while the target is still to come extends the
    # operator (`>>`, `<<`, `<<<`, `<>`); after a target it opens a new one
    # (`>x>y`), and `end_word` above has already emptied `redirect_op`.
    [[ -n "${redirect_op}" ]] || redirect_at=${i}
    redirect_op+="${ch}"
    redirect_pending=1
    after_redirect=1
    # `<<-`: the `-` is read into the delimiter word, and `end_word` strips it.
    heredoc_strip=0
    [[ "${next}" == '-' ]] && heredoc_strip=1
    ;;
  '&')
    if ((prev_redirect)); then
      redirect_op+='&' # `>&` or `<&`: the operator continues and its target follows.
    elif [[ "${next}" == '>' ]]; then
      end_word # `&>` and `&>>`: the `>` that follows opens the redirection.
      redirect_op='&'
    else
      push_sep '&'
      token_start=1
    fi
    ;;
  '|')
    if ((prev_redirect)); then
      redirect_op+='|' # `>|`: noclobber redirection, not a pipe.
    else
      push_sep '|'
      token_start=1
    fi
    ;;
  $'\n')
    # The comment ends here, after the word it was reading: a `# <<E` opens
    # no here-document.
    push_sep ';'
    comment_text=0
    token_start=1
    ((${#heredoc_delims[@]} && heredoc_end < 0)) && open_heredocs
    ;;
  '#')
    # A `#` that begins a token starts a comment, which bash drops through
    # the end of the line: an apostrophe, a double quote or a backslash in
    # it is comment text and opens nothing, so `git log -1 # it's the last
    # one`, a newline and `git log --output=x -1` runs both lines. Read as a
    # word, that apostrophe opened a quote that ran to the end of the string
    # and hid the write. A token begins at the start of the string, after
    # whitespace, a newline and the operators `;`, `&`, `|` and `(`; a `#`
    # inside a word (`HEAD^#x`, `$#`, `${#x}`), after a closing `)` or
    # backtick (`$(x)#y` is one word), or where a redirection's target is
    # due (`>#x`) is kept as a character of a word, which can only refuse
    # more. In a here-document body bash expands, a `#` is text and hides no
    # `$(...)` after it.
    #
    # The comment is not dropped. Bash starts none in some places this
    # reader cannot tell from a token start: inside `(( ... ))` (`((#)); git
    # log --output=x -1`), inside a backtick substitution (`echo \`true #\`;
    # ...`) and inside `${...}` (`${x# #}`), where it is part of the
    # expression and the rest of the line runs. Dropping the line there let
    # the write after it through. So its text is read as a command of its own
    # with only the quote marks, backslashes, extended globs and
    # here-documents made plain text, which bash ignores in a real comment and
    # which are what could hide a later line. Its words are still checked, so
    # `# git diff /dev/null ./.env` is refused although bash would not run
    # it: the stricter choice of the two (AGENTS.md section 9).
    if ((prev_token_start && !heredoc_literal && !redirect_pending)) && [[ -z "${raw_word}" ]]; then
      # The separator stands just before the `#`, which is the first
      # character of the comment's own command.
      i=$((i - 1))
      push_sep ';'
      i=$((i + 1))
      comment_text=1
    fi
    raw_word+="${ch}"
    ;;
  '(')
    # `$(`: a command substitution, not a subshell. It is a nested command,
    # so it is split as one, but the command around it goes on afterwards:
    # `>$(printf cosign.pub) git diff HEAD` is git's redirection, and a
    # scope that reset at the `(` had forgotten the target by the time it
    # reached `git`. The `$(` and `$)` separators let the scans below save
    # and restore the outer command's state instead of resetting it.
    if [[ "${raw_word}" == *'$' && "${raw_word}" != *'\$' ]]; then
      end_word
      # shellcheck disable=SC2016 # the literal `$(` is the separator's name
      push_sep '$('
      ((subst_depth++))
    else
      push_sep '('
    fi
    token_start=1
    ;;
  ')')
    if ((subst_depth > 0)); then
      ((subst_depth--))
      push_sep '$)'
    else
      push_sep ')'
    fi
    ;;
  ';')
    push_sep ';'
    token_start=1
    ;;
  '`') push_sep '`' ;;
  '*' | '?' | '[')
    # A pathname expansion. Recorded on the way past, where the quoting is
    # still known: the spellings kept above have had their quotes removed,
    # and `'*.md'` is a literal to bash while `*.md` is however many files
    # match.
    raw_glob=1
    raw_word+="${ch}"
    ;;
  *)
    if [[ "${ch}" == '$' ]]; then
      ((dollar_end == i - 1)) || dollar_run=''
      dollar_run+='$'
      dollar_end=${i}
    fi
    raw_word+="${ch}"
    ;;
  esac
done
end_word

# Every scan below looks for a literal `git` word to open its scope, and the
# allow rules in .claude/settings.json match a literal `git diff`/`git log`
# prefix. Both are blind to a command whose *name* is not that word: in
# `git status; G=git; $G diff /dev/null ./cosign.key` the string is allowed
# on its `git status` prefix, `$G` is not the word `git`, so no scope opens
# and the hook exits 0 -- and bash runs the plain-file read (review on
# aurora-zfs-simple#205, the same hook). `$(printf git) diff ...` and a backtick in command position
# are the same thing spelled differently; so are `{,git} diff ...`, which
# bash brace-expands to `git`, and `g?t` or `/usr/bin/g[i]t`, which pathname
# expansion resolves to it; and so is the plain `/usr/bin/git diff ...`,
# which needs no expansion at all. Whether the permission layer would prompt
# for the second command on its own is not this gate's to assume.
#
# So the word that names each command has to be literal, and a literal path
# to git has to count as git. The name is the first word after a separator
# (or of the string) that is not a variable assignment (`FOO=bar git diff
# HEAD` names git) and not a shell keyword that takes a command (`{`, `!`,
# `if`, `then`, `time`, ...). After a wrapper that runs its arguments
# (`command`, `exec`, `env`, `nohup`, `noglob`, `xargs`, `timeout`, ...) the
# name is somewhere among the words that follow, behind options this gate
# does not model -- `command -- $G` -- so every remaining word of that
# command is held to the test. `noglob` is on that list because Claude Code
# steps over it before matching an allow row, so `noglob python3
# tests/run_tests.py >cosign.pub` matched the runner's row: zsh runs the
# command behind it, and bash, which has no `noglob`, opens the redirection
# before it reports the command missing, so the target is truncated either
# way. Each `xargs` stepped over is recorded as well, for the refusal in
# `check_gated_command` below, and its own options are read rather than
# guessed at (`xargs_word_kind`): the first word after them is the command
# it runs, and the words after that command are its arguments. A wrapper is
# stepped over by its bare name or as `/usr/bin/<name>` or `/bin/<name>`;
# any other path to one is refused (`WRAPPER_PATH_MSG`). A word in that
# position carrying a `$`, a backtick, a `*` or `?`, a `[` (other than the
# `[` and `[[` commands themselves), or a brace bash would expand is
# refused, and so is an unquoted backtick opening there, whose output would
# be the name. A literal name whose last path component is `git` is
# rewritten to `git`, so `/usr/bin/git diff` opens every scope that `git
# diff` does. A redirection's target is never the name. One option of
# another wrapper is modelled, because it is not an option but an
# interpreter: `env -S 'git diff /dev/null ./cosign.key'` (GNU and uutils
# `--split-string`) splits its quoted string into a command this scan never
# sees as words, so any `-S`, clustered (`-iS`) or long, after `env` is
# refused outright. `sh -c ...`, `eval` and every other program this scan
# does not step over are read at the end, by `read_on_its_own`.
#
# The cost is a backtick assignment (`X=\`date\``): the split ends the word
# `X=` at the backtick, and the backtick then opens in command position. The
# `$(...)` spelling of the same assignment is not affected. A glob or a `$`
# in an argument after a wrapper (`timeout 60 find . -name '*.sh'`) is
# refused too; without the wrapper it is not.
command_word_pending=1 # the next word of this command may be its name
after_wrapper=0        # a wrapper ran: every remaining word may be the name
command_names=()       # 1 at each index that names, or may name, a command
name_assignments=()    # 1 at each assignment this scan skipped before a name
xargs_words=()         # 1 at each xargs this scan stepped over as a wrapper
chdir_words=()         # 1 at each env option that changes the directory
env_option=''          # an env option word, up to any =
xargs_opts=0           # reading xargs's own options; its command comes next
xargs_value=0          # the next word is the value of an xargs option
xargs_cmd=0            # this word is the command xargs runs
wrapper_name=''
in_backtick=0
array_values=0 # inside `NAME=(`, no word but a quoted substitution seen yet
name_stack=() # the outer command's state, while a `$(...)` is being read
function_name_next=0 # `function` was just read: the next word is the definition's name

# Whether a word in the name position is spelled literally: no `$`, no
# backtick, no glob (an extended one included) and no brace bash would
# expand. `[` and `[[` are commands, not globs.
word_is_literal() {
  local raw="$1" plain="$2"
  [[ "${raw}" == *'$'* || "${raw}" == *'`'* || "${raw}" == *'*'* || "${raw}" == *'?'* ]] && return 1
  [[ "${raw}" == *[@+!]'('* ]] && return 1
  brace_would_expand "${raw}" && return 1
  [[ "${raw}" == *'['* && "${plain}" != '[' && "${plain}" != '[[' ]] && return 1
  return 0
}

# Whether the entry after the `coproc` at $1 is the NAME bash gives the
# coprocess rather than its command: an identifier typed without quotes that
# is not a reserved word, followed by what opens a compound command (`{`, a
# subshell's `(`, `[[`, or `if`, `for`, `while`, `until`, `select`, `case`).
# The same reading as atomic-image-builder's coproc_name() (#1023 there).
coproc_name_is_next() {
  local at=$(($1 + 1))
  ((at + 1 < ${#words[@]})) || return 1
  [[ "${kinds[at]}" == word && "${raw_words[at]}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
  case "${raw_words[at]}" in
  if | then | else | elif | fi | do | done | while | until | for | select | case | 'esac' | in | function | time | coproc) return 1 ;;
  *) ;;
  esac
  if [[ "${kinds[at + 1]}" == sep ]]; then
    [[ "${words[at + 1]}" == '(' ]]
    return
  fi
  case "${raw_words[at + 1]}" in
  '{' | '[[' | if | for | while | until | select | case) return 0 ;;
  *) return 1 ;;
  esac
}
coproc_name_at=-1 # the entry coproc_name_is_next found to be a coprocess's NAME
time_opts_at=-1   # the entry after a `time`, where its `-p` or `--` may stand

is_wrapper() {
  case "$1" in
  command | builtin | exec | env | nohup | nice | noglob | xargs | timeout | stdbuf | sudo | doas) return 0 ;;
  *) return 1 ;;
  esac
}

# How xargs reads one of its own words, GNU and uutils alike: 0 an option
# complete in itself (`-r`, `-0`, `-n1`, `-I{}`, `--null`, `--max-args=1`),
# 1 an option whose value is the next word (`-a FILE`, `-n 1`, `--arg-file
# FILE`), 2 the `--` that ends its options, 3 its command, and 4 an option
# this gate does not model or whose value the two disagree on (`-e`, `-i`,
# `-l`, a bare `--max-lines`), after which every word is held to the name
# test as after any other wrapper.
xargs_word_kind() {
  case "$1" in
  --) return 2 ;;
  --null | --exit | --interactive | --no-run-if-empty | --verbose | --open-tty | --show-limits) return 0 ;;
  --arg-file=* | --delimiter=* | --max-args=* | --max-chars=* | --max-procs=* | --process-slot-var=* | --eof=* | --replace=* | --max-lines=*) return 0 ;;
  --arg-file | --delimiter | --max-args | --max-chars | --max-procs | --process-slot-var) return 1 ;;
  -?*) ;;
  *) return 3 ;;
  esac
  [[ "$1" =~ ^-[0oprtx]+$ ]] && return 0
  [[ "$1" =~ ^-[0oprtx]*[adEILnPs]$ ]] && return 1
  [[ "$1" =~ ^-[0oprtx]*[adEILnPs]. ]] && return 0
  return 4
}

for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep)
    # `NAME=(` with nothing between opens an array assignment. Any other
    # separator, a newline included, ends the reading of its values.
    array_values=0
    function_name_next=0
    # The index test stands on its own: bash expands `${name_assignments[idx
    # - 1]}` before `((...))` reads the `&&`, so with both in one test a `(`
    # that opens the string read element -1 of an empty array and printed
    # `bad array subscript` (#502).
    if [[ "${words[idx]}" == '(' ]] && ((idx > 0)) && ((${name_assignments[idx - 1]:-0})) &&
      [[ "${raw_words[idx - 1]}" == *= ]] &&
      ((offsets[idx] == offsets[idx - 1] + ${#raw_words[idx - 1]})); then
      # Only an array that is a statement of its own: with a command after the
      # `)`, bash hands NAME to that command as an environment variable.
      array_end=$((idx + 1))
      while ((array_end < ${#words[@]})) && [[ "${kinds[array_end]}" != sep ]]; do
        ((array_end++))
      done
      if [[ "${words[array_end]-}" == ')' || "${words[array_end]-}" == '$)' ]] &&
        { ((array_end + 1 >= ${#words[@]})) || [[ "${kinds[array_end + 1]}" == sep ]]; }; then
        array_values=1
      fi
      # Bash does not build an array in front of a command: it hands NAME to
      # that command with the whole `(...)` as its value, so
      # `GIT_EXTERNAL_DIFF=(./x) git diff` runs ./x through sh once per changed
      # path, as the scalar spelling does. Read past the values to the `)` that
      # closes the `(`, a nested `$(...)` or `<(...)` and a newline included,
      # and refuse when a word or a redirection follows it there.
      array_depth=1
      array_end=$((idx + 1))
      while ((array_end < ${#words[@]})); do
        if [[ "${kinds[array_end]}" == sep ]]; then
          # A comment's text is read as a command of its own, so a `)` in it
          # looks like the end of the list while bash ends the list at the
          # real `)` on a later line and still exports the whole text to the
          # command after it: `GIT_EXTERNAL_DIFF=(':)', a newline,
          # `/abs/ev.sh`, a newline, `(:' #)`, a newline, `) git diff HEAD`
          # runs ev.sh. The comment's start is a separator followed by a word
          # that begins with `#`; the depth cannot be trusted past it, so
          # refuse a list that holds one.
          if ((array_end + 1 < ${#words[@]})) && [[ "${kinds[array_end + 1]}" != sep ]] &&
            [[ "${raw_words[array_end + 1]}" == '#'* ]]; then
            refuse "${GATED_ENV_MSG}"
          fi
          # shellcheck disable=SC2016 # the literal `$(` and `$)` are separator names
          case "${words[array_end]}" in
          '(' | '$(') ((array_depth++)) ;;
          ')' | '$)') ((--array_depth == 0)) && break ;;
          *) ;;
          esac
        fi
        ((array_end++))
      done
      if ((array_end + 1 < ${#words[@]})) && [[ "${kinds[array_end + 1]}" != sep ]]; then
        refuse "${GATED_ENV_MSG}"
      fi
    fi
    # A `$(...)` substitution is a nested command: its own words are held
    # to the rule, and the command around it resumes where it left off, so
    # `>$(printf x) git diff HEAD` still finds its name at `git` and
    # `echo $(date) *.sh` does not read `*.sh` as a name.
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${words[idx]}" == '$(' ]]; then
      name_stack+=("${command_word_pending} ${after_wrapper} ${xargs_opts} ${xargs_value} ${xargs_cmd} ${wrapper_name}")
      command_word_pending=1
      after_wrapper=0
      wrapper_name=''
      xargs_opts=0 xargs_value=0 xargs_cmd=0
      continue
    fi
    if [[ "${words[idx]}" == '$)' ]] && ((${#name_stack[@]})); then
      read -r command_word_pending after_wrapper xargs_opts xargs_value xargs_cmd wrapper_name <<<"${name_stack[-1]}"
      unset 'name_stack[-1]'
      continue
    fi
    if [[ "${words[idx]}" == '`' ]]; then
      if ((in_backtick)); then
        # Closing: the command that contained the substitution has its name.
        in_backtick=0
        command_word_pending=0
        after_wrapper=0
        wrapper_name=''
        xargs_opts=0 xargs_value=0 xargs_cmd=0
        continue
      fi
      ((command_word_pending)) && refuse "${CMD_MSG}"
      in_backtick=1
    fi
    command_word_pending=1
    after_wrapper=0
    wrapper_name=''
    xargs_opts=0 xargs_value=0 xargs_cmd=0
    continue
    ;;
  target) continue ;;
  *) ;;
  esac
  ((command_word_pending)) || continue
  raw_word="${raw_words[idx]}"
  word="${words[idx]}"
  # `function NAME { body; }`: the keyword and the name are the definition's,
  # and the body's first word is a command position, as after `f() {`. The
  # name is stepped over with the command position kept, so an assignment
  # before a command of the body (`function f { a=1 eval ...; }`) is marked
  # in `name_assignments` the way it is in the `f() { ... }` form.
  if ((function_name_next)); then
    function_name_next=0
    continue
  fi
  if [[ "${raw_word}" == function ]]; then
    function_name_next=1
    continue
  fi
  # A double-quoted substitution among an array's values (`x=("$(git log
  # -1)")`) is a value, not the name of a command. The command inside it is
  # read on its own (see `quoted_substitution`). Only such words are passed
  # over, from the `(` on: the first word of any other shape is held to the
  # name test, and so is every word after it.
  if ((array_values)); then
    # shellcheck disable=SC2016 # the literal `"$(` and backtick are matched
    case "${raw_word}" in
    '"$('*')"' | '"`'*'`"') continue ;;
    *) array_values=0 ;;
    esac
  fi
  # xargs's own options, read before the assignment and keyword tests
  # because none of them is either, and held to the literal test like any
  # word here. The first word after them is the command xargs runs; once
  # that command is known -- and is not itself a wrapper -- the words after
  # it are its arguments, not candidates for its name, so
  # `git ls-files | xargs grep -l git` is grep's search for the word git and
  # not an xargs in front of git (review on aurora-zfs-simple#224).
  if ((xargs_value)); then
    word_is_literal "${raw_word}" "${word}" || refuse "${CMD_MSG}"
    xargs_value=0
    continue
  fi
  if ((xargs_opts)); then
    word_is_literal "${raw_word}" "${word}" || refuse "${CMD_MSG}"
    xargs_word_kind "${word}"
    case $? in
    0) continue ;;
    1)
      xargs_value=1
      continue
      ;;
    2)
      xargs_opts=0
      xargs_cmd=1
      continue
      ;;
    3)
      xargs_opts=0
      xargs_cmd=1
      ;;
    *) xargs_opts=0 ;;
    esac
  fi
  if [[ "${word}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]]; then
    # An assignment; the name is still to come. Recorded, because this scan
    # is the only one that knows an assignment stands *before* a name: the
    # per-command scan below reads words of the command, and bash hands the
    # assignment to the environment instead of to the argv. Read with its
    # quotes already removed (`${word}`, not `${raw_word}`): a wrapper such
    # as `env` reads its own argument after bash has stripped the quotes,
    # so `env 'GIT_EXTERNAL_DIFF'=/tmp/evil git diff HEAD` sets it although
    # the quote mark keeps bash's own leading-assignment grammar from
    # reading the word that way at all -- a plain `'FOO=bar' cmd` runs
    # nothing bash treats as `cmd`, since the quote disqualifies the word
    # as an assignment and bash tries to run the literal text `FOO=bar` as
    # a command instead, so reading it as an assignment here can only
    # over-refuse a command line bash would already have failed to run.
    name_assignments[idx]=1
    continue
  fi
  case "${word}" in
  '{' | '}' | '!' | if | then | else | elif | fi | do | done | while | until)
    continue # a keyword; the name is still to come
    ;;
  time)
    # bash's `time` takes `-p` and then `--` before the command it times, so
    # a word of either spelling next to it is an option and the name is still
    # to come: `time -p { git diff HEAD; } >.env` reads the `-p` as the
    # command's name otherwise, and the git in the group is no command to
    # any scan below (#502).
    time_opts_at=$((idx + 1))
    continue
    ;;
  coproc)
    # `coproc NAME { git diff HEAD; }`: bash reads a NAME after coproc only
    # in front of a compound command, and that NAME is the coprocess's, not
    # a command, so the group's first word is still where a name stands.
    # Read as the name, NAME hid the git inside the group from every scan
    # below (#502). `coproc git diff HEAD` runs git, as before.
    coproc_name_at=-1
    coproc_name_is_next "${idx}" && coproc_name_at=$((idx + 1))
    continue
    ;;
  *) ;;
  esac
  if ((idx == time_opts_at)) && [[ "${raw_word}" == -p || "${raw_word}" == -- ]]; then
    [[ "${raw_word}" == -p ]] && time_opts_at=$((idx + 1))
    continue
  fi
  if ((idx == coproc_name_at)); then
    continue
  fi
  if [[ "${wrapper_name}" == env ]] &&
    [[ "${raw_word}" =~ ^-[^-]*S || "${raw_word}" == --split-string* ]]; then
    refuse "${CMD_MSG}"
  fi
  # `env -C DIR` (`-CDIR`, `--chdir DIR`, `--chdir=DIR`, any prefix of
  # --chdir from --c, or a cluster such as `-iC`) starts the command it runs
  # in DIR: the shell's `cd DIR &&` and git's `-C DIR` in one option, and
  # `env -C /tmp git diff -- x .env` printed /tmp/.env past the operand
  # checks, which resolve paths against the checkout. Marked here and
  # refused once the command env runs is known to be git or an allow-listed
  # one (see `check_gated_command`), since `env -C dir ls` reaches nothing
  # this gate covers. Only the letters that take no value (-0, -i, -v) can
  # stand before the C in a cluster; after -u, -S or -a the rest of the word
  # is that option's value. The same rule as arch-bootc's gate
  # (arch-bootc#738).
  if [[ "${wrapper_name}" == env ]]; then
    env_option="${word%%=*}"
    if [[ "${word}" =~ ^-[0iv]*C ]] ||
      { ((${#env_option} >= 3)) && [[ --chdir == "${env_option}"* ]]; }; then
      chdir_words[idx]=1
    fi
  fi
  word_is_literal "${raw_word}" "${word}" || refuse "${CMD_MSG}"
  # A wrapper, found by the last component of the word. Claude Code's
  # matcher cuts a wrapper's path at its last `/` or `\`, on the text as
  # typed, and matches the allow rule against the words after it, so
  # `./shim/nohup git diff HEAD` and `'./shim\nohup' git diff HEAD` are
  # approved as `git diff HEAD` -- while bash runs the file at that path,
  # which an agent can write. An unquoted backslash does the same without a
  # file: bash reads `/usr/bin\timeout` as `/usr/bintimeout`, which does not
  # exist, but it has already truncated the target of
  # `/usr/bin\timeout 5 python3 tests/run_tests.py >out` before it says so,
  # and the matcher saw `timeout` and approved the rest. So the word as
  # typed (quotes removed, backslashes kept) decides: a wrapper is stepped
  # over only when that is exactly its bare name, `/usr/bin/<name>` or
  # `/bin/<name>`, and any other spelling of one is refused
  # (`WRAPPER_PATH_MSG`). The last component is read both ways -- from the
  # word bash runs, cut at `/`, and from the typed word, cut at `/` or `\`
  # -- so neither view can hide a wrapper from the other. This runs after
  # the literal test, so `$D/env` is still refused as a name built at
  # runtime.
  typed="${raw_word//[\'\"]/}"
  wrapper="${word##*/}"
  is_wrapper "${wrapper}" || wrapper="${typed##*[\\/]}"
  if is_wrapper "${wrapper}"; then
    case "${typed}" in
    "${wrapper}" | "/usr/bin/${wrapper}" | "/bin/${wrapper}") ;;
    *) refuse "${WRAPPER_PATH_MSG}" ;;
    esac
    after_wrapper=1
    wrapper_name="${wrapper}"
    xargs_cmd=0
    if [[ "${wrapper}" == xargs ]]; then
      xargs_words[idx]=1
      xargs_opts=1
    fi
    continue
  fi
  if [[ "${word}" == */git ]]; then
    words[idx]=git
    raw_words[idx]=git
  fi
  command_names[idx]=1
  if ((xargs_cmd)); then
    xargs_cmd=0
    after_wrapper=0 # the words after xargs's command are that command's arguments
  fi
  ((after_wrapper)) || command_word_pending=0
done

# Whether the shell hands git a file on stdin: `<FILE`, the one input form
# that opens a path. `<<` and `<<<` carry text typed into the command, `<&N`
# duplicates a descriptor, and `<>` is refused as a write already. /dev/null
# has nothing to print.
redirection_reads_a_path() {
  local op="$1" target="$2"
  [[ "${op}" == '<' && "${target}" != /dev/null ]]
}

# Whether the shell opens a redirection's target for writing. Every operator
# with a `>` in it does -- `>`, `>>`, `>|`, `&>`, `&>>`, and `<>`, which
# opens read-write and creates the file -- and so does `>&` when its target
# is a path: `>&file` is bash's older spelling of `&>file`. The exception is
# a target that names a descriptor: `>&1`, `2>&1` and `>&-` duplicate or
# close a descriptor and touch no path. `2>&file` is an "ambiguous redirect"
# error in bash and writes nothing, and is refused anyway -- the rule is the
# operator and the target's shape, not a model of bash's error paths. `<`,
# `<<`, `<<<` and `<&` open nothing for writing.
redirection_writes_a_path() {
  local op="$1" target="$2"
  [[ "${op}" == *'>'* ]] || return 1
  if [[ "${op}" == *'&' ]]; then
    [[ "${target}" =~ ^[0-9]+$ || "${target}" == '-' ]] && return 1
  fi
  return 0
}

# From a `git` word to the end of *that command*: the scope opens at `git`
# and closes at the next separator, so `git diff HEAD | jq '{a,b}'` leaves
# the jq program alone while `git log -1; git diff {a,b}` and `echo x | git
# diff {a,b}` are each refused at their own `git`. A redirection does not
# close it: `git log 2>&1 --outpu{t,t}=FILE` is one command, and the brace
# in it is git's. This is narrower than the `in_git` latch below, which holds
# to the end of the string, and can be: that latch guards the `--output`
# test, which is kept wide on purpose. The word is compared with
# its quotes removed so `'git'` opens the scope as `git` does; a `git`
# assembled from an expansion (`g{i,i}t`) matches no allow rule and prompts on
# its own.
#
# The same scope decides the output redirections: bash attaches a redirection
# to the simple command it is written in, so `git diff HEAD >cosign.pub` is
# git's and `echo x >out; git diff HEAD` and `git diff HEAD | jq . >out` are
# not -- those are decided by whatever rule covers `echo` and `jq`, the way
# `git diff HEAD | tee cosign.pub` already is. Bash also lets a redirection
# *precede* the command name -- `>cosign.pub git diff HEAD` is the same
# command as `git diff HEAD >cosign.pub`, and `git status; >cosign.pub git
# diff HEAD` truncated the trust anchor while a scope that opened at the
# `git` word had not yet seen the target (review on arch-bootc#317). So a
# writing target seen before any `git` word of its command is carried until
# the command's name is known, and refused if that name turns out to be git;
# it is dropped at the next separator, so `>out echo x; git diff HEAD` is
# still echo's own, and it is taken only by a `git` the command-name scan
# above marked as naming its command, so `>out printf %s git` is printf's. A brace found anywhere in the string wins the refusal:
# an expanding brace means the words here are not the words git would
# receive, and that message is the one to act on first.
#
# The same scope refuses a word that begins with an unquoted `~`: bash
# expands it to `$HOME` before git runs, and the operand scan below, which
# reads the quote-stripped spelling, resolved the literal `~` inside the
# checkout and let `git diff -- ~/.aws/credentials ~/.bashrc` through. The
# test is on the word as typed, so `'~/x'` and `\~/x`, which bash leaves
# alone, are not refused. A redirection's target is not a word of git's and
# is decided above.
raw_in_git=0
writing_redirect=0
prefix_writing_redirect=0 # a writing target seen before this command's git word
reading_redirect=0
prefix_reading_redirect=0 # the same, for a file put on stdin (`<.env git log --stdin`)
scope_stack=()            # the outer command's state, while a `$(...)` is being read
for ((idx = 0; idx < ${#raw_words[@]}; idx++)); do
  if [[ "${kinds[idx]}" == sep ]]; then
    # A `$(...)` substitution is a nested command; the scope of the command
    # around it, and a writing target waiting for that command's name, are
    # saved at the `$(` and restored at its `)` rather than reset.
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${words[idx]}" == '$(' ]]; then
      scope_stack+=("${raw_in_git} ${prefix_writing_redirect} ${prefix_reading_redirect}")
    elif [[ "${words[idx]}" == '$)' ]] && ((${#scope_stack[@]})); then
      read -r raw_in_git prefix_writing_redirect prefix_reading_redirect <<<"${scope_stack[-1]}"
      unset 'scope_stack[-1]'
      continue
    fi
    raw_in_git=0
    prefix_writing_redirect=0
    prefix_reading_redirect=0
    continue
  fi
  raw_word="${raw_words[idx]}"
  if ((raw_in_git)); then
    if brace_would_expand "${raw_word}" ||
      [[ "${raw_word}" == '<(' || "${raw_word}" == '>(' ]]; then
      refuse "${BRACE_MSG}"
    fi
    if [[ "${kinds[idx]}" == word && "${raw_word}" == '~'* ]]; then
      refuse "${TILDE_MSG}"
    fi
    if [[ "${kinds[idx]}" == word ]] && ((${globs[idx]:-0})); then
      refuse "${GLOB_MSG}"
    fi
    if [[ "${kinds[idx]}" == target ]] &&
      redirection_writes_a_path "${redirects[idx]}" "${words[idx]}"; then
      writing_redirect=1
    fi
    if [[ "${kinds[idx]}" == target ]] &&
      redirection_reads_a_path "${redirects[idx]}" "${words[idx]}"; then
      reading_redirect=1
    fi
  elif [[ "${kinds[idx]}" == target ]]; then
    redirection_writes_a_path "${redirects[idx]}" "${words[idx]}" && prefix_writing_redirect=1
    redirection_reads_a_path "${redirects[idx]}" "${words[idx]}" && prefix_reading_redirect=1
  fi
  if [[ "${kinds[idx]}" == word && "${words[idx]}" == "git" ]]; then
    raw_in_git=1
    ((prefix_writing_redirect)) && ((${command_names[idx]:-0})) && writing_redirect=1
    ((prefix_reading_redirect)) && ((${command_names[idx]:-0})) && reading_redirect=1
  fi
done
((writing_redirect)) && refuse "${REDIRECT_MSG}"

# The same write, reached by the allow-listed commands that are not git.
#
# Everything above is scoped to a `git` word, and the write primitive is not
# git's alone. `.claude/settings.json` allows twelve other command prefixes
# with a trailing `:*` -- "this command with any arguments" -- and an output
# redirection is part of the string that rule matches, so the shell opens the
# target before the command runs and nothing prompts:
# `python3 tests/run_tests.py >cosign.pub` truncates the trust anchor before a
# test is collected, and `gh run view 1 --log >.claude/settings.json`
# overwrites the file that holds these rules. The `Read(...)` deny rows gate
# the Read tool and say nothing about it, exactly as they say nothing about
# `git diff HEAD >cosign.pub`.
#
# One of those commands also carries the flag spelling. `--output-file` is a
# *persistent* flag on cosign's root command ("log output to a file"), so
# `cosign verify` has it, and cosign creates and truncates the path before it
# verifies anything: `cosign verify --output-file cosign.pub --key k <ref>`
# empties the trust anchor and then exits 1 on a key it could not load
# (observed with cosign v3.1.3). `_note_ruff` narrowed the two ruff rows to
# exact commands instead of a hook because every documented ruff invocation is
# a fixed string; cosign's is not -- the image reference is an argument -- so
# the rule keeps its `:*` and the refusal has to live here.
#
# The prefixes below are the allow rows with a trailing `:*` other than git's,
# which the scan above already covers. `Bash(ruff check)` and the full lint
# command are absent on purpose: they carry no `:*`, so a redirection makes
# the string match neither row and Claude Code prompts.
# `tests/test_git_diff_gate.py` derives this list from the settings file
# rather than restating it, so a rule added there fails here until it is
# listed.
GATED_PREFIXES=(
  'cosign verify'
  'gh issue list'
  'gh issue view'
  'gh pr diff'
  'gh pr list'
  'gh pr view'
  'gh run list'
  'gh run view'
  'python3 tests/check_coverage.py'
  'python3 tests/run_tests.py'
  'skopeo inspect'
)

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
GATED_REDIRECT_MSG='blocked: an output redirection (>, >>, >|, &>, &>>, N>, >&FILE, <>) inside an allow-listed command makes the shell open its target for writing before the command runs, and the allow rule matches a command prefix while the redirection is the rest of the string, so nothing prompts: `python3 tests/run_tests.py >cosign.pub` truncates the trust anchor before a test is collected, and `gh run view 1 --log >.claude/settings.json` overwrites the file holding these rules. It is the same write .claude/hooks/gate-git-diff.sh already refuses for `git diff HEAD >cosign.pub`. These commands print to stdout; read that, or pipe it. Descriptor forms (2>&1, >&2, >&-) and input redirections (<, <<, <<<, <&) are not affected, and a command no allow rule covers is left alone -- that one prompts on its own.'

# shellcheck disable=SC2016 # the backticks quote a command spelling for the reader
COSIGN_OUT_MSG='blocked: cosign --output-file FILE (and the = form) sends cosign output to the path it names, and cosign creates and truncates that path before it verifies anything, so `cosign verify --output-file cosign.pub --key cosign.pub <ref>` empties the trust anchor and then fails. It is a persistent flag on cosign root command, so every subcommand carries it, and Bash(cosign verify:*) approves the whole command line -- the image reference is an argument, so that rule cannot drop its trailing :* the way the ruff rows did. cosign prints to stdout; read that instead.'

# shellcheck disable=SC2016 # the literal ${VAR} and $(...) are what the reader has to see
COSIGN_EXPAND_MSG='blocked: a brace bash could expand, a $ or a backtick in a word of a cosign invocation is refused rather than expanded, for the reason BRACE_MSG and EXPAND_MSG give for git: bash rewrites the words before cosign sees them, so `--output-fil{e,e}=FILE` matches no flag spelling here and reaches cosign as --output-file=FILE, and $(...), ${VAR} and a backtick supply a word this gate never saw. Four characters rebuilt the git refusals twice this way. Write the command out in full.'

# shellcheck disable=SC2016 # the backticks quote a command spelling for the reader
SKOPEO_CONF_MSG='blocked: skopeo --registries-conf FILE (and the = form) hands skopeo a registries file of the caller'"'"'s choosing, and skopeo parses it as TOML before it contacts a registry and quotes what it could not read back on error -- `skopeo inspect --registries-conf ./.env docker://x` prints a .env key and its value, past the Read(...) deny rules in .claude/settings.json, which gate the Read tool and not the shell. It also re-points where image names resolve. It is a global option, so every skopeo subcommand takes it, and Bash(skopeo inspect:*) approves the whole command line with no prompt. Nothing in this repository passes it. Run the command without the option.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
EXPORT_ENV_MSG='blocked: an assignment made by the export family (`export NAME=value`, `declare -x`, `typeset -x`, `readonly`, and `local`, which assigns for every command the function runs after it) reaches a later command of the same string exactly as a leading `NAME=value` does, and this string arms one and then runs git or an allow-listed command: `export GIT_EXTERNAL_DIFF=prog; git diff HEAD~1 HEAD` runs prog once per changed path while no word of the git invocation carries an assignment at all. The builtin is refused rather than its options read, because the flag that exports has several spellings (-x, -gx, an earlier `declare -x NAME` with a plain `NAME=value` after it) and a half-modelled option list is a gate that disagrees with bash in some other direction. Only a string that also runs one of those commands is refused; an export on its own is not this gate'"'"'s business, and does not need to be -- a PreToolUse hook reads one command string, and Claude Code'"'"'s own permission matcher already holds every later command of that same string to its own allow rule, on every recognized separator (`;`, `&&`, `||`, `|`, `|&`, `&`, a newline): the export half of `git status; export FOO=1` prompts on its own account whether or not this gate says anything about it.'

# Whether the string names variable $1 at two places or more. `export NAME`
# carries no value, and the value can come from `NAME=value`, `read`, `printf
# -v`, a `for` loop or `${NAME:=value}`, before the export or after it. Each of
# them writes the name, so the name is counted and no builtin is modelled. A
# plain `$NAME` only reads it and is not counted; any other second mention is,
# which can only over-refuse.
names_variable_twice() {
  local before='[^A-Za-z0-9_$]' after='[^A-Za-z0-9_]'
  local twice_re="${before}$1(${before}|${after}.*${before})$1${after}"
  [[ " ${command_string} " =~ ${twice_re} ]]
}

# `set -a` or `shopt -so allexport` behind `command` or `builtin`, matched
# against the words of the command so far.
STEPPED_ALLEXPORT_RE='(^| )(command|builtin)( (command|builtin|-p|--))* (set (.* )?(-[^ ]*a[^ ]*|allexport)|shopt (.* )?allexport)$'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
TYPED_MSG='blocked: this string gives a variable the integer attribute (`declare -i`, `typeset -i`, `local -i`) or makes it a name reference (`-n`), and assigns a value that names HOME, XDG_CONFIG_HOME, PATH or GIT_CONFIG_*. Bash evaluates every value stored in an integer variable as arithmetic, and arithmetic assigns the names written in it, so `declare -i n; n=HOME=5` sets HOME; a name reference assigns the variable it names. Either way the value re-points git'"'"'s global configuration, the PATH git is found on, or the settings environment that keeps safe.bareRepository=explicit, for the git or allow-listed command the string runs. Which variables carry the attribute is not tracked: once the string declares one, every value it assigns is read this way. Drop the attribute, or keep those names out of the values.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
EVAL_MSG='blocked: eval runs its operands, joined by spaces, as shell code in this shell, so a variable it assigns (`eval '"'"'HOME=/tmp'"'"'`), a setting it removes or a cd it makes reaches the git or allow-listed command this string runs after it. This gate reads that text in the place of the eval only when every operand is plain text: quoted or bare words with no `$`, backtick, backslash, unquoted glob, brace or `~`, and no quote, `#` or `<<` left in the joined text, since those would make the reading split it differently from bash. This eval has such an operand, or a command substitution among them (`eval "$(ssh-agent -s)"`), and the string runs git or an allow-listed command. Run the commands eval would run directly, or run the eval in a command of its own.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
XARGS_MSG='blocked: xargs adds the words it reads from standard input (or from the file named by -a) to the command it runs, so the operands git or an allow-listed command receive are not in this string and nothing here can check them: `printf '"'"'%s\n'"'"' /dev/null ./cosign.key | xargs git diff` is the plain-file read of the key with no operand written anywhere, and `xargs cosign verify <args.txt` hands cosign an --output-file this gate never sees. The allow rule is no stop either: Claude Code matches Bash(git diff:*) against `xargs git diff` as readily as against `git diff`, so nothing prompts. So xargs is refused when the command it runs is git or one of the allow-listed prefixes, wherever it stands among the wrappers (`timeout 5 xargs git diff`, `xargs -a list.txt git diff`). Name the operands in the command itself instead. xargs in front of any other command (`git diff --name-only | xargs echo`) is not affected: it matches no allow row in .claude/settings.json, so it is left to the permission prompt.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GH_JQ_ENV_MSG='blocked: gh evaluates its --jq (-q) filter with gojq, which hands the filter the whole process environment through the `env` builtin and `$ENV`, so `gh pr view 1 --json number --jq env` prints every variable this shell holds -- GH_TOKEN, GITHUB_TOKEN, ANTHROPIC_API_KEY and whatever else is exported -- under the Bash(gh pr view:*), Bash(gh pr list:*), Bash(gh issue view:*), Bash(gh issue list:*), Bash(gh run view:*) and Bash(gh run list:*) allow rows with no prompt. Those rows are there to read pull requests, issues and runs, not the environment, and no Read(...) deny rule stands in front of a variable. A filter naming `env` or `$ENV` is refused wherever it stands in the filter, a quoted string included, and so is a filter bash rewrites before gh sees it -- a $ or a backtick outside single quotes, a brace, an unquoted glob or extglob -- since `{e,}nv` and `$(echo env)` reach gh as env. Name the fields you want, in single quotes: --jq '"'"'.title'"'"', --jq '"'"'.jobs[].conclusion'"'"'.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
SETTINGS_ENV_MSG='blocked: this command takes git'"'"'s settings environment (GIT_CONFIG_COUNT, GIT_CONFIG_KEY_*, GIT_CONFIG_VALUE_*) away from git or overwrites it. .claude/settings.json sets safe.bareRepository=explicit through those variables so git refuses a bare repository a branch commits; without them git falls back to safe.bareRepository=all, and `git log -p` loads the planted folder'"'"'s config and runs the diff textconv program it names. `unset GIT_CONFIG_COUNT`, `export -n`, `declare +x` / `typeset +x` / `local +x`, `env -u GIT_CONFIG_COUNT` (or --unset), a bare `GIT_CONFIG_COUNT=0` statement, `printf -v GIT_CONFIG_COUNT 0`, `read GIT_CONFIG_COUNT`, `mapfile GIT_CONFIG_COUNT` (and `readarray`), `let GIT_CONFIG_COUNT=0`, `for GIT_CONFIG_COUNT in 0`, `select GIT_CONFIG_COUNT in 0`, an arithmetic command such as `(( GIT_CONFIG_COUNT = 0 ))`, and the two that empty the whole environment -- `env -i` (or a lone -, or --ignore-environment) and bash'"'"'s `exec -c` -- each made the planted program run, so they are refused wherever they stand in the string, behind any wrapper, whatever command follows. Run the command without touching those variables; removing or un-exporting any other variable is not affected.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
REACH_ENV_MSG='blocked: this string assigns HOME, XDG_CONFIG_HOME or PATH in a statement of its own and then runs git or an allow-listed command. Those variables are already exported, so the new value reaches every later command of the string as surely as a leading `NAME=value` does: with HOME or XDG_CONFIG_HOME re-pointed, git reads planted/.gitconfig (or planted/git/config) as its global configuration, and a diff.external or diff textconv program a branch commits there runs under `git diff HEAD~1 HEAD` or `git log -p`; with PATH re-pointed, bash looks git up in a directory a branch commits and runs the file it finds there. `HOME=planted;`, `read HOME`, `printf -v HOME`, `mapfile PATH`, `for HOME in ...`, `getopts a PATH`, `let PATH=1` and `(( PATH = 1 ))` each assign it. Run the command without changing those variables; reading them (`cd "$HOME"`) and assigning any other name are not affected.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
CHDIR_MSG='blocked: an earlier command of this string runs cd, pushd or popd to a directory that may be outside this checkout, and git or an allow-listed command runs after it. Every operand check here resolves paths against the checkout, so `cd /some/dir && git diff -- a.env b` passed as two in-tree operands, then git ran outside any repository, fell back to --no-index on its own and printed both files. It is the shell'"'"'s spelling of `git -C DIR`, which is refused for the same reason. A cd into a literal relative path inside the checkout (`cd tests`) is not refused; a bare `cd`, `cd -`, an option, a `~`, `$`, backtick, brace or glob target, an absolute path other than the checkout itself, a `..` component, every `popd`, a symlink that points out, and a relative name while CDPATH is set or assigned in the string all count as leaving. Run the command from the checkout and name the paths.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
ENV_CHDIR_MSG='blocked: env -C DIR (also -CDIR, --chdir DIR, --chdir=DIR, an abbreviation from --c, or a cluster such as -iC) starts the command env runs in DIR, and here that command is git or an allow-listed one. Every operand check here resolves paths against the checkout, so `env -C /some/dir git diff -- a.env b` passed as two in-tree operands, then git ran outside any repository, fell back to --no-index on its own and printed both files. It is the wrapper'"'"'s spelling of `cd DIR &&` and of `git -C DIR`, and it is refused wherever DIR points, as `git -C DIR` is. Run the command from the checkout and name the paths.'

# Whether the leading words of a command, kept so far, are only the builtins that run
# the next word as a shell builtin (`builtin cd`, `command -p cd`, `eval cd`), so
# the word that follows still names the command.
words_only_step_over_builtins() {
  local -a seen=()
  local word
  read -ra seen <<<"$1"
  for word in "${seen[@]+"${seen[@]}"}"; do
    case "${word}" in
    builtin | command | eval | -p | --) ;;
    *) return 1 ;;
    esac
  done
  return 0
}

# Whether the cd, pushd or popd command just read may move the shell out of
# the checkout (0 when it may, 1 when it stays inside). Only a command with
# one operand that is a literal path can be shown to stay: the operand has to
# be a relative path with no `..` component whose real path, symlinks
# resolved, is inside the checkout, or the checkout itself. A path that does
# not exist yet is read lexically, as a cd to it fails and moves nothing.
# That disk read is made before the string runs, so once an earlier command of
# the string has run that is neither a directory change nor a plain git read
# (`ran_other`), a relative path leaves too: `ln -s / t && cd t` makes the
# link the read could not see yet (#413).
cd_may_leave() {
  local target raw root resolved cur next rest part
  [[ "${cmd_cd_name}" == popd ]] && return 0
  ((${#cd_args[@]} == 1)) || return 0
  target="${cd_args[0]}"
  raw="${cd_raws[0]}"
  [[ -z "${target}" || "${target}" == [-+]* ]] && return 0
  case "${raw}" in
  '~'* | *'$'* | *'`'* | *'*'* | *'?'* | *'['* | *'{'*) return 0 ;;
  *) ;;
  esac
  root=$(pwd -P) || return 0
  if [[ "${target}" == /* ]]; then
    resolved=$(CDPATH='' cd -P -- "${target}" 2>/dev/null && pwd -P) || return 0
    [[ "${resolved}" == "${root}" ]] && return 1
    return 0
  fi
  [[ "/${target}/" == */../* ]] && return 0
  ((ran_other || outer_ran_other)) && return 0
  # A quoted substitution before this command whose body ran something other
  # than a cd or a plain git read ran before it too (`quoted_other_at`).
  ((quoted_other_at >= 0 && quoted_other_at < ${offsets[idx]:-${#command_string}})) && return 0
  if [[ -n "${CDPATH-}" || "${command_string}" == *CDPATH* ]] || ((outer_cdpath)) &&
    [[ "${target}" != ./* ]]; then
    return 0
  fi
  cur="${root}"
  rest="${target}"
  while [[ -n "${rest}" ]]; do
    part="${rest%%/*}"
    if [[ "${rest}" == */* ]]; then rest="${rest#*/}"; else rest=''; fi
    [[ -z "${part}" || "${part}" == . ]] && continue
    next="${cur}/${part}"
    if [[ -L "${next}" ]]; then
      cur=$(CDPATH='' cd -P -- "${next}" 2>/dev/null && pwd -P) || return 0
    else
      cur="${next}"
    fi
  done
  [[ "${cur}" == "${root}" || "${cur}" == "${root}/"* ]] && return 1
  return 0
}

# Whether the words of one command, space-joined, name git or an allow-listed
# prefix anywhere, not only where the name scan reads the command's name. A
# program the wrapper walk does not step over (`flock /tmp/l git diff`, `watch
# git diff`, `setsid git diff`, `ionice -c3 git diff`, `chrt -o 0 git diff`,
# `taskset 1 git diff`, `unshare git diff`) hands the words after it to a
# command of its own, so git stands in no name position there, yet it runs in
# whatever directory the command was moved to. A literal word `git` is one
# with no letter, digit, `_`, `.` or `-` on either side, so `.git` and
# `git-dir` are not. Reading every word can only refuse more.
git_name_re='(^|[^A-Za-z0-9_.-])git([^A-Za-z0-9_.-]|$)'
joined_names_gated() {
  local joined="$1" prefix
  [[ "${joined}" =~ ${git_name_re} ]] && return 0
  for prefix in "${GATED_PREFIXES[@]}"; do
    [[ "${joined}" == *"${prefix}"* ]] && return 0
  done
  return 1
}

command_is_gated() {
  local joined="$1" prefix
  for prefix in "${GATED_PREFIXES[@]}"; do
    [[ "${joined}" == "${prefix}" ]] && return 0
  done
  return 1
}

# Whether the words so far could still grow into a gated prefix. A command whose
# leading words cannot -- because a wrapper's own option took the first name
# slot (`env -u X python3 tests/run_tests.py`) -- starts its prefix over at the
# next name candidate, which is the word the wrapper actually runs.
prefix_could_match() {
  local joined="$1" prefix
  for prefix in "${GATED_PREFIXES[@]}"; do
    [[ "${prefix}" == "${joined} "* ]] && return 0
  done
  return 1
}

# A plain git status, diff, log or show: the only git a command may be without
# counting as one that may have made or replaced a directory (`ran_other`). The
# two readers of that rule, `check_gated_command` and `quoted_body_plain`, both
# match it, so the list is spelled once. Each puts its own anchor in front.
PLAIN_GIT_READ_RE='git[[:space:]](status|diff|log|show)([[:space:]]|$)'

# The command that just ended. Only two facts about it are kept -- whether its
# leading words matched one of the prefixes above, and whether a redirection
# in it opens a path -- because a redirection can be written before the name
# (`>cosign.pub cosign verify <ref>` is the same command as
# `cosign verify <ref> >cosign.pub`), so neither fact is complete until the
# command ends.
check_gated_command() {
  # xargs in this command's wrapper chain, in front of git or a gated prefix.
  # The words it reads from stdin or `-a FILE` become operands of the command
  # it runs, so every scan here -- the operand count, `--output`, cosign's
  # `--output-file` -- is reading a command that is not the one that runs,
  # and the allow row matches `xargs <prefix>` as it matches `<prefix>`.
  # Decided first: the words of this command are not the words that run, so
  # that is the message to act on.
  ((cmd_xargs && (cmd_gated || cmd_git))) && refuse "${XARGS_MSG}"
  ((cmd_gated && cmd_writes)) && refuse "${GATED_REDIRECT_MSG}"
  # An assignment before the name is an environment the command runs under.
  # Git was exempt until this refusal, on the reading that a git invocation is
  # decided by the operand scan below; that scan reads words, and an assignment
  # is not one. `GIT_EXTERNAL_DIFF=prog git diff HEAD~1 HEAD` runs prog once
  # per changed path, and the allow row matches the string on its `git diff`
  # prefix all the same.
  ((cmd_gated && cmd_assign)) && refuse "${GATED_ENV_MSG}"
  ((cmd_git && cmd_assign)) && refuse "${GATED_ENV_MSG}"
  # A directory change that may leave the checkout, earlier in the string,
  # moves this command out from under every operand check above.
  # Git or an allow-listed prefix anywhere in this command's words counts, as
  # it does behind `flock` or `setsid`, where no name position holds it.
  cmd_names_gated=0
  joined_names_gated "${cmd_joined}" && cmd_names_gated=1
  ((cmd_gated || cmd_git || cmd_names_gated)) && ran_gated=1
  ((cmd_gated || cmd_git || cmd_names_gated)) && ran_words[idx]=1
  # `NAME=value f`: which names are functions is known only after the whole
  # string is read (`fn_names`), so the words are kept until then.
  ((cmd_assign && cmd_named)) && assigned_commands+=("${cmd_joined} ")
  # The session itself is outside the checkout: every git subcommand and every
  # allow-listed command runs there, not only the ones that print a file, so
  # `git status` runs a foreign repository's core.fsmonitor program with no
  # prompt. The same refusal as the directory change below, made before any
  # command of the string has run. ruff is matched by name here: its two
  # allow rows have no `:*`, so `GATED_PREFIXES` leaves them out, yet there it
  # reads that directory's ruff.toml, which can print a denied file in a
  # parse error or name a cache directory to create.
  if ((outside_checkout)) &&
    { ((cmd_gated || cmd_git || cmd_names_gated)) ||
      [[ "${cmd_joined}" =~ (^|[[:space:]/])ruff([[:space:]]|$) ]]; }; then
    refuse "${OUTSIDE_MSG}"
  fi
  if [[ -n "${left_dir}" ]] && ((cmd_gated || cmd_git || cmd_names_gated)); then
    refuse "blocked: \`${left_dir}\` may move the shell out of this checkout before this command runs. ${CHDIR_MSG#blocked: }"
  fi
  if ((cmd_cd)) && [[ -z "${left_dir}" ]] && cd_may_leave; then
    left_dir="${cmd_cd_name}${cd_args[@]+" ${cd_args[*]}"}"
    left_dir_at="${offsets[idx]:-${#command_string}}"
  fi
  # A command other than a directory change or a plain git status, diff, log
  # or show may make, rename or replace a directory a later cd names, so the
  # disk read in cd_may_leave no longer holds after it. Git behind a global
  # option or another subcommand (`git checkout` writes a committed link)
  # counts as one that may. So does a cd behind `eval`, which reads its words
  # again: `eval cd 'tests; ln -s ~ t'` makes a link as well.
  if [[ -n "${cmd_joined}" ]] &&
    { ((cmd_cd == 0)) || [[ "${cmd_joined}" =~ (^|[[:space:]])eval([[:space:]]|$) ]]; } &&
    [[ ! "${cmd_joined}" =~ ^[[:space:]]${PLAIN_GIT_READ_RE} ]]; then
    ran_other=1
    # Where in the string the first such command ended, so a quoted
    # substitution after it is read as one that runs after it.
    ((ran_other_at < 0)) && ran_other_at="${offsets[idx]:-${#command_string}}"
  fi
  # `env -C DIR` in front of git or an allow-listed command: the same move
  # made by the wrapper rather than by an earlier command. Refused wherever
  # DIR points, as `git -C DIR` is, so `env -C . git log` is refused too.
  # Only latched here and refused after the settings-environment scan, so
  # `env --chdir /tmp -i git log -p` still names the emptied environment it
  # carries as well.
  ((cmd_env_chdir && (cmd_gated || cmd_git))) && saw_env_chdir=1
  return 0
}

# Whether a jq filter names gojq's environment: the `env` builtin -- the word
# `env` with no identifier character on either side and no `.` or `$` before
# it, since `.env` is a field of the JSON gh fetched and `$env` a variable the
# filter bound itself -- or the `$ENV` variable. A string literal is not told
# apart from code (`select(.name == "env")` is refused too), because telling
# them apart means parsing jq here.
jq_filter_reads_env() {
  [[ "$1" =~ (^|[^A-Za-z0-9_.$])env([^A-Za-z0-9_]|$) || "$1" =~ \$ENV([^A-Za-z0-9_]|$) ]]
}

# Whether bash would substitute into a word as typed: a `$` outside single
# quotes that a backslash does not escape. Inside single quotes a `$` is jq's
# own variable syntax (`.[] as $x | $x.name`), which bash leaves alone.
word_substitutes() {
  local raw="$1" quote='' ch i
  for ((i = 0; i < ${#raw}; i++)); do
    ch="${raw:i:1}"
    if [[ "${quote}" == "'" ]]; then
      [[ "${ch}" == "'" ]] && quote=''
      continue
    fi
    if [[ "${ch}" == $'\\' ]]; then
      i=$((i + 1))
      continue
    fi
    case "${ch}" in
    "'") if [[ -z "${quote}" ]]; then quote="'"; fi ;;
    '"') if [[ -z "${quote}" ]]; then quote='"'; else quote=''; fi ;;
    '$') return 0 ;;
    *) ;;
    esac
  done
  return 1
}

# The filter word of a gh command, read as gh reads it: after `--jq` or as its
# `=` value, and after `-q` alone, attached (`-qenv`, `-q=env`) or last in a
# cluster of one-letter flags (`-wq env`). It is refused when it names the
# environment, when bash would rewrite it before gh reads it, and when it
# opens an extglob -- `@(env)` is a word ending in `@` followed by a `(`, which
# the split above reads as a separator.
check_gh_filter() {
  local at="$1" filter="$2"
  jq_filter_reads_env "${filter}" && refuse "${GH_JQ_ENV_MSG}"
  word_substitutes "${raw_words[at]}" && refuse "${GH_JQ_ENV_MSG}"
  brace_would_expand "${raw_words[at]}" && refuse "${GH_JQ_ENV_MSG}"
  ((${globs[at]:-0})) && refuse "${GH_JQ_ENV_MSG}"
  if [[ "${raw_words[at]}" == *[@?*+!] && "${kinds[at + 1]:-}" == sep && "${words[at + 1]:-}" == '(' ]]; then
    refuse "${GH_JQ_ENV_MSG}"
  fi
  return 0
}

# Whether the body of a quoted substitution is only directory changes and plain
# git status, diff, log or show reads, the commands `ran_other` lets pass. A
# body with a quote, an expansion, a redirection, a group or a backslash, or
# any other command, is not: it may have made or replaced a directory.
quoted_body_plain() {
  local text="$1" piece
  [[ "${text}" == *[\$\`\(\)\<\>\'\"\\\{\}]* ]] && return 1
  text="${text//[;&|]/$'\n'}"
  while IFS= read -r piece; do
    [[ -z "${piece//[[:space:]]/}" ]] && continue
    [[ "${piece}" =~ ^[[:space:]]*(cd|pushd|popd)([[:space:]]|$) ]] && continue
    [[ "${piece}" =~ ^[[:space:]]*${PLAIN_GIT_READ_RE} ]] && continue
    return 1
  done <<<"${text}"
  return 0
}

reset_command() {
  cmd_prefix=''
  cmd_writes=0
  cmd_cosign=0
  cmd_skopeo=0
  cmd_assign=0
  cmd_named=0
  cmd_gated=0
  cmd_git=0
  cmd_export=0
  cmd_xargs=0
  cmd_gh_jq=0
  cmd_cd=0
  cmd_cd_name=''
  cd_args=()
  cd_raws=()
  cmd_env_chdir=0
  cmd_joined=''
}

# The words of a command from its *name* onward: a leading assignment
# (`FOO=bar cosign verify ...`) is not part of the prefix an allow rule
# matches, and neither is a redirection's target, which is the shell's word
# rather than the command's. `command_names` above marks the name, and every
# word after it belongs to the same command until a separator.
cmd_prefix='' # the words so far, space-joined, while a prefix is still possible
cmd_writes=0  # a redirection in this command opens a path for writing
cmd_cosign=0  # its name is cosign, so the flag and expansion rules apply
cmd_skopeo=0  # its name is skopeo, so the registries-file rule applies
cmd_assign=0  # an assignment stands before this command's name
cmd_named=0   # the name has been seen; every later word belongs to it
cmd_gated=0   # its leading words matched one of GATED_PREFIXES
cmd_git=0     # its name is git, which the allow rows cover with their own `*`
cmd_export=0  # its name is export/declare/typeset/readonly: its own words assign
cmd_xargs=0   # an xargs in its wrapper chain appends words this gate never sees
cmd_gh_jq=0   # the next word of this gh command is its --jq/-q filter
cmd_stack=()  # the outer command's state, while a `$(...)` is being read
cmd_cd=0       # its name is cd, pushd or popd, so its operand is read when it ends
cmd_cd_name='' # which of the three
cd_args=()     # the operands of that command, quotes removed
cd_raws=()     # the same operands as typed
left_dir=''    # the first directory change that may leave the checkout, as typed
left_dir_at=-1 # the offset in the string where that directory change ended
ran_gated=0    # git or an allow-listed command runs somewhere in the string
ran_words=()   # 1 at the entry that ends a command naming git or a gated prefix
assigned_commands=() # the words of each command with an assignment before its name
saw_loop=0     # the string holds a while, until, for or select loop
ran_other=0    # a command other than a cd or a plain git read has ended (see cd_may_leave)
ran_other_at=-1 # the offset in the string where the first of them ended
cmd_env_chdir=0 # an env -C / --chdir option before the name moves the command
cmd_joined=''   # every word of this command, space-joined, wherever the name is
cmd_names_gated=0 # those words name git or a gated prefix anywhere
joined_stack=() # the outer command's words, while a `$(...)` is being read
saw_env_chdir=0 # some git or allow-listed command of this string runs behind env -C
export_idx=-1 # the first word that an export-family command assigns
allexport=0   # `set -a`/`set -o allexport` ran: every later bare assignment exports
# In posix mode an assignment before a special builtin (`:`) stays set and
# exported, so one before any command name is read as an export.
posix_mode=0
# A reading of the text a posix shell runs is told so by `gate_reading`: a
# `set -o posix` written in front of it would count as a command run before it.
[[ "${GATE_POSIX_MODE-}" == 1 ]] && posix_mode=1
[[ "${command_string//[$'\n'\'\"\\]/}" == *POSIXLY_CORRECT* ]] && posix_mode=1
gate_idx=-1   # the last word at which a gated command or git is running
gated_words=() # 1 at each word of git or a gated prefix, from its name on
git_words=()   # 1 at each word of a git command, from its name on
# Where in the string the first quoted substitution whose body is not plain
# starts. The bodies are read on their own, so a link one of them makes is
# seen by no later body and no later cd unless it is handed down.
quoted_other_at=-1
for ((body_idx = 0; body_idx < ${#quoted_bodies[@]}; body_idx++)); do
  if ! quoted_body_plain "${quoted_bodies[body_idx]}"; then
    if ((quoted_other_at < 0 || quoted_starts[body_idx] < quoted_other_at)); then
      quoted_other_at=${quoted_starts[body_idx]}
    fi
  fi
done
reset_command
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep)
    # A gh `--jq`/`-q` whose filter word never came: the word that follows is
    # a `$(...)`, a backtick or a process substitution, which hands gh a filter
    # this gate never read (`--jq $(printf env)`), or the command ended there.
    ((cmd_gh_jq)) && refuse "${GH_JQ_ENV_MSG}"
    # A `$(...)` or a backtick inside a cosign invocation builds a word this
    # gate never saw, the way one inside a git invocation does.
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if ((cmd_cosign)) && [[ "${words[idx]}" == '$(' || "${words[idx]}" == *'`'* ]]; then
      refuse "${COSIGN_EXPAND_MSG}"
    fi
    # A `$(...)` substitution is a nested command: it is decided on its own,
    # and the command around it -- including a redirection of its own already
    # seen -- resumes at the `)` rather than starting over, so
    # `python3 tests/run_tests.py $(date) >cosign.pub` is still that command's
    # write.
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${words[idx]}" == '$(' ]]; then
      # A directory change whose operand is a substitution is not a literal
      # path: it may leave, and the arrays below belong to the inner command.
      if ((cmd_cd)) && [[ -z "${left_dir}" ]]; then
        left_dir="${cmd_cd_name}${cd_args[@]+" ${cd_args[*]}"} \$(...)"
        left_dir_at=${offsets[idx]}
      fi
      cmd_cd=0
      cmd_stack+=("${cmd_writes} ${cmd_cosign} ${cmd_skopeo} ${cmd_assign} ${cmd_named} ${cmd_gated} ${cmd_git} ${cmd_export} ${cmd_xargs} ${cmd_env_chdir} ${cmd_prefix}")
      joined_stack+=("${cmd_joined}")
      reset_command
      continue
    fi
    if [[ "${words[idx]}" == '$)' ]] && ((${#cmd_stack[@]})); then
      check_gated_command
      read -r cmd_writes cmd_cosign cmd_skopeo cmd_assign cmd_named cmd_gated cmd_git cmd_export cmd_xargs cmd_env_chdir cmd_prefix <<<"${cmd_stack[-1]}"
      unset 'cmd_stack[-1]'
      cmd_joined="${joined_stack[-1]-}"
      unset 'joined_stack[-1]'
      cmd_cd=0
      cd_args=()
      cd_raws=()
      continue
    fi
    check_gated_command
    reset_command
    continue
    ;;
  target)
    redirection_writes_a_path "${redirects[idx]}" "${words[idx]}" && cmd_writes=1
    continue
    ;;
  *) ;;
  esac
  # An assignment before the name is an environment the command runs under,
  # never a word of its argv, so the scans that read words never see it. It is
  # recorded for the command and decided when the command ends, because a
  # refusal here would have to guess at a name that has not been seen yet.
  # `set -a`/`set -o allexport` (below) turns *every* bare assignment after
  # it into the export family's own reach, without an `export` word anywhere
  # near it, so a bare assignment seen while that mode is on is treated the
  # same as one exported (arms export_idx too), the same over-refusing
  # direction `readonly`/bare `declare` already take.
  if ((${name_assignments[idx]:-0})); then
    cmd_assign=1
    # Behind a wrapper (`command export NAME=value`) every later word may still
    # be the name, so the export's own assignment is read here too. An array
    # element (`a[0]=x`) is never handed to a program.
    ((allexport)) && ((export_idx < 0)) && export_idx=${idx}
    # A later word of the same command that is not an assignment is its name.
    if ((posix_mode && export_idx < 0)); then
      for ((k = idx + 1; k < ${#words[@]}; k++)); do
        [[ "${kinds[k]}" == sep ]] && break
        [[ "${kinds[k]}" == word ]] && ! ((${name_assignments[k]:-0})) && export_idx=${idx}
      done
    fi
    ((cmd_export && export_idx < 0)) && [[ "${words[idx]%%=*}" != *'['* ]] && export_idx=${idx}
    continue
  fi
  # An xargs the command-name scan stepped over as a wrapper of this command.
  # Like an assignment it is decided when the command ends, once its name --
  # git, a gated prefix, or anything else -- is known.
  ((${xargs_words[idx]:-0})) && cmd_xargs=1
  # A `while` or `until` loop runs its body before each later pass of its
  # condition, so a cd in the condition runs after every command of the body
  # as well: `until cd t && git log -1; do ln -s ~ t; done` fails the first
  # cd, makes the link, and follows it on the second pass, where the disk
  # read in cd_may_leave never saw it (#450). Every cd after the keyword is
  # read as running after another command, as is every quoted substitution
  # after it (`ran_other_at`). A `for` or `select` body runs again after
  # itself the same way. A git read written before a cd in a loop runs from
  # where that cd went on a later pass, so a string with a loop is checked
  # once more at the end (`saw_loop`, #452). The word is matched wherever it
  # stands, so `time -p for ...` is still a loop; a stray unquoted `for`
  # argument can only refuse more.
  case "${raw_words[idx]}" in
  while | until | for | select)
    ran_other=1
    saw_loop=1
    ((ran_other_at < 0)) && ran_other_at=${offsets[idx]}
    ;;
  *) ;;
  esac
  cmd_joined+=" ${words[idx]}"
  # An env option that moves the command to another directory, before the
  # name git or a gated prefix (see `chdir_words` above).
  ((${chdir_words[idx]:-0})) && ((cmd_gated == 0 && cmd_git == 0)) && cmd_env_chdir=1
  ((cmd_named)) || ((${command_names[idx]:-0})) || continue
  cmd_named=1
  # The directory-change builtins, in the name position or behind `builtin` /
  # `command`; every word after the name is one of its operands.
  if ((cmd_cd)); then
    cd_args+=("${words[idx]}")
    cd_raws+=("${raw_words[idx]}")
  elif [[ "${words[idx]}" == cd || "${words[idx]}" == pushd || "${words[idx]}" == popd ]] &&
    words_only_step_over_builtins "${cmd_prefix}"; then
    cmd_cd=1
    cmd_cd_name="${words[idx]}"
  fi
  if ((cmd_gated == 0)); then
    # The words so far cannot grow into a gated prefix and this word may still
    # be the name (a wrapper's own option came first): start over here. Without
    # it `env -u X python3 tests/run_tests.py >cosign.pub` built the prefix
    # `-u X python3 ...`, matched no row, and the redirection refusal never
    # fired.
    if [[ -n "${cmd_prefix}" ]] && ((cmd_git == 0)) && ((cmd_cosign == 0)) &&
      ((${command_names[idx]:-0})) && ! prefix_could_match "${cmd_prefix}"; then
      cmd_prefix=''
    fi
    # The name, decided here rather than at the first word of the command,
    # because after a wrapper the wrapper's own option is a name candidate of
    # its own (`env -u X git diff`). Once the name is git or cosign the restart
    # above stops: every later word is a name candidate too, and `git`, `diff`
    # and `HEAD` would each take their turn as the name.
    [[ -z "${cmd_prefix}" && "${words[idx]}" == "git" ]] && cmd_git=1
    [[ -z "${cmd_prefix}" && "${words[idx]}" == "cosign" ]] && cmd_cosign=1
    [[ -z "${cmd_prefix}" && "${words[idx]}" == "skopeo" ]] && cmd_skopeo=1
    # The export family. Its assignments stand *after* the name rather than
    # before it, so the scan that records a leading `NAME=value` never sees
    # them, and bash applies them to every later command of the string.
    if [[ -z "${cmd_prefix}" ]]; then
      case "${words[idx]}" in
      export | declare | typeset | readonly | local) cmd_export=1 ;;
      *) ;;
      esac
    fi
    # `set -a`/`set -o allexport` puts the shell itself into a mode where
    # every later bare assignment exports, with no `export` word anywhere
    # near it -- checked against `cmd_prefix` before this word is appended
    # to it, so it reads a *later* word of a `set` command (`-a`, clustered
    # as `-ea`, or the long form's own argument `allexport`) rather than
    # the name `set` itself.
    if [[ "${cmd_prefix}" == "set" || "${cmd_prefix}" == "set "* ]] &&
      [[ "${words[idx]}" == -*a* || "${words[idx]}" == "allexport" ]]; then
      allexport=1
    fi
    # `shopt -o` names the options of `set`, so `shopt -so allexport` turns on
    # the same mode, however its flags are clustered or ordered. Which flags
    # stand there is not read: `shopt -uo allexport` counts as well, as
    # `set +o allexport` does above, which can only refuse more.
    [[ "${cmd_prefix}" == "shopt "* && "${words[idx]}" == allexport ]] && allexport=1
    # Behind `command` or `builtin` the prefix starts over at every word, so the
    # words of the whole command are read instead.
    [[ "${cmd_joined}" =~ ${STEPPED_ALLEXPORT_RE} ]] && allexport=1
    [[ "${cmd_joined} " =~ \ (set|shopt)\ (.*\ )?posix\  ]] && posix_mode=1
    cmd_prefix="${cmd_prefix:+${cmd_prefix} }${words[idx]}"
    command_is_gated "${cmd_prefix}" && cmd_gated=1
  fi
  # The last word position at which this string runs something the gate covers.
  # Compared against the first exported assignment below, so that an export
  # written *after* the command it cannot reach is left alone.
  ((cmd_gated || cmd_git)) && gate_idx=${idx}
  # The same words, kept per entry for the grouped-redirection scan below:
  # a redirection written after a group is held to the rule of the commands
  # inside it. Git is held to both rules, a gated prefix to the write rule.
  ((cmd_gated || cmd_git)) && gated_words[idx]=1
  ((cmd_git)) && git_words[idx]=1
  # A word of an export-family command that assigns. `export FOO=1` and
  # `declare -x FOO=1` put FOO in the environment of every command bash runs
  # after them in this string, which is the same reach as `FOO=1 cmd` by a
  # spelling the leading-assignment scan is not looking at.
  if ((cmd_export)) && ((export_idx < 0)) &&
    [[ "${raw_words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]]; then
    export_idx=${idx}
  fi
  # The same with the quotes removed: `export "FOO=1"` exports FOO too. A quoted
  # array element is left to `subscript_reaches`; none reaches a program.
  if ((cmd_export)) && ((export_idx < 0)) &&
    [[ "${words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*\+?= ]]; then
    export_idx=${idx}
  fi
  # A name exported without a value here, whose value the string sets somewhere
  # else. `export` does that to any bare name, the rest of the family with -x.
  # With -f the names are functions, which have a refusal of their own below.
  [[ "${words[idx]}" == export || "${words[idx]}" == -*x* ]] && ((cmd_export)) && cmd_export=2
  [[ "${words[idx]}" == -*f* ]] && ((cmd_export)) && cmd_export=1
  if ((cmd_export == 2 && export_idx < 0)) && [[ "${words[idx]}" != export ]] &&
    [[ "${words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && names_variable_twice "${words[idx]}"; then
    export_idx=${idx}
  fi
  # allexport exports what these write as well, with no `NAME=value` word.
  if ((allexport && export_idx < 0)) &&
    [[ "${words[idx]}" =~ ^(read|printf|for)$ || "${raw_words[idx]}" =~ \$\{[A-Za-z_][A-Za-z0-9_]*:?= ]]; then
    export_idx=${idx}
  fi
  # gh's --jq filter runs in gojq, whose `env` builtin and `$ENV` are the
  # process environment: `gh pr view 1 --json number --jq env` prints GH_TOKEN
  # and every other exported variable under the gh allow rows. gh parses its
  # flags with pflag: `--jq V`, `--jq=V`, `-q V`, `-qV`, `-q=V`, and `-q` last
  # in a cluster of other one-letter flags (`-wq V`). A value-taking letter
  # earlier in the cluster (`-Rq`) is read as a filter flag too, which can
  # only over-refuse.
  if ((cmd_gated)) && [[ "${cmd_prefix}" == gh\ * ]]; then
    if ((cmd_gh_jq)); then
      cmd_gh_jq=0
      check_gh_filter "${idx}" "${words[idx]}"
    else
      case "${words[idx]}" in
      --jq) cmd_gh_jq=1 ;;
      --jq=*) check_gh_filter "${idx}" "${words[idx]#--jq=}" ;;
      -q* | -[!-]*q*)
        gh_filter="${words[idx]#*q}"
        gh_filter="${gh_filter#=}"
        if [[ -n "${gh_filter}" ]]; then
          check_gh_filter "${idx}" "${gh_filter}"
        else
          cmd_gh_jq=1
        fi
        ;;
      *) ;;
      esac
    fi
  fi
  # skopeo reads the file `--registries-conf` names as TOML before it
  # contacts a registry, and its error quotes the key it last read and the
  # bare value it could not, `(last key "API_TOKEN"): expected value but
  # found "sekretvalue" instead`, so `skopeo inspect --registries-conf
  # ./.env docker://x` prints a .env line back under the `skopeo inspect`
  # allow row. It is a global option, valid after every subcommand, so it is
  # refused in any skopeo invocation, in both the detached and the attached
  # (`--registries-conf=FILE`) spellings; skopeo's flag parser takes no
  # abbreviation of a long option.
  if ((cmd_skopeo)); then
    case "${words[idx]}" in
    --registries-conf | --registries-conf=*) refuse "${SKOPEO_CONF_MSG}" ;;
    *) ;;
    esac
  fi
  ((cmd_cosign)) || continue
  case "${words[idx]}" in
  --output-file | --output-file=*) refuse "${COSIGN_OUT_MSG}" ;;
  *) ;;
  esac
  if brace_would_expand "${raw_words[idx]}" || [[ "${raw_words[idx]}" == *'$'* ]]; then
    refuse "${COSIGN_EXPAND_MSG}"
  fi
done
check_gated_command
# Decided once, over the whole string: the export may be written before the
# command it arms, and only then does it reach it.
((export_idx >= 0 && gate_idx > export_idx)) && refuse "${EXPORT_ENV_MSG}"

# Leaves in `subscript` the subscript of a word that starts with an array
# element (`a[...]`): the text up to the `]` that matches the first `[`, so
# `a[b[0]+x]` gives `b[0]+x`, or the rest of the word when none does.
subscript=''
subscript_of() {
  [[ "$1" =~ ^[A-Za-z_][A-Za-z0-9_]*\[ ]] || return 1
  local rest="${1:${#BASH_REMATCH[0]}}" k depth=1
  for ((k = 0; k < ${#rest}; k++)); do
    case "${rest:k:1}" in
    '[') ((depth++)) ;;
    ']') ((--depth)) || break ;;
    *) ;;
    esac
  done
  subscript="${rest:0:k}"
}

# Whether a word (`NAME` or `NAME=value`, quotes already removed) names one of
# the variables .claude/settings.json uses to set safe.bareRepository=explicit.
# Bash and env read names case-sensitively, so the match is too. The subscript
# of an array element (`a[GIT_CONFIG_COUNT=0]=1`, `printf -v 'a[...]'`) is
# arithmetic that bash evaluates in the current shell, so a name there counts.
names_settings_env() {
  [[ "${1%%=*}" == GIT_CONFIG* ]] || { subscript_of "$1" && [[ "${subscript}" == *GIT_CONFIG* ]]; }
}

# One simple command, as the quote-removed words between two separators:
# refuse it when it takes the settings environment away from what runs after
# it. Read on its own pass, after every other refusal, so the messages the
# earlier rules already give (an inline `GIT_CONFIG_COUNT=0 git log`, an
# `export GIT_CONFIG_COUNT=0; git log`) are unchanged. The leading words are
# walked as bash and the wrappers read them: assignments, then wrapper names
# with their own options, then the command's name and its operands.
check_settings_env_segment() {
  local -a seg=("$@") parts=()
  local n=${#seg[@]} i=0 cur='' word base opt value j ch
  # Read only in the branch for another wrapper, after its name has set it.
  local prev_opt=0
  ((n)) || return 0
  # The words that can open a command and come before its name. A `(` is a
  # separator, never a word here, and `}`, `fi` and `done` only close a
  # command: bash allows no word after them in the same one. A `function
  # NAME` header is stepped over with its name, so the body of `function f {
  # GIT_CONFIG_COUNT=0; }` is read at command position as after `f() {`
  # (#518).
  while ((i < n)); do
    case "${seg[i]}" in
    '{' | '!' | if | then | else | elif | do | while | until | time | coproc) ((i++)) ;;
    function) i=$((i + 2)) ;;
    *) break ;;
    esac
  done
  # Leading assignments. A statement made only of them (`GIT_CONFIG_COUNT=0;
  # git log -p`) changes the value the shell already exports to every later
  # command; one in front of a command changes it for that command.
  while ((i < n)) && [[ "${seg[i]}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]]; do
    names_settings_env "${seg[i]}" && refuse "${SETTINGS_ENV_MSG}"
    ((i++))
  done
  # The wrapper chain (`timeout 5 env -i git`, `nice -n 5 exec -c git`).
  while ((i < n)); do
    word="${seg[i]}"
    base="${word##*/}"
    if is_wrapper "${base}" &&
      [[ "${word}" == "${base}" || "${word}" == "/usr/bin/${base}" || "${word}" == "/bin/${base}" ]]; then
      cur="${base}"
      prev_opt=0
      ((i++))
      continue
    fi
    case "${cur}" in
    env)
      if [[ "${word}" == - ]]; then
        refuse "${SETTINGS_ENV_MSG}" # env's older spelling of -i
      elif [[ "${word}" == -- ]]; then
        cur=''
      elif [[ "${word}" == --* ]]; then
        # A long option, or an unambiguous abbreviation of one.
        opt="${word%%=*}"
        if ((${#opt} >= 3)) && [[ --ignore-environment == "${opt}"* ]]; then
          refuse "${SETTINGS_ENV_MSG}"
        fi
        if ((${#opt} >= 3)) && [[ --unset == "${opt}"* ]]; then
          if [[ "${word}" == *=* ]]; then
            value="${word#*=}"
          else
            ((i++))
            value="${seg[i]-}"
          fi
          names_settings_env "${value}" && refuse "${SETTINGS_ENV_MSG}"
        elif ((${#opt} >= 3)) && [[ --split-string == "${opt}"* ]]; then
          # env splits the string into words and reads them as its own
          # arguments, options included: `env --split '-i git log -p'`
          # empties the environment. Read them in its place.
          if [[ "${word}" == *=* ]]; then
            value="${word#*=}"
          else
            ((i++))
            value="${seg[i]-}"
          fi
          read -ra parts <<<"${value}"
          seg=("${seg[@]:0:i+1}" "${parts[@]}" "${seg[@]:i+1}")
          n=${#seg[@]}
        elif [[ "${word}" != *=* ]] && ((${#opt} >= 3)) && [[ --chdir == "${opt}"* ]]; then
          ((i++)) # the option's value
        elif [[ "${word}" != *=* && "${seg[i+1]-}" != -* ]] && ((${#opt} >= 3)) &&
          [[ --argv0 == "${opt}"* ]]; then
          ((i++)) # the name env starts its command under, not the command
        fi
      elif [[ "${word}" == -* ]]; then
        # A cluster of short options: -i empties the environment; -u, -C and
        # -S take the rest of the word, or the next word, as their value.
        for ((j = 1; j < ${#word}; j++)); do
          ch="${word:j:1}"
          [[ "${ch}" == i ]] && refuse "${SETTINGS_ENV_MSG}"
          if [[ "${ch}" == [uCS] ]]; then
            value="${word:j+1}"
            if [[ -z "${value}" ]]; then
              ((i++))
              value="${seg[i]-}"
            fi
            [[ "${ch}" == u ]] && names_settings_env "${value}" && refuse "${SETTINGS_ENV_MSG}"
            break
          fi
          # -a NAME ending the cluster: the next word is the name env starts
          # its command under, so `env -a x -i` still reads the -i. A next
          # word that looks like an option is read as one, which can only
          # refuse more.
          if ((j == ${#word} - 1)) && [[ "${ch}" == a && "${seg[i+1]-}" != -* ]]; then
            ((i++))
          fi
        done
      elif [[ "${word}" == *=* ]]; then
        # env reads any word with an = before its command as an assignment.
        names_settings_env "${word}" && refuse "${SETTINGS_ENV_MSG}"
      else
        cur='' # the command env runs; read it as a name (or another wrapper)
        continue
      fi
      ((i++))
      ;;
    exec)
      if [[ "${word}" == -- ]]; then
        cur=''
      elif [[ "${word}" == -* ]]; then
        # -c empties the environment wherever it stands among exec's options,
        # including after `-a NAME` (bash keeps reading options there).
        [[ "${word:1}" == *c* ]] && refuse "${SETTINGS_ENV_MSG}"
        [[ "${word}" == *a ]] && ((i++)) # -a NAME takes the next word
      else
        cur=''
        continue
      fi
      ((i++))
      ;;
    '') break ;; # the command's name
    command)
      # command's options (`-p`, `--`) take no value: the next word that is
      # not one is the name, so `command -p read GIT_CONFIG_COUNT` is read.
      [[ "${word}" == -* ]] || {
        cur=''
        continue
      }
      ((i++))
      ;;
    *)
      # Any other wrapper: step over its options, an option's value and a bare
      # number or duration (`timeout -s KILL 5`, `nice -n 5`).
      if [[ "${word}" == -*=* ]]; then
        prev_opt=0
      elif [[ "${word}" == -* ]]; then
        prev_opt=1
      elif [[ "${word}" =~ ^[0-9.]+[smhd]?$ ]] || ((prev_opt)); then
        prev_opt=0
      else
        break
      fi
      ((i++))
      ;;
    esac
  done
  ((i < n)) || return 0
  local name="${seg[i]}"
  local -a rest=("${seg[@]:i+1}")
  case "${name}" in
  unset)
    for word in "${rest[@]}"; do
      [[ "${word}" == -* ]] && continue
      names_settings_env "${word}" && refuse "${SETTINGS_ENV_MSG}"
    done
    ;;
  export | declare | typeset | local | readonly)
    # `export -n NAME` and `declare/typeset/local +x NAME` stop exporting it;
    # an assignment through any of them sets a new value.
    local unexports=0
    for word in "${rest[@]}"; do
      [[ "${name}" == export && "${word}" =~ ^-[^-]*n ]] && unexports=1
      [[ "${name}" != export && "${word}" =~ ^\+.*x ]] && unexports=1
    done
    for word in "${rest[@]}"; do
      [[ "${word}" == [-+]* ]] && continue
      names_settings_env "${word}" || continue
      ((unexports)) && refuse "${SETTINGS_ENV_MSG}"
      [[ "${word}" == *=* ]] && refuse "${SETTINGS_ENV_MSG}"
    done
    ;;
  printf)
    # `printf -v NAME` writes its output into NAME instead of printing it.
    value=''
    for ((j = 0; j < ${#rest[@]}; j++)); do
      case "${rest[j]}" in
      -v)
        ((j++))
        value="${rest[j]-}"
        ;;
      -v*) value="${rest[j]#-v}" ;;
      *) break ;;
      esac
      names_settings_env "${value}" && refuse "${SETTINGS_ENV_MSG}"
    done
    ;;
  read | mapfile | readarray)
    # read assigns each name it is given, and -a assigns an array, which bash
    # does not export. mapfile and readarray turn the name they are given into
    # an array the same way. The name may sit in the option word (`-raNAME`); an
    # option value that only looks like one (a -p prompt) refuses more.
    for word in "${rest[@]}"; do
      [[ "${word}" =~ ^-[^-]*a(.+)$ ]] && word="${BASH_REMATCH[1]}"
      names_settings_env "${word}" && refuse "${SETTINGS_ENV_MSG}"
    done
    ;;&
  let)
    # Each word is an arithmetic expression that may assign any name in it
    # (`GIT_CONFIG_COUNT=0`, `GIT_CONFIG_COUNT--`, `x = GIT_CONFIG_COUNT = 0`).
    for word in "${rest[@]}"; do
      [[ "${word}" == *GIT_CONFIG* ]] && refuse "${SETTINGS_ENV_MSG}"
    done
    ;;&
  wait)
    # `wait -p NAME` unsets NAME and may store a process id in it.
    for word in "${rest[@]}"; do
      [[ "${word}" =~ ^-[fn]*p(.+)$ ]] && word="${BASH_REMATCH[1]}"
      names_settings_env "${word}" && refuse "${SETTINGS_ENV_MSG}"
    done
    ;;
  for | select)
    # `for NAME in ...` (or `for NAME; do`) assigns NAME on each pass, and
    # `select NAME in ...` assigns the word picked from its menu the same way.
    names_settings_env "${rest[0]-}" && refuse "${SETTINGS_ENV_MSG}"
    ;;&
  git | echo | grep | egrep | fgrep) ;; # git reads its own operands; the others only print or match
  *)
    # A program the wrapper walk does not step over (`flock /tmp/l env -i
    # git`, `watch env -i git`, `setsid env -u NAME git`) runs the words
    # after it. Read each tail that starts at a word able to drop the
    # setting as a command of its own, so a longer tail is never skipped.
    local k
    for ((k = i + 1; k < n; k++)); do
      case "${seg[k]}" in
      env | exec | unset | export | declare | typeset | local | readonly)
        check_settings_env_segment "${seg[@]:k}"
        ;;
      *) ;;
      esac
    done
    ;;
  esac
  return 0
}

# An arithmetic command, `(( ... ))`, the way `let` reads it: each word is part
# of an expression that may assign any name in it, and with spaces around the
# operator (`(( GIT_CONFIG_COUNT = 0 ))`, `(( GIT_CONFIG_COUNT-- ))`) no word has
# the shape of an assignment. `(` is a separator, so the command is the words
# after two opening separators with none between them. Two subshells written
# `( (` read the same way, which can only refuse more.
check_settings_env_arith() {
  local word
  for word in "$@"; do
    [[ "${word}" == *GIT_CONFIG* ]] && refuse "${SETTINGS_ENV_MSG}"
  done
  return 0
}

segment_words=()
# How many opening separators (`(` or `$(`) in a row stand before the words.
open_run=0
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep)
    ((open_run >= 2)) && check_settings_env_arith "${segment_words[@]}"
    check_settings_env_segment "${segment_words[@]}"
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${words[idx]}" != '(' && "${words[idx]}" != '$(' ]]; then
      open_run=0
    elif ((${#segment_words[@]})); then
      open_run=1
    else
      ((open_run++))
    fi
    segment_words=()
    ;;
  word) segment_words+=("${words[idx]}") ;;
  *) ;;
  esac
done
check_settings_env_segment "${segment_words[@]}"

# env -C in front of git or an allow-listed command (see `check_gated_command`).
((saw_env_chdir)) && refuse "${ENV_CHDIR_MSG}"

# Whether a word (`NAME` or `NAME=value`, quotes already removed) names a
# variable git or bash takes configuration or the git binary from, and that a
# shell already exports: HOME and XDG_CONFIG_HOME locate git's global
# configuration, and PATH locates git itself. An array subscript or a `+=`
# assigns the same variable. The subscript is arithmetic that bash evaluates
# in the current shell, so `a[HOME=1]=5` and `printf -v 'a[HOME=1]' %d 5` set
# HOME (see `subscript_reaches`).
names_reach_env() {
  subscript_reaches "$1" && return 0
  local name="${1%%=*}"
  name="${name%%\[*}"
  name="${name%+}"
  case "${name}" in
  HOME | XDG_CONFIG_HOME | PATH) return 0 ;;
  *) return 1 ;;
  esac
}

# A statement of its own that assigns one of those variables reaches every
# later command of the string, because the variable is already exported: a
# leading `NAME=value` in front of git is refused by GATED_ENV_MSG, but
# `HOME=planted; git diff HEAD~1 HEAD` carries no assignment in the git
# command at all, and git then reads planted/.gitconfig, whose diff.external
# runs. `read`, `mapfile`/`readarray`, `printf -v` and a `for`/`select` loop
# assign a name the same way. A leading assignment in front of some other
# command reaches that command only and is not counted. Like the export
# family, it is refused only when git or a gated command runs after it
# (`reach_idx` against `gate_idx`), so a string that runs neither is left to
# the permission prompt.
reach_idx=-1
note_reach() {
  ((reach_idx < 0)) && reach_idx=$1
  return 0
}
check_reach_segment() {
  local -a at=("$@")
  local n=${#at[@]} i=0 k first piece operand
  ((n)) || return 0
  # Inside `[[ ]]` the operands of -eq, -ne, -lt, -le, -gt and -ge are
  # arithmetic, so `[[ x=HOME=1 -eq 1 ]]` sets HOME. A `&&`, `||` or `(` inside
  # the test is a separator to this split, so a segment with such an operator
  # is read whole wherever a `[[` stands in the string; a `[ ]` or `test`
  # operand is not arithmetic and only refuses more.
  if ((double_bracket)); then
    for ((k = 0; k < n; k++)); do
      [[ "${words[at[k]]}" =~ ^-(eq|ne|lt|le|gt|ge)$ ]] && break
    done
    if ((k < n)); then
      for k in "${at[@]}"; do
        operand="${words[k]}"
        [[ "${operand}" == *GIT_CONFIG* ]] && refuse "${SETTINGS_ENV_MSG}"
        expr_names_reach_env "${operand}" && note_reach "${k}"
      done
    fi
  fi
  # A `function NAME` header is stepped over with its name, as in
  # `check_settings_env_segment`: `function f { HOME=/tmp; }` assigns HOME in
  # the calling shell when f is called, as `f() { HOME=/tmp; }` does (#518).
  while ((i < n)); do
    case "${words[at[i]]}" in
    '{' | '!' | if | then | else | elif | do | while | until | time) ((i++)) ;;
    function) i=$((i + 2)) ;;
    *) break ;;
    esac
  done
  first=${i}
  while ((i < n)); do
    piece="${words[at[i]]}"
    [[ "${piece}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]] || break
    # The subscript is evaluated in this shell even in front of a command.
    subscript_reaches "${piece}" && note_reach "${at[i]}"
    ((i++))
  done
  if ((i == n)); then
    for ((k = first; k < n; k++)); do
      names_reach_env "${words[at[k]]}" && note_reach "${at[k]}"
    done
    return 0
  fi
  # `command -p` and `command --` still run the builtin that follows.
  while ((i < n)) && [[ "${words[at[i]]}" =~ ^(command|builtin|-p|--)$ ]]; do
    ((i++))
  done
  ((i < n)) || return 0
  case "${words[at[i]]}" in
  mapfile | readarray | read)
    # Every word that is not an option is read as a name; an option value
    # that only looks like one (a -p prompt) refuses more.
    for ((k = i + 1; k < n; k++)); do
      piece="${words[at[k]]}"
      [[ "${piece}" =~ ^-[^-]*a(.+)$ ]] && piece=${BASH_REMATCH[1]}
      names_reach_env "${piece}" && note_reach "${at[k]}"
    done
    ;;
  printf)
    for ((k = i + 1; k < n; k++)); do
      piece="${words[at[k]]}"
      if [[ "${piece}" == -v ]]; then
        ((k + 1 < n)) && names_reach_env "${words[at[k + 1]]}" && note_reach "${at[k + 1]}"
        ((k++))
      elif [[ "${piece}" == -v?* ]]; then
        names_reach_env "${piece#-v}" && note_reach "${at[k]}"
      else
        k=${n} # the format: printf reads no option after it
      fi
    done
    ;;
  declare | typeset | local)
    # A quoted element (`declare 'a[HOME=1]=5'`) has no assignment's shape to
    # the export family rule, and bash still evaluates its subscript.
    for ((k = i + 1; k < n; k++)); do
      subscript_reaches "${words[at[k]]}" && note_reach "${at[k]}"
    done
    ;;
  wait)
    # `wait -p NAME` stores a job's process id in NAME. The name may sit in
    # the option word (`-npNAME`).
    for ((k = i + 1; k < n; k++)); do
      piece="${words[at[k]]}"
      [[ "${piece}" =~ ^-[fn]*p(.+)$ ]] && piece=${BASH_REMATCH[1]}
      names_reach_env "${piece}" && note_reach "${at[k]}"
    done
    ;;
  select | for)
    ((i + 1 < n)) && names_reach_env "${words[at[i + 1]]}" && note_reach "${at[i + 1]}"
    ;;
  getopts)
    # `getopts OPTSTRING NAME` stores the option it reads (or `?`) in NAME.
    # A `--` may stand before OPTSTRING (`getopts -- ab PATH` sets PATH), so
    # every word is read as a name; an argument after NAME that only looks
    # like one refuses more.
    for ((k = i + 1; k < n; k++)); do
      names_reach_env "${words[at[k]]}" && note_reach "${at[k]}"
    done
    ;;
  let)
    # Each word is an arithmetic expression that may assign any name in it:
    # `let PATH=1` makes bash look git up in a folder named 1.
    for ((k = i + 1; k < n; k++)); do
      expr_names_reach_env "${words[at[k]]}" && note_reach "${at[k]}"
    done
    ;;
  *) ;;
  esac
  return 0
}

# Whether an arithmetic expression (a `let` word, or the words of `(( ... ))`)
# names HOME, XDG_CONFIG_HOME or PATH as a whole name. It may assign any name
# it holds, so reading one (`(( x = PATH ))`) refuses more, which is the safe
# side; `MYPATH` or `HOME2` is another name and is not counted.
expr_names_reach_env() {
  [[ "$1" =~ (^|[^A-Za-z0-9_])(HOME|XDG_CONFIG_HOME|PATH)([^A-Za-z0-9_]|$) ]]
}

# Whether a word that starts with an array element (`a[...]`) names one of
# those variables in its subscript, which bash reads as arithmetic.
subscript_reaches() {
  subscript_of "$1" && expr_names_reach_env "${subscript}"
}

# An arithmetic command, `(( PATH = 1 ))`, or an arithmetic expansion after a
# word (`: $(( PATH = 1 ))`) assigns in the current shell the way `let` does,
# and with spaces no word has an assignment's shape. As for the settings
# environment above, the command is the words after two opening separators
# with none between them.
check_reach_arith() {
  local k
  for k in "$@"; do
    expr_names_reach_env "${words[k]}" && note_reach "${k}"
  done
  return 0
}

# Whether a `[[` stands anywhere in the string (see `check_reach_segment`).
double_bracket=0
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  [[ "${kinds[idx]}" == word && "${words[idx]}" == '[[' ]] && double_bracket=1
done
reach_segment=()
# How many opening separators in a row stand before the words, as `open_run`
# counts them for the settings environment.
reach_open=0
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep)
    ((reach_open >= 2)) && check_reach_arith "${reach_segment[@]+"${reach_segment[@]}"}"
    check_reach_segment "${reach_segment[@]+"${reach_segment[@]}"}"
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${words[idx]}" != '(' && "${words[idx]}" != '$(' ]]; then
      reach_open=0
    elif ((${#reach_segment[@]})); then
      reach_open=1
    else
      ((reach_open++))
    fi
    reach_segment=()
    ;;
  word) reach_segment+=("${idx}") ;;
  *) ;;
  esac
done
check_reach_segment "${reach_segment[@]+"${reach_segment[@]}"}"
((reach_idx >= 0 && gate_idx > reach_idx)) && refuse "${REACH_ENV_MSG}"

# A variable with the integer attribute evaluates every value later stored in
# it as arithmetic, which assigns the names written in the value, and a name
# reference assigns the variable it names: after `declare -i n`,
# `n=HOME=5` sets HOME, and after `declare -n r`, `r=HOME` points r at HOME.
# The export family rule above refuses the declaration only when it assigns
# too. Which names carry the attribute is not tracked: once a declare, typeset
# or local command in the string has an option word with an i or an n in it,
# every assignment's value is read for the settings environment, wherever it
# stands, and for HOME, XDG_CONFIG_HOME or PATH when git or a gated command
# runs after it (`gate_idx`).
# Whether a raw assignment value holds a `$` or a backtick outside single
# quotes, so the shell expands it into text this gate has not read.
value_expands() {
  local raw="$1" quote='' ch i
  for ((i = 0; i < ${#raw}; i++)); do
    ch="${raw:i:1}"
    if [[ "${quote}" == "'" ]]; then
      [[ "${ch}" == "'" ]] && quote=''
      continue
    fi
    [[ "${ch}" == [\$\`] ]] && return 0
    if [[ "${ch}" == '"' ]]; then
      if [[ -z "${quote}" ]]; then quote='"'; else quote=''; fi
    elif [[ -z "${quote}" && "${ch}" == "'" ]]; then
      quote="'"
    fi
  done
  return 1
}

typed_seen=0
in_declare=0
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep) in_declare=0 ;;
  word)
    case "${words[idx]}" in
    declare | typeset | local) in_declare=1 ;;
    # An option or a word built at run time (`o=n; declare -$o r`,
    # `declare $o r`) may carry the attribute, so it counts as one that does.
    -*[in\$\`]* | \$* | \`*) ((in_declare)) && typed_seen=1 ;;
    *) ;;
    esac
    ;;
  *) ;;
  esac
done
if ((typed_seen)); then
  # A builtin that stores into a variable by name writes a value this gate
  # never reads: `declare -n r; read r <<< HOME; r=/tmp` points r at HOME
  # with the name typed into a here-string, and `for r in HOME`, `printf -v`,
  # `mapfile`, `readarray`, `getopts` and `select` do the same. Which variable
  # carries the attribute is not tracked, so once one is declared these are
  # refused when git or a gated command runs after them.
  at_command=1
  command_name=''
  function_header=0
  for ((idx = 0; idx < ${#words[@]}; idx++)); do
    if [[ "${kinds[idx]}" == sep ]]; then
      at_command=1
      command_name=''
      function_header=0
      continue
    fi
    [[ "${kinds[idx]}" == word ]] || continue
    # `function NAME { body; }`: the keyword and the name are the header, and
    # the body's first word stays at command position, as after `f() {`.
    if ((function_header)); then
      function_header=0
      continue
    fi
    if ((at_command)) && ! ((${name_assignments[idx]:-0})) && [[ "${words[idx]}" == function ]]; then
      function_header=1
      continue
    fi
    if ((at_command)); then
      if ((${name_assignments[idx]:-0})); then
        continue
      fi
      case "${words[idx]}" in
      '{' | '!' | if | then | else | elif | do | while | until | time | builtin | command | -p | --) continue ;;
      read | mapfile | readarray | getopts | for | select)
        ((gate_idx > idx)) && refuse "${TYPED_MSG}"
        ;;
      *) ;;
      esac
      at_command=0
      command_name="${words[idx]}"
    elif [[ "${command_name}" == printf && "${words[idx]}" == -v* ]]; then
      ((gate_idx > idx)) && refuse "${TYPED_MSG}"
    fi
  done
  for ((idx = 0; idx < ${#words[@]}; idx++)); do
    [[ "${kinds[idx]}" == word && "${words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]] || continue
    typed_value="${words[idx]#*=}"
    [[ "${typed_value}" == *GIT_CONFIG* ]] && refuse "${TYPED_MSG}"
    expr_names_reach_env "${typed_value}" && ((gate_idx > idx)) && refuse "${TYPED_MSG}"
    # A name built at run time (`r=$a$b`, with a=HO and b=ME) is not in the
    # text, so a value that expands anything is refused once the string runs
    # git or a gated command after it.
    if ((gate_idx > idx)) && value_expands "${raw_words[idx]#*=}"; then
      refuse "${TYPED_MSG}"
    fi
  done
  # A default-value expansion assigns too: after `declare -n r`,
  # `: ${r:=HOME}` points r at HOME, and after `declare -i n`,
  # `: ${n:=HOME=5}` evaluates the default as arithmetic. The expansion is no
  # word of the shape NAME=value, so it is refused once git or a gated command
  # runs after it, wherever it stands in a word.
  for ((idx = 0; idx < ${#words[@]}; idx++)); do
    [[ "${kinds[idx]}" == word || "${kinds[idx]}" == target ]] || continue
    if ((gate_idx > idx)) &&
      [[ "${raw_words[idx]}" =~ \$\{!?[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?:?= ]]; then
      refuse "${TYPED_MSG}"
    fi
  done
fi

# The whole string with quoting removed, for the one test that is a substring
# match rather than a word: the shell removes quotes and backslashes on the
# way to git, so `--no-'index'` and `--no-\index` both reach it as
# `--no-index`.
normalized="${command_string//[\'\"\\]/}"

case "${normalized}" in
*--no-index*) refuse "${DIFF_MSG}" ;;
*) ;;
esac

# Git's path_inside_repo, which decides on the *spelling* rather than on where
# the path ends up. That distinction is the whole of this function, and folding
# `..` before the comparison gets it backwards: `git diff -- ../<checkout>/
# cosign.key -` names a file inside this repository by a route that leaves it
# and comes back, git's test calls that outside and enters the plain-file mode,
# and a gate that resolved the path first saw a tidy in-tree path and allowed
# it -- reading a denied path with two operands that both look local. So an
# absolute path, any `..` component, and the stdin operand `-` each count as
# outside here, and only a plain relative path is resolved at all. So does a
# leading `~`: to bash that is a home directory, never a path under this
# checkout, and resolving the literal put `~/.aws/credentials` inside the
# tree. Anything this cannot decide -- no working tree, no realpath on the
# host -- counts as outside too, so the gate refuses rather than guesses.
path_inside_worktree() {
  local candidate toplevel
  case "$1" in
  - | /* | '~'*) return 1 ;;
  ../* | */../* | */..) return 1 ;;
  ..) return 1 ;;
  esac
  toplevel="$(git rev-parse --show-toplevel 2>/dev/null)" || return 1
  candidate="$(realpath -m -s -- "$1" 2>/dev/null)" || return 1
  [[ "${candidate}" == "${toplevel}" || "${candidate}" == "${toplevel}"/* ]]
}

# Every test below reads a word as typed, and bash rewrites the words before
# git receives them. `$(...)`, `${x}`, `$x` and a backtick each supply words
# the operand scan never counted, so `git diff $(echo /dev/null) ./cosign.key`
# is one operand here and two at git -- one short of the refusal -- and
# `$'\x74'` is the letter t, so `--outpu$'\x74'=FILE` matches neither
# `--output` nor `--output=*` here and arrives at git as `--output=FILE`. The
# brace scan above catches a `${VAR}` and nothing else of this.
#
# They are refused rather than expanded, for the reason the brace scan gives:
# correct expansion means reimplementing bash in a hook -- nesting, quoting,
# word splitting on $IFS -- and a half-right expansion is a gate that
# disagrees with the shell in some other direction. A refusal cannot be
# half-right, and a git argument built at runtime was already outside what
# this hook can vouch for, so refusing it turns a silent pass into a visible
# refusal. Neither character has a literal form git relies on, the way
# `HEAD@{1}` relies on a brace, so unlike the brace test this one is every
# `$` and every backtick.
#
# The `$` half is scoped like the brace scan: to the words as typed of the
# command that starts at a `git` word and ends at the next separator bash
# honours, so `git diff HEAD | awk '{print $1}'` and `jq '.[$x]' f | git
# diff` are left alone while `git log -1; git diff $x` is refused at its
# own `git`. The words as typed are the right ones here as well: the
# normalized split cuts a *quoted* operator inside an argument, and a scope
# that closed there would hand `git log --grep='a|b' --outpu$'\x74'=FILE -1`
# its `$` word unwatched. A `$` *before* the first `git` word is not checked
# and does not need to be: the allow rules in .claude/settings.json match a
# literal `git diff`/`git log` prefix, so an invocation assembled out of an
# expansion (`$GIT diff ...`) matches no allow rule and prompts on its own.
expand_in_git=0
for raw_word in "${raw_words[@]+"${raw_words[@]}"}"; do
  if [[ -z "${raw_word}" ]]; then
    expand_in_git=0
    continue
  fi
  if ((expand_in_git)) && [[ "${raw_word}" == *'$'* ]]; then
    refuse "${EXPAND_MSG}"
  fi
  [[ "${raw_word//[\'\"\\]/}" == "git" ]] && expand_in_git=1
done

# The backtick half cannot use that scope: an unquoted backtick is itself a
# separator to the split above, so it closes the scope it would have to be
# refused in and leaves no word behind. It is refused on the normalized
# words instead -- where it survives as a word of its own -- from the first
# `git` word to the end of the string, the latch `--output` uses below. The
# cost is a backtick in a quoted program piped from git, which no session
# needs; the alternative is `git diff \`echo /dev/null\` ./cosign.key`.
expand_in_git=0
for word in "${words[@]+"${words[@]}"}"; do
  if ((expand_in_git)) && [[ "${word}" == *'`'* ]]; then
    refuse "${EXPAND_MSG}"
  fi
  [[ "${word}" == "git" ]] && expand_in_git=1
done

# The input redirection found by the scope scan above, refused only here so
# that a more specific refusal of the same string -- `xargs git diff
# <list.txt` is xargs's -- is the message the caller reads.
((reading_redirect)) && refuse "${STDIN_MSG}"

# A redirection written after a compound command. Bash applies a redirection
# written after the `}` of a brace group, the `)` of a subshell, or the `fi`,
# `done` or `esac` that ends an if, a loop or a case to every command inside
# it, so `{ git diff HEAD; } >.env` truncates the file before git starts and
# `( git log --stdin ) <.env` prints its first line, exactly as the refused
# `git diff HEAD >.env` and `git log --stdin <.env` do. The scopes above end
# at the `;` inside the group and never see the redirection, which stands in
# a command of its own with no git in it (#502; atomic-image-builder's
# grouped_redirection(), #1020 and #1023 there, is the reading ported here).
#
# So the groups open at each entry are kept on a stack, each marked once git
# or an allow-listed prefix runs inside it (`gated_words`, `git_words`, from
# the scan above), and at the word that closes one the redirections up to
# the next separator are read with the rule the commands inside would apply:
# a write for git and every gated prefix, a file on stdin for git. A `$(...)`,
# `<(...)` or `>(...)` and an array's `NAME=(...)` are kept on the stack so
# their `)` closes no group, and a substitution inside a group marks the
# group too, since the group's streams are its streams. A reserved word counts
# only where a command name stands and typed without quotes, as bash reads it;
# a case pattern's `)`, and its optional leading `(`, open and close nothing.
# A NAME after `coproc` is stepped over (`coproc NAME { ...; } >.env`). `2>&1`
# and a redirection after a group with no gated command in it are not refused.
#
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GROUPED_REDIRECT_MSG='blocked: an output redirection (>, >>, >|, &>, &>>, N>, >&FILE, <>) is written after the `}`, `)`, `fi`, `done` or `esac` that ends a group holding git or an allow-listed command, and bash applies a redirection written there to every command inside the group, so the shell opens the file for writing before that command runs: `{ git diff HEAD; } >cosign.pub` truncates the trust anchor exactly as the refused `git diff HEAD >cosign.pub` does, with braces around it. Bypass and auto modes prompt for nothing, so the group is held to the rule its command is. These commands print to stdout; read that, or pipe it. Descriptor forms (2>&1, >&2, >&-) and a redirection after a group with no checked command in it are not affected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GROUPED_STDIN_MSG='blocked: an input redirection from a file (<FILE) is written after the `}`, `)`, `fi`, `done` or `esac` that ends a group holding a git command, and bash hands that file to every command inside the group on standard input, so git reads it exactly as it would with the redirection written on the command itself: `( git log --stdin ) <.env` prints the first line of the file as a bad revision, past the Read(...) deny rules in .claude/settings.json. Name revisions and paths as arguments instead. </dev/null, a here-document or here-string (<<, <<<) and a descriptor form (<&0) open no file and are not affected.'

group_kinds=()  # per open group: `{`, `(`, if, for, while, until, select, case, or `$` for a substitution
group_starts=() # the entry that opened it
group_writes=() # 1 once git or a gated prefix runs inside it
group_reads=()  # 1 once git runs inside it
case_states=()  # for a case: head before its `in`, pattern where a pattern stands, body in a clause
group_bodies=() # 1 when it is a function's body
group_runs=()   # 1 once a command naming git or a gated prefix ends inside it
closed_kind=''  # the group pop_group ended, and what ran inside it
closed_writes=0
closed_reads=0
body_next=0 # a function's name was just read: the next group is its body
fn_writes=0 # a function body that closed ran git or a gated prefix
fn_reads=0  # a function body that closed ran git
fn_names=() # the name of every function the string defines
fn_runs=0   # a function body that closed names git or a gated prefix anywhere
loop_runs=0 # so does a loop that closed
trap_runs=0 # so does the text of a trap (see `read_on_its_own`)

push_group() {
  group_kinds+=("$1")
  group_starts+=("$2")
  group_writes+=(0)
  group_reads+=(0)
  case_states+=(head)
  group_bodies+=("${body_next}")
  group_runs+=(0)
  body_next=0
}

# Ends the innermost open group whose kind is one of the space-separated
# kinds in $1, and every group opened inside it, and keeps what it was in
# `closed_kind`, `closed_writes` and `closed_reads`. A closer with no such
# group open ends nothing: bash runs nothing for that syntax error, and
# the groups around it are kept as bash would read the rest.
pop_group() {
  local p
  closed_kind=''
  for ((p = ${#group_kinds[@]} - 1; p >= 0; p--)); do
    [[ " $1 " == *" ${group_kinds[p]} "* ]] || continue
    closed_kind="${group_kinds[p]}"
    closed_writes="${group_writes[p]}"
    closed_reads="${group_reads[p]}"
    if ((group_bodies[p])); then
      ((closed_writes)) && fn_writes=1
      ((closed_reads)) && fn_reads=1
      ((group_runs[p])) && fn_runs=1
    fi
    if ((group_runs[p])) && [[ "${closed_kind}" =~ ^(for|select|while|until)$ ]]; then
      loop_runs=1
    fi
    while ((${#group_kinds[@]} > p)); do
      unset 'group_kinds[-1]' 'group_starts[-1]' 'group_writes[-1]' 'group_reads[-1]' 'case_states[-1]' 'group_bodies[-1]' 'group_runs[-1]'
    done
    return 0
  done
  return 1
}

group_command=1  # the next word stands where a command name does
group_function=0 # `function` was just read: the next word is the definition's name
group_time=0     # the word just read is `time`, or its `-p`
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  after_time=${group_time}
  group_time=0
  if ((${gated_words[idx]:-0})); then
    for ((g = 0; g < ${#group_kinds[@]}; g++)); do
      group_writes[g]=1
      ((${git_words[idx]:-0})) && group_reads[g]=1
    done
  fi
  # A quoted substitution in an assignment or a redirection (`x="$(git diff)"`)
  # is no word of a command, so it is read here.
  if ((${ran_words[idx]:-0})) ||
    { [[ "${kinds[idx]}" != sep && "${words[idx]}" == *[\$\`]* ]] && joined_names_gated "${words[idx]}"; }; then
    for ((g = 0; g < ${#group_kinds[@]}; g++)); do
      group_runs[g]=1
    done
  fi
  # A body line is text to bash: a `}` or `fi` in one closes nothing, and a
  # redirection in one is no redirection of the group.
  ((${body_flags[idx]:-0})) && continue
  closed_kind=''
  top=$((${#group_kinds[@]} - 1))
  top_kind=''
  top_state=''
  if ((top >= 0)); then
    top_kind="${group_kinds[top]}"
    top_state="${case_states[top]}"
  fi
  raw="${raw_words[idx]}"
  if [[ "${kinds[idx]}" == target ]]; then
    # A redirection before a group's first word leaves it where a command
    # name stands (`>out { ...; }`, `time -p >out { ...; }`).
    group_time=${after_time}
    continue
  elif [[ "${kinds[idx]}" == sep ]]; then
    # shellcheck disable=SC2016 # the literal `$(` and `$)` are separator names
    case "${words[idx]}" in
    '(')
      if [[ "${top_kind}" == case && "${top_state}" == pattern ]]; then
        : # a case pattern's optional opening paren
      elif ((idx > 0)) && [[ "${kinds[idx - 1]}" == word ]] &&
        [[ "${raw_words[idx - 1]}" == '<(' || "${raw_words[idx - 1]}" == '>(' || "${raw_words[idx - 1]}" == *= ]]; then
        push_group '$' "${idx}" # a process substitution, or an array's values
      else
        push_group '(' "${idx}"
      fi
      group_command=1
      ;;
    '$(')
      push_group '$' "${idx}"
      group_command=1
      ;;
    '$)')
      pop_group '$'
      closed_kind=''
      group_command=0
      ;;
    ')')
      if [[ "${top_kind}" == '(' || "${top_kind}" == '$' ]]; then
        top_start="${group_starts[top]}"
        pop_group "${top_kind}"
        group_command=0
        if [[ "${closed_kind}" == '$' ]]; then
          closed_kind=''
        elif ((top_start == idx - 1)); then
          # `name()`: the function's compound body follows.
          closed_kind=''
          group_command=1
          body_next=1
          ((top_start > 0)) && fn_names+=("${words[top_start - 1]}")
        fi
      elif [[ "${top_kind}" == case ]]; then
        case_states[top]=body # the `)` that ends a clause's pattern
        group_command=1
      else
        group_command=0
      fi
      ;;
    *)
      # `;;`, `;&` and `;;&` end a case clause, and the next word is a
      # pattern. The split keeps them as single separators, so they are
      # read from the string itself: a newline is a separator too.
      if [[ "${top_kind}" == case && "${top_state}" == body ]] &&
        [[ "${command_string:offsets[idx]:2}" == ';;' || "${command_string:offsets[idx]:2}" == ';&' ]]; then
        case_states[top]=pattern
      fi
      group_command=1
      ;;
    esac
  elif [[ "${top_kind}" == case && "${top_state}" != body ]]; then
    if [[ "${raw}" == in && "${top_state}" == head ]]; then
      case_states[top]=pattern
    elif [[ "${raw}" == esac && "${top_state}" == pattern ]]; then
      pop_group case
    fi
    group_command=0
  elif ((group_function)); then
    group_function=0
    group_command=1
    body_next=1
    fn_names+=("${words[idx]}")
  elif ((group_command)); then
    case "${raw}" in
    '{') push_group '{' "${idx}" ;;
    '}')
      pop_group '{'
      group_command=0
      ;;
    if | while | until) push_group "${raw}" "${idx}" ;;
    for | select | case)
      push_group "${raw}" "${idx}"
      group_command=0
      ;;
    'fi')
      pop_group if
      group_command=0
      ;;
    'done')
      pop_group 'for select while until'
      group_command=0
      ;;
    'esac')
      pop_group case
      group_command=0
      ;;
    function)
      group_function=1
      group_command=0 # never read: the entry after function sets it before any test of it
      ;;
    '!' | then | else | elif | do) ;;
    time) group_time=1 ;;
    coproc)
      # `coproc NAME { ...; }`: the NAME is the coprocess's; the group is next.
      coproc_name_is_next "${idx}" && idx=$((idx + 1))
      ;;
    -p | --)
      # `time -p { ...; }`: time's option is not the command, so the group
      # after it still stands where a command name does.
      if ((after_time)); then
        [[ "${raw}" == -p ]] && group_time=1
      else
        group_command=0
      fi
      ;;
    *)
      [[ "${words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]] || group_command=0
      ;;
    esac
  fi
  [[ -n "${closed_kind}" ]] && ((closed_writes || closed_reads)) || continue
  for ((k = idx + 1; k < ${#words[@]}; k++)); do
    [[ "${kinds[k]}" == sep ]] && break
    [[ "${kinds[k]}" == target ]] || continue
    if ((closed_writes)) && redirection_writes_a_path "${redirects[k]}" "${words[k]}"; then
      refuse "${GROUPED_REDIRECT_MSG}"
    fi
    if ((closed_reads)) && redirection_reads_a_path "${redirects[k]}" "${words[k]}"; then
      refuse "${GROUPED_STDIN_MSG}"
    fi
  done
done

# A call of a function whose body runs git or an allow-listed command. Bash
# applies a redirection on the call to the body, so `f() { git diff HEAD; };
# f >.env` truncates the file before git starts and `f() { git log --stdin;
# }; f <.env` prints its first line, exactly as a redirection after the
# body's `}` does. The call stands in a command of its own with no git in it,
# and it can be spelled many ways (`>.env f`, `g() { f; }; g >.env`, `eval f
# >.env`, `bash -c f >.env` after `export -f f`). So once a function body
# holding git or a gated prefix has closed, every redirection in the string
# is held to that body's rule, wherever it stands: a write for git and every
# gated prefix, a file on stdin for git (#506). A string that exports such a
# function (`export -f`, `declare -fx`, `typeset -fx`, or `set -a` before the
# definition) hands it to a child shell, which can run it with a redirection
# inside a command string this scan reads as one word (`bash -c 'f >.env'`),
# so it is refused as well (#512). Neither looks at which function is called
# or where the redirection stands, so both can only over-refuse. A descriptor
# form (`2>&1`, `>&-`) and a here-document or here-string open no path.
#
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_REDIRECT_MSG='blocked: this string defines a function whose body runs git or an allow-listed command, and it also opens a file with a redirection (>, >>, >|, &>, &>>, N>, >&FILE, <>). Bash applies a redirection on a call of a function to its body, so `f() { git diff HEAD; }; f >cosign.pub` truncates the trust anchor exactly as the refused `git diff HEAD >cosign.pub` does. A call can be spelled many ways (`>out f`, a call from another function, `eval f`, `bash -c f`), so every redirection that opens a file in such a string is refused. These commands print to stdout; read that, or pipe it. Descriptor forms (2>&1, >&2, >&-) are not affected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_STDIN_MSG='blocked: this string defines a function whose body runs git, and it also hands a file to a command on standard input (<FILE). Bash applies a redirection on a call of a function to its body, so `f() { git log --stdin; }; f <.env` prints the first line of the file as a bad revision, past the Read(...) deny rules in .claude/settings.json. Name revisions and paths as arguments instead. </dev/null, a here-document or here-string (<<, <<<) and a descriptor form (<&0) are not affected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_EXPORT_MSG='blocked: this string defines a function whose body runs git or an allow-listed command and exports functions to child shells (export -f, declare -fx, typeset -fx, or set -a before the definition). A child shell runs the exported function with whatever redirection its command string puts on the call: `f() { git diff HEAD; }; export -f f; bash -c '"'"'f >.env'"'"'` truncates .env exactly as the refused `git diff HEAD >.env` does, from a command string this gate reads as one word. Run git directly instead of through an exported function.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_TRAP_MSG='blocked: this string defines a function whose body runs git or an allow-listed command and sets a trap. A trap action is a command string this gate reads as one word, and the shell runs it in the current shell, so `f() { git diff HEAD; }; trap '"'"'f >.env'"'"' EXIT` truncates .env exactly as the refused `git diff HEAD >.env` does, with no export needed. Run git directly instead of through a function, or leave the trap out.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_CALLBACK_MSG='blocked: this string defines a function whose body runs git or an allow-listed command and uses mapfile or readarray. The -C callback is a command string this gate reads as one word, and the shell runs it in the current shell, so `f() { git diff HEAD; }; mapfile -C '"'"'f >.env'"'"' -c 1 a <<< x` truncates .env exactly as the refused `git diff HEAD >.env` does. Run git directly instead of through a function, or leave mapfile out.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_TEXT_MSG='blocked: this string defines a function whose body runs git or an allow-listed command, and a quoted word, here-string or here-document body holds a redirection (> or <). Such text is run as shell code by `source /dev/stdin <<< '"'"'f >.env'"'"'`, a PS4 or `${x@P}` substitution, `complete -C`, arithmetic, or `bash -c "$(declare -f f); f >.env"`, and it calls the function with a redirection that opens a file exactly as the refused `f >.env` does. Every > or < in such text, and any backslash escape in a $'...' word, is refused. Run git directly instead of through a function.'

if ((fn_writes || fn_reads)); then
  ((allexport)) && refuse "${FUNCTION_EXPORT_MSG}"
  exporter=0 # an export, declare or typeset word was read in this command
  for ((k = 0; k < ${#words[@]}; k++)); do
    # A quoted word, a here-string operand or a here-document body can hold
    # shell text that runs in this shell or a child (`source /dev/stdin <<<
    # 'f >.env'`, `PS4='$(f >.env)'`, `bash -c "$(declare -f f); f >.env"`),
    # so a > or < anywhere in one is refused (#506).
    if [[ "${kinds[k]}" != sep ]]; then
      if ((fn_writes)) && [[ "${words[k]}" == *'>'* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
      if ((fn_reads)) && [[ "${words[k]}" == *'<'* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
    fi
    # A here-document body is tokenized, so a `>` or `<` in it lands in
    # redirects[k] with only the path in words[k]: refuse that operator too.
    if ((${body_flags[k]:-0})) && [[ "${kinds[k]}" == target ]]; then
      if ((fn_writes)) && [[ "${redirects[k]}" == *'>'* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
      if ((fn_reads)) && [[ "${redirects[k]}" == *'<'* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
    fi
    # An ANSI-C word ($'...') with a backslash can spell a > or < as \x3e,
    # \076 or \u003e, which bash decodes before it runs the text.
    if [[ "${kinds[k]}" != sep && "${raw_words[k]}" == *\$\'*\\* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
    ((${body_flags[k]:-0})) && continue
    case "${kinds[k]}" in
    sep) exporter=0 ;;
    target)
      if ((fn_writes)) && redirection_writes_a_path "${redirects[k]}" "${words[k]}"; then
        refuse "${FUNCTION_REDIRECT_MSG}"
      fi
      if ((fn_reads)) && redirection_reads_a_path "${redirects[k]}" "${words[k]}"; then
        refuse "${FUNCTION_STDIN_MSG}"
      fi
      ;;
    *)
      case "${words[k]}" in
      export | declare | typeset) exporter=1 ;;
      trap) refuse "${FUNCTION_TRAP_MSG}" ;;
      mapfile | readarray) refuse "${FUNCTION_CALLBACK_MSG}" ;;
      -*f*) ((exporter)) && [[ "${words[k]}" != --* ]] && refuse "${FUNCTION_EXPORT_MSG}" ;;
      *) ;;
      esac
      ;;
    esac
  done
fi

# An `exec` that opens a file for the shell itself. `exec <.env` makes the
# file the shell's standard input and `exec 3<.env` its descriptor 3, so
# every later command of the string inherits it: `exec <.env; git log
# --stdin` and `exec 3<.env; git log --stdin <&3` print the first line of the
# file exactly as `git log --stdin <.env` does, with the redirection in a
# command of its own with no git in it (#502; atomic-image-builder's
# exec_reading_redirection(), #1025 there). So when the string names git
# anywhere, quotes removed -- inside a brace group, or in a command string a
# child shell inherits the descriptor in (`bash -c 'git log --stdin'`) -- a
# `<` or `<>` from any path but /dev/null on a command with an `exec` word in
# it is refused. Where the exec stands relative to git is not weighed, and
# neither is whether it names a command: one that fails to run keeps the
# shell, and its redirections, under `shopt -s execfail`. Both can only
# over-refuse. An exec in the text an `eval` runs or the action a `trap`
# runs, both in this shell (`trap 'exec <.env' DEBUG`), is read the same way.
#
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
EXEC_STDIN_MSG='blocked: an exec in this string opens a file for reading (<FILE, N<FILE, <>FILE), and an exec that keeps the shell (it runs no command, or its command fails under shopt -s execfail) opens it for the shell itself, so every later command of the string inherits it: `exec <.env; git log --stdin` and `exec 3<.env; git log --stdin <&3` print the first line of the file as a bad revision exactly as `git log --stdin <.env` does, past the Read(...) deny rules in .claude/settings.json. An exec in the text of an eval or the action of a trap runs in this shell too, and a child shell (`bash -c`) inherits the descriptor. This string also runs git, so the exec is refused. Name revisions and paths as arguments instead. exec </dev/null opens nothing to print and is not affected.'

# An `exec` with an output redirection is the write twin: `exec >.env; git
# diff HEAD` makes the file the shell's standard output, so git's diff is
# written into it exactly as `git diff HEAD >.env` writes it. Refused the same
# way, wherever the exec stands in a string that names git. A descriptor form
# (`exec 2>&1`, `exec >&-`) and /dev/null open no file to write.
EXEC_STDOUT_MSG='blocked: an exec in this string opens a file for writing (>FILE, >>FILE, >|FILE, &>FILE, N>FILE), and an exec that keeps the shell opens it for the shell itself, so every later command of the string writes to it: `exec >.env; git diff HEAD` writes the diff into .env exactly as the refused `git diff HEAD >.env` does. This string also runs git, so the exec is refused. Descriptor forms (2>&1, >&2, >&-) and /dev/null are not affected.'

# Whether a command text, quotes already removed, holds an `exec` with an
# input redirection from a path other than /dev/null. `<<`, `<<<` and `<&N`
# open no path; a `(` or `)` ends the command as a `;` does.
exec_word_re='(^|[[:space:]{!])exec([[:space:]]|$)'
exec_input_re='(^|[^<])[<][>]?[[:space:]]*([^[:space:]<>&]+)(.*)$'
text_execs_an_input() {
  local text="$1" piece
  text="${text//[$';&|()']/$'\n'}"
  while IFS= read -r piece; do
    [[ "${piece}" =~ ${exec_word_re} ]] || continue
    while [[ "${piece}" =~ ${exec_input_re} ]]; do
      [[ "${BASH_REMATCH[2]}" != /dev/null ]] && return 0
      piece="${BASH_REMATCH[3]}"
    done
  done <<<"${text}"
  return 1
}

if [[ "${normalized}" =~ ${git_name_re} ]]; then
  seg_exec=0   # a word of this command is exec
  seg_opens=0  # a redirection of this command reads a path other than /dev/null
  seg_writes=0 # a redirection of this command writes a path other than /dev/null
  seg_runs=0   # this command is an eval or a trap, whose words are shell text
  for ((idx = 0; idx <= ${#words[@]}; idx++)); do
    if ((idx == ${#words[@]})) || [[ "${kinds[idx]}" == sep ]]; then
      ((seg_exec && seg_opens)) && refuse "${EXEC_STDIN_MSG}"
      ((seg_exec && seg_writes)) && refuse "${EXEC_STDOUT_MSG}"
      seg_exec=0
      seg_opens=0
      seg_writes=0
      seg_runs=0
      continue
    fi
    if [[ "${kinds[idx]}" == target ]]; then
      if [[ "${redirects[idx]}" == '<' || "${redirects[idx]}" == '<>' ]] && [[ "${words[idx]}" != /dev/null ]]; then
        seg_opens=1
      fi
      if [[ "${redirects[idx]}" != '<>' && "${words[idx]}" != /dev/null ]] && redirection_writes_a_path "${redirects[idx]}" "${words[idx]}"; then
        seg_writes=1
      fi
      continue
    fi
    [[ "${words[idx]##*/}" == exec ]] && seg_exec=1
    if ((seg_runs)) && text_execs_an_input "${words[idx]}"; then
      refuse "${EXEC_STDIN_MSG}"
    fi
    if ((${command_names[idx]:-0})); then
      [[ "${words[idx]}" == eval || "${words[idx]}" == trap ]] && seg_runs=1
    fi
  done
fi

# Whether a word of a blame invocation names a file for blame to read (see
# the header). A long option counts in any spelling parse-options accepts:
# `--con` is the shortest unambiguous prefix of --contents (`--co` is also
# --color-lines), and `--ignore-revs` the shortest of --ignore-revs-file
# that is not --ignore-rev, which takes a revision. A short cluster is read
# a letter at a time until the first letter that takes a value: `-S` names
# a file, and the rest of a `-L` word is a line range.
blame_option_reads_a_file() {
  local word="$1" name letters letter
  if [[ "${word}" == --* ]]; then
    name="${word#--}"
    name="${name%%=*}"
    ((${#name} >= 3)) && [[ "contents" == "${name}"* ]] && return 0
    ((${#name} >= 11)) && [[ "ignore-revs-file" == "${name}"* ]] && return 0
    return 1
  fi
  letters="${word#-}"
  while [[ -n "${letters}" ]]; do
    letter="${letters:0:1}"
    letters="${letters:1}"
    [[ "${letter}" == S ]] && return 0
    [[ "${letter}" == L ]] && return 1
  done
  return 1
}

seen_git=0
in_git=0
in_diff=0
in_blame=0
blame_after_dashdash=0
operands=0
unresolved=0
after_dashdash=0
skip_git_option_value=0

for ((idx = 0; idx < ${#words[@]}; idx++)); do
  word="${words[idx]}"
  kind="${kinds[idx]}"
  if [[ "${kind}" == sep ]]; then
    # The operand scan starts over at each command boundary. `in_git` does not:
    # it latches for the rest of the command string, so an `--output` in any
    # later command of the same string -- `git log --grep=a|b
    # --output=cosign.pub -1` is `git log --grep=a` piped into `b --output=...`
    # -- is refused rather than handed back unwatched. The cost is refusing an
    # `--output` that belongs to some later non-git command; the alternative
    # is a bypass spelled with one pipe.
    seen_git=0
    in_diff=0
    in_blame=0
    blame_after_dashdash=0
    skip_git_option_value=0
    continue
  fi

  # The target of a redirection is the shell's, not git's: `git diff HEAD
  # 2>&1` has one operand, and the `1` is neither a revision nor a path. The
  # targets the shell would open for writing were refused above.
  [[ "${kind}" == target ]] && continue

  # Scoped to the git invocation as a whole, and checked before anything below
  # skips a dash-prefixed word: the write primitive belongs to the
  # diff-generation machinery rather than to one subcommand, so `git log -p
  # --output=FILE` and `git show --output=FILE` reach it without the word
  # `diff` appearing anywhere. `--output=x` and a bare `--output` (the space
  # form, whose path is the next word) are the two spellings; the pattern is
  # anchored so `--output-indicator-new=%` does not match it.
  #
  # This is deliberately wider than the allow list: a `git commit -m` whose
  # message happens to contain the word --output is refused too. That costs a
  # rephrased commit message; the alternative is a list of which git
  # subcommands accept the flag, and the subcommand this hook forgot is the
  # hole.
  # Brace expansion is the last rewrite bash performs that this scan can still
  # see, and it undoes both refusals below. It splits one word into several --
  # `git diff {/dev/null,./cosign.key}` is a single word here and two operands
  # to git, so the operand count never reaches 2 -- and it splits a flag name
  # apart -- `--outpu{t,t}=FILE` matches neither `--output` nor `--output=*`
  # here and arrives at git as `--output=FILE --output=FILE`. It needs no
  # variable and no subshell, so it is not one of the runtime-built arguments
  # this hook says it cannot see; it is plainly in the string and simply was
  # not expanded.
  #
  # Refused rather than expanded. Expanding means reimplementing bash's rules
  # in this hook -- nesting, `{1..9}` sequences, quoting -- and a half-right
  # expansion is a gate that disagrees with the shell in some other direction.
  # A refusal cannot be half-right. It is not every brace, though: bash leaves
  # a brace alone unless a comma or a `..` range sits inside it, and git's own
  # `@{...}` revision syntax -- `HEAD@{1}`, `main@{upstream}`, `@{-1}`,
  # `@{2.days.ago}` -- is spelled with exactly that literal form. Refusing it
  # blocks the ordinary diff against the previous commit for no gain, so the
  # test is `brace_would_expand`: a comma or `..` somewhere after a `{` and
  # before a `}`, which every expansion bash performs must have, and nothing
  # bash would leave alone needs. That test ran above, on the words as
  # typed, because the words here have had their quotes removed and a quote
  # is what keeps `{a';',b}` one word.
  #
  # Scoped to the git invocation's own words, so `awk '{print}'` and
  # `jq '{a:1}'` are untouched whether they come before, after, or without a
  # git command in the same string (see `raw_in_git` above). The cost is a
  # `${VAR}` inside a git invocation, which is a runtime-built argument this
  # hook already cannot inspect -- refusing it is stricter than the status
  # quo, not weaker. A brace *before* the first `git` word is not
  # checked and does not need to be: the allow rules in .claude/settings.json
  # match a literal `git diff`/`git log` prefix, so a git invocation assembled
  # out of braces (`{git,:} diff ...`, `g{i,i}t diff ...`) matches no allow
  # rule and prompts on its own.
  if ((in_git)); then
    case "${word}" in
    --output | --output=*) refuse "${OUT_MSG}" ;;
    esac
  fi

  # A blame invocation's words up to `--`: after it every word is a path.
  if ((in_blame)); then
    ((blame_after_dashdash)) && continue
    if [[ "${word}" == "--" ]]; then
      blame_after_dashdash=1
    elif [[ "${word}" == -?* ]] && blame_option_reads_a_file "${word}"; then
      refuse "${BLAME_MSG}"
    fi
    continue
  fi

  if ((in_diff)); then
    if [[ "${word}" == "--" ]]; then
      if ((operands > 0)); then
        # A revision or path already stopped git's scan, so what follows is a
        # pathspec resolved against the repository, never a plain file.
        seen_git=0
        in_diff=0
      else
        # Nothing preceded the `--`: git consumes it and applies the
        # two-operand test to the words after it. Count those instead.
        after_dashdash=1
      fi
      continue
    fi
    if ((after_dashdash)); then
      # Git does not parse options here: `-x` after `--` is a path named -x.
      ((operands++))
      path_inside_worktree "${word}" || unresolved=1
      if ((operands >= 2 && unresolved)); then
        refuse "${DIFF_MSG}"
      fi
      continue
    fi
    # `-` is not an option here. Git diff reads it as the stdin operand and
    # counts it toward the same two-operand test, so `git diff /etc/shadow -`
    # prints the file with one flagless operand and one dash -- while a scan
    # that skips every dash-prefixed word sees a single operand and never
    # reaches the refusal. It is the one word git treats as an operand and a
    # loop like this one would treat as an option: every other `-x` is a flag
    # git would reject if it were not one.
    [[ "${word}" == -* && "${word}" != "-" ]] && continue
    ((operands++))
    git rev-parse --verify --quiet "${word}^{commit}" >/dev/null 2>&1 || unresolved=1
    if ((operands >= 2 && unresolved)); then
      refuse "${DIFF_MSG}"
    fi
    continue
  fi

  if ((seen_git)); then
    if ((skip_git_option_value)); then
      # The value half of a two-token git global option. Without this the
      # directory or setting is read as the subcommand, git is forgotten, and
      # the operand scan never starts at all: `git -C / diff /dev/null
      # etc/shadow` would go through uninspected. No allow rule matches that
      # spelling today, so it prompts -- but a gate whose coverage depends on
      # an allow rule's exact prefix is one allow-list edit from silence.
      skip_git_option_value=0
      continue
    fi
    case "${word}" in
    # The git-level options that load a program or move git somewhere else.
    # Stepping over them was enough while the only question was where the
    # subcommand is; it is not, because each reaches past the words an allow
    # rule matched: `-c diff.external=` runs a program per changed path, and
    # `-C <dir>` makes the containment test below answer about a directory
    # git has already left. Both attached and separated values are the same
    # option to git (`-C/tmp`, `-ccolor.ui=false`), so the pattern is the
    # prefix; in this position no other git option begins with `-c` or `-C`.
    # `--git-dir`, `--bare` and `--work-tree` join them: the first two name
    # the repository whose config git loads -- the one spelling the settings
    # env's safe.bareRepository=explicit still lets reach a bare repository
    # committed into a branch -- and the third is -C for the files git reads.
    # `--shallow-file` reads the file it names as git's shallow list and
    # quotes the first line it cannot parse, so `git --shallow-file .env log
    # -1` prints a .env line; it also takes its value as the next word, so a
    # scan that stepped over the option alone read that value as the
    # subcommand and never saw a `--git-dir` after it.
    -c* | -C* | --config-env | --config-env=* | --exec-path | --exec-path=* | \
      --git-dir | --git-dir=* | --bare | --work-tree | --work-tree=* | \
      --shallow-file | --shallow-file=*)
      refuse "${GIT_GLOBAL_MSG}"
      ;;
    --namespace | --super-prefix | --attr-source)
      skip_git_option_value=1
      continue
      ;;
    esac
    # git-level options such as --no-pager sit between `git` and the subcommand.
    [[ "${word}" == -* ]] && continue
    if ((outside_checkout)); then
      case "${word}" in
      diff | log | show | blame | annotate) refuse "${OUTSIDE_MSG}" ;;
      *) ;;
      esac
    fi
    if [[ "${word}" == "diff" ]]; then
      in_diff=1
      operands=0
      unresolved=0
      after_dashdash=0
      continue
    fi
    if [[ "${word}" == "blame" || "${word}" == "annotate" ]]; then
      in_blame=1
      blame_after_dashdash=0
      seen_git=0
      continue
    fi
    seen_git=0
  fi

  if [[ "${word}" == "git" ]]; then
    seen_git=1
    in_git=1
  fi
done

# A checked command behind a program this gate neither checks nor steps over.
#
# Every scan above reads a command by its name: git and the GATED_PREFIXES
# rows where they stand as the name, and every word after a wrapper in
# `is_wrapper`. Any other program in front of them ends that. `setarch
# x86_64 gh pr view 1 --json number --jq env` names setarch, so the --jq
# filter was never read and setarch ran gh with it, printing GH_TOKEN with
# the rest of the environment; `strace -o /dev/null gh ... -q '$ENV'` was the
# same with a tracer; and `script -qc 'git diff /dev/null ./.env' /dev/null`
# hands its quoted argument to a shell, where it runs as a command line this
# split saw as one word, so every refusal that reads operands was skipped
# inside it. No list of programs that run their arguments is complete --
# setarch, prlimit, setpriv, strace, nsenter, busybox, script, sh, bash,
# eval -- and none of them matches an allow row, so the default mode prompts
# for them; bypass and auto modes prompt for nothing, so this gate is all
# that stands there.
#
# So behind such a program, two things are read as commands of their own, by
# running this hook on them, and the whole command is refused when one of
# them would be refused standing alone:
#   - every later word where git or the first word of a GATED_PREFIXES row
#     starts (by its last path component, so `/usr/bin/gh` counts), from
#     there to the end of the command as typed, behind whatever stood in
#     front of the program -- an assignment, a redirection, a wrapper -- since
#     the program hands the command those too;
#   - every command string a later word carries, as the shell that runs it
#     would receive it: the word itself when it holds more than one word of
#     its own (`sh -c '...'`, `eval '...'`), the value after a long option's
#     `=`, and every tail of a short-option cluster (`script -qc'...'`), each
#     with the assignments in front of the program and the command's
#     redirections.
# A string is read only when it names git or a GATED_PREFIXES command
# somewhere in it, and a program that prints or matches its arguments and
# never runs them -- echo, printf, grep, egrep, fgrep, typed by the bare name
# or as /usr/bin/NAME or /bin/NAME -- is not read at all. A command that
# passes on its own still passes: `setarch x86_64 git diff HEAD`,
# `sh -c 'git status'`, `rg 'git diff' docs`. A program spelled as a path to
# a checked command (`/usr/bin/gh pr view ...`) is read as that command.
#
# Each reading runs this hook again, inside the same time budget, so a command
# that needs more of them than the budget allows is refused like any other
# that outruns it. They are bounded as well: more than MAX_READINGS in one
# string, or readings nested more than MAX_READING_DEPTH deep (`sh -c "sh -c
# '...'"`), are refused unread. Residual, stated rather than implied: a
# command the program takes from somewhere other than this string -- a
# script file, standard input, a variable (`setarch x86_64 $G diff ...`) --
# is not read; a shell that reads standard input is refused instead (see
# `STDIN_SHELL_MSG`).
#
# A name is found as the shell will spell it, not only as typed. The shell
# expands braces and globs before it looks a name up, so `{git,diff}` is
# `git diff`, `g{,}it` is `git` and `/usr/bin/g?t` is `/usr/bin/git`; a
# glob with no `/` matches a file in the working directory, so after
# `touch git` a bare `g?t` is `git` too. A word behind the program that the
# shell would expand that way is read with the name it makes in its place,
# and a command string is read when such a word in it names a checked
# command. A glob is read as each checked name it matches only where that
# name, with the words after it, makes a checked command -- every name for
# git, `gh` only before `pr view` and the like. A glob that spells no part
# of a name (`*`, `docs/*`) is read as a list of files, not as a name, so
# `ls docs/* tests/*` still passes; a bare `*` in front of a planted file
# named git is the residual that leaves.
MAX_READINGS=16
MAX_READING_DEPTH=3

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
DIR_WRAPPER_MSG='blocked: a program here starts the command it runs in another directory -- env -C DIR (or --chdir), unshare -w DIR (--wd) or -R DIR (--root), find -execdir and -okdir, which run in the directory of each match, systemd-run, which starts a unit in the home folder or the directory it is given, with an environment of its own, or bwrap, nsenter and flatpak-spawn, which pick the folder, file system view or environment of what they run -- and behind it stands git or an allow-listed command, directly or in a command string it hands to a shell. Every operand check here resolves paths against the checkout, so `env -C /tmp sh -c '"'"'git diff -- x .env'"'"'`, `unshare -w /tmp git diff -- x .env` and `find /tmp -maxdepth 0 -execdir git diff -- x .env \;` passed as in-tree operands, then git ran outside any repository, fell back to --no-index on its own and printed the file. It is the wrapper'"'"'s spelling of `cd DIR &&` and of `git -C DIR`, and it is refused wherever DIR points. Run the command from the checkout and name the paths.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
READINGS_MSG="blocked: this command puts more than ${MAX_READINGS} commands that this gate checks behind programs it neither checks nor steps over, or nests the command strings that carry them more than ${MAX_READING_DEPTH} deep (\`sh -c \"sh -c '...'\"\`), and each one has to be read on its own before the whole can run. In a string that defines a function running git or an allow-listed command, every quoted \`\$(...)\` counts, whatever it runs. Split the command into shorter ones, or run the checked commands on their own."

checked_names=(git)
for prefix in "${GATED_PREFIXES[@]}"; do
  first="${prefix%% *}"
  [[ " ${checked_names[*]} " == *" ${first} "* ]] || checked_names+=("${first}")
done

is_checked_name() {
  local name
  for name in "${checked_names[@]}"; do
    [[ "$1" == "${name}" ]] && return 0
  done
  return 1
}

# Whether a word mentions a checked command at all, quotes and backslashes
# removed (`g''it` is git to bash): the cheap test that decides whether its
# command strings are worth cutting out.
text_mentions_a_checked_name() {
  local plain="${1//[\'\"\\]/}" name
  # A brace the shell expands hides the name (`g{,}it`), and a glob may
  # match one it never spells (`/usr/bin/g?t`).
  plain="${plain//[\{\},]/}"
  [[ "${plain}" == *[*?[]* || "${plain}" == *[@+!]'('* ]] && return 0
  for name in "${checked_names[@]}"; do
    [[ "${plain}" == *"${name}"* ]] && return 0
  done
  return 1
}

# Whether a glob spells no letter of a name: `*`, `docs/*`, `!(foo)`. That is
# a list of files, not a name someone typed, and reading every checked name
# in its place would refuse `ls docs/* tests/*`. The letters inside a `!(...)`
# are the names it excludes, so they do not count.
glob_is_nameless() {
  local text="$1"
  while [[ "${text}" =~ ^(.*)'!('[^\(\)]*')'(.*)$ ]]; do
    text="${BASH_REMATCH[1]}${BASH_REMATCH[2]}"
  done
  [[ -z "${text//[*?[\]@+()|]/}" ]]
}

# Whether a piece of a command is the name $2: as itself, or as a glob that
# matches it. `[[ == ]]` reads an extended glob (`g@(i)t`) whether or not
# extglob is set, as bash does there.
piece_names() {
  [[ "$1" == "$2" ]] && return 0
  [[ "$1" == *[*?[]* || "$1" == *[@+!]'('* ]] || return 1
  # shellcheck disable=SC2053 # the piece is matched as a pattern on purpose
  [[ "$2" == $1 ]]
}

# Whether a command string names a checked command: cut at whitespace, the
# shell's punctuation and `=` (`G=git; $G diff ...`), with quotes and
# backslashes removed first, some piece is git or begins a GATED_PREFIXES row,
# each by its last path component. Over-reading is the safe direction: a
# string read here is refused only when the command it would be refuses, and
# a jq or awk program that merely mentions `gh` is not read. A string that
# carries a `$'...'` or `$"..."` of its own is always read: the shell it is
# handed to decodes that quoting, which this test does not.
text_names_a_checked_command() {
  local plain="${1//[\'\"\\]/}" pieces=() k candidate prefix
  [[ "$1" == *"\$'"* || "$1" == *'$"'* ]] && return 0
  # An extended glob is a name of its own up to its closing `)`, so it is
  # read before the cut below takes it apart at its parentheses and `|`.
  if [[ "${plain}" == *[@?*+!]'('* ]]; then
    read -r -a pieces <<<"${plain//[$' \t\n;&<>`=']/ }"
    for ((k = 0; k < ${#pieces[@]}; k++)); do
      [[ "${pieces[k]}" == *[@?*+!]'('* ]] || continue
      glob_is_nameless "${pieces[k]##*/}" && continue
      for prefix in git "${GATED_PREFIXES[@]}"; do
        piece_names "${pieces[k]##*/}" "${prefix%% *}" && return 0
      done
    done
  fi
  plain="${plain//[$' \t\n;&|()<>`=']/ }"
  read -r -a pieces <<<"${plain}"
  for ((k = 0; k < ${#pieces[@]}; k++)); do
    piece_names "${pieces[k]##*/}" git && return 0
    candidate="${pieces[k]##*/} ${pieces[*]:k+1:2} "
    for prefix in "${GATED_PREFIXES[@]}"; do
      piece_names "${pieces[k]##*/}" "${prefix%% *}" && candidate="${prefix%% *} ${pieces[*]:k+1:2} "
      [[ "${candidate}" == "${prefix} "* ]] && return 0
    done
  done
  return 1
}

# A program that prints or matches its arguments and never runs them, typed
# by its bare name or under /usr/bin or /bin. A path or a quote anywhere else
# is some other file, and is read like any other program.
is_argument_only() {
  local name
  for name in echo printf grep egrep fgrep; do
    case "$1" in
    "${name}" | "/usr/bin/${name}" | "/bin/${name}") return 0 ;;
    *) ;;
    esac
  done
  return 1
}

# Whether a word as typed holds a glob character the shell expands: a `*`,
# `?` or `[` outside quotes and not escaped. `find . -name '*.sh'` hands find
# the pattern; `ls *.sh` hands ls the files.
word_globs() {
  local raw="$1" quote='' ch i
  for ((i = 0; i < ${#raw}; i++)); do
    ch="${raw:i:1}"
    if [[ "${quote}" == "'" ]]; then
      [[ "${ch}" == "'" ]] && quote=''
      continue
    fi
    if [[ "${ch}" == $'\\' ]]; then
      i=$((i + 1))
      continue
    fi
    if [[ "${quote}" == '"' ]]; then
      [[ "${ch}" == '"' ]] && quote=''
      continue
    fi
    case "${ch}" in
    "'" | '"') quote="${ch}" ;;
    '*' | '?' | '[') return 0 ;;
    *) ;;
    esac
  done
  return 1
}

# The commands a word behind the program may start once the shell expands
# it, in `expansions`, each with the words after it in the command ($2): for
# a brace group, the words it expands to; for a glob, each checked name it
# matches by its last path component, kept only when it begins a checked
# command with those words. Empty when the word expands to no checked name.
word_expansions() {
  local spelled="${1//[\'\"\\]/}" text name
  expansions=()
  if brace_would_expand "$1"; then
    for text in "${spelled//[\{\},]/}" "${spelled//[\{\},]/ }"; do
      if text_names_a_checked_command "${text}"; then
        expansions+=("${text}$2")
        return 0
      fi
    done
  fi
  word_globs "$1" || return 0
  glob_is_nameless "${spelled##*/}" && return 0
  for name in "${checked_names[@]}"; do
    piece_names "${spelled##*/}" "${name}" && text_names_a_checked_command "${name}$2" &&
      expansions+=("${name}$2")
  done
  return 0
}

# The word as the program behind it receives it: bash's quote removal, and
# the two quotes that start with a `$`. `$'...'` is decoded the way bash
# decodes it (`${body@E}` expands the backslash escapes and runs nothing), so
# `sh -c $'git diff /dev/null ./.env'` and `$'\x67it'` are read as the git
# they are; `$"..."` is a double-quoted string translated for the locale,
# read here untranslated. Any other `$` or a backtick is left in place, so
# the reading below sees what bash would expand and refuses it as a
# runtime-built word.
unquote_word() {
  local raw="$1" quote='' ch after i body
  unquoted=''
  for ((i = 0; i < ${#raw}; i++)); do
    ch="${raw:i:1}"
    if [[ -z "${quote}" && "${ch}" == '$' && "${raw:i+1:1}" == "'" ]]; then
      body=''
      for ((i = i + 2; i < ${#raw}; i++)); do
        ch="${raw:i:1}"
        [[ "${ch}" == "'" ]] && break
        if [[ "${ch}" == $'\\' ]]; then
          body+="${ch}${raw:i+1:1}"
          i=$((i + 1))
        else
          body+="${ch}"
        fi
      done
      unquoted+="${body@E}"
      continue
    fi
    if [[ -z "${quote}" && "${ch}" == '$' && "${raw:i+1:1}" == '"' ]]; then
      continue
    fi
    if [[ "${quote}" == "'" ]]; then
      if [[ "${ch}" == "'" ]]; then quote=''; else unquoted+="${ch}"; fi
      continue
    fi
    if [[ "${ch}" == $'\\' ]]; then
      after="${raw:i+1:1}"
      if [[ "${quote}" == '"' ]]; then
        # shellcheck disable=SC2016 # the literal `$` is one of the characters a backslash escapes there
        case "${after}" in
        '"' | '\' | '$' | '`') ;;
        *)
          unquoted+="${ch}"
          continue
          ;;
        esac
      fi
      unquoted+="${after}"
      i=$((i + 1))
      continue
    fi
    case "${ch}" in
    "'") if [[ -z "${quote}" ]]; then quote="'"; else unquoted+="${ch}"; fi ;;
    '"') if [[ -z "${quote}" ]]; then quote='"'; else quote=''; fi ;;
    *) unquoted+="${ch}" ;;
    esac
  done
}

# The command strings one word may carry, the readings
# atomic-image-builder's gate tries: the word itself when it holds more than
# one word of its own, the value after a long option's `=`, and every tail of
# a short-option cluster, since `-qc'...'` and `-cCMD` attach the string to
# the option that takes it.
#
# Each string is read a second time with its backslash-newline pairs
# removed, when it has any. The shell the string is handed to drops a
# `\<newline>` outside single quotes before it reads a word, so
# `bash -c 'gi\<newline>t diff ...'` runs git while neither `gi` nor `t` is a
# checked name; the single quotes around the string kept the pair from the
# join this gate makes of the command it was given. The second reading can
# only add a refusal.
string_separators=$' \t\n;&|<>()`'
word_strings() {
  local cut cluster k count
  strings=()
  unquote_word "$1"
  [[ "${unquoted}" == *["${string_separators}"]* ]] && strings+=("${unquoted}")
  if [[ "${unquoted}" == --*=* ]]; then
    strings+=("${unquoted#*=}")
  elif [[ "${unquoted}" =~ ^-([A-Za-z0-9]+) ]]; then
    cluster=$((${#BASH_REMATCH[1]} + 1))
    for ((cut = 2; cut <= cluster; cut++)); do
      strings+=("${unquoted:cut}")
    done
  fi
  count=${#strings[@]}
  for ((k = 0; k < count; k++)); do
    [[ "${strings[k]}" == *$'\\\n'* ]] && strings+=("${strings[k]//$'\\\n'/}")
  done
  return 0
}

# Whether each separator opens a nested command (`$(`, a subshell's or a
# process substitution's `(`, an opening backtick), closes one, or ends the
# command it stands in.
roles=()
backtick_open=0
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  [[ "${kinds[idx]}" == sep ]] || continue
  # shellcheck disable=SC2016 # the literal `$(` is the separator's name
  case "${words[idx]}" in
  '$(' | '(') roles[idx]=open ;;
  '$)' | ')') roles[idx]=close ;;
  '`')
    if ((backtick_open)); then roles[idx]=close; else roles[idx]=open; fi
    backtick_open=$((1 - backtick_open))
    ;;
  *) roles[idx]=end ;;
  esac
done

# Where the command holding entry $1 ends in the command string: at the
# separator that ends it, stepping over the nested commands inside it, so
# `setarch x86_64 gh pr view $(echo 1) --jq env` keeps its filter.
command_end() {
  local k depth=0
  end_offset=${#command_string}
  for ((k = $1 + 1; k < ${#words[@]}; k++)); do
    [[ "${kinds[k]}" == sep ]] || continue
    case "${roles[k]}" in
    open) depth=$((depth + 1)) ;;
    close)
      if ((depth == 0)); then
        end_offset=${offsets[k]}
        return 0
      fi
      depth=$((depth - 1))
      ;;
    *)
      if ((depth == 0)); then
        end_offset=${offsets[k]}
        return 0
      fi
      ;;
    esac
  done
}

# This hook's verdict on one command, run in the same session directory. The
# reason for a refusal is printed. Whether CDPATH may be set where the command
# runs is handed down, as the reading sees only the command itself, and so is
# whether an earlier command of the string has run (`$2`, or the same fact
# about the string this run was itself handed).
gate_reading() {
  local cdpath=0 ran="${2:-0}"
  ((outer_ran_other)) && ran=1
  [[ -n "${CDPATH-}" || "${command_string}" == *CDPATH* ]] || ((outer_cdpath)) && cdpath=1
  jq -cn --arg command "$1" --arg cwd "${session_dir}" \
    '{tool_name: "Bash", tool_input: {command: $command}, cwd: $cwd}' |
    GATE_POSIX_MODE="$((${posix_mode:-0} || ${string_posix:-0}))" "${BASH:-bash}" "${GATE_SELF}" --within-budget "$((reading_depth + 1))" "${cdpath}" "${ran}" 2>&1 >/dev/null
}

# Run this hook on one command and refuse with its reason when it refuses.
# Any exit but 0 is a refusal: a reading that failed is one that did not
# decide.
readings=0
read_on_its_own() {
  # An export earlier in the string reaches this command too, and the reading
  # below starts without it: `export GH_HOST=other; flock l gh pr list`.
  ((export_idx >= 0 && idx > export_idx)) && refuse "${EXPORT_ENV_MSG}"
  local program="$1" text="$2" reason status shown
  [[ "${program}" == trap ]] && trap_runs=1
  ((moves_dir)) && refuse "${DIR_WRAPPER_MSG}"
  readings=$((readings + 1))
  ((readings > MAX_READINGS || reading_depth >= MAX_READING_DEPTH)) && refuse "${READINGS_MSG}"
  reason="$(gate_reading "${text}")"
  status=$?
  ((status == 0)) && return 0
  shown="${text:0:200}"
  ((${#text} > 200)) && shown+='...'
  refuse "blocked: ${program} is a program this gate neither checks nor steps over, and it runs \`${shown}\` as a command of its own -- the words after it, or a command string it hands to a shell -- and that command is refused here when it stands alone. No allow rule covers ${program}, so Claude Code prompts for it in the default mode, but bypass and auto modes prompt for nothing, so the command behind it is read as though it stood alone and refused for the same reason. Run the command on its own instead. The reason it is refused (exit ${status}): ${reason#blocked: }"
}

# Whether an operand of eval, as typed, is plain text: quote removal is all
# bash does to it before eval reads it, so the text eval runs is known. A `$`,
# a backtick or a backslash outside single quotes, and an unquoted glob,
# brace or `~`, are expanded first, and the text is not.
eval_operand_plain() {
  local raw="$1" quote='' ch i
  for ((i = 0; i < ${#raw}; i++)); do
    ch="${raw:i:1}"
    if [[ "${quote}" == "'" ]]; then
      [[ "${ch}" == "'" ]] && quote=''
      continue
    fi
    [[ "${ch}" == [\$\`\\] ]] && return 1
    if [[ "${ch}" == '"' ]]; then
      if [[ -z "${quote}" ]]; then quote='"'; else quote=''; fi
    elif [[ -z "${quote}" ]]; then
      [[ "${ch}" == "'" ]] && quote="'"
      [[ "${ch}" == [*?[{}~] ]] && return 1
    fi
  done
  return 0
}

# eval joins its operands with spaces and runs the text as commands of this
# shell, so what that text assigns, removes or changes reaches every later
# command of the string: `eval 'HOME=/tmp'; git log -p` reads a planted
# configuration, `eval 'unset GIT_CONFIG_COUNT'; git log -p` drops
# safe.bareRepository=explicit, and `eval 'cd /tmp'; git diff -- x .env` runs
# git outside the checkout. The quoted text is one word to this split, so no
# rule above saw it as a command. When the string names a checked command,
# the eval at entry $1 is read in place: the string is read again with the
# eval and its operands replaced by the text they make, and refused with that
# reading's reason. An eval counts when the words of its command before it
# are only assignments, keywords (`{`, `if`, `time` and the like) and the
# builtins that run the next word as a builtin (`builtin`, `command`, with
# `-p` or `--`); in the reading the assignments and keywords stay and those
# builtins go, as `builtin HOME=/tmp` would read as a command named
# HOME=/tmp. A leading `--` ends eval's options and is not text. The
# text is known only when every operand is plain (`eval_operand_plain`) and
# no command substitution stands among them, and it reads the same to this
# split only when it holds no quote, backslash, backtick, `#`, `<<`, `$(` or
# `${` that could carry what follows it in the string into one word, a
# comment or a here-document. Any other eval is refused (`EVAL_MSG`), so
# `eval "$(ssh-agent -s)"` passes on its own and is refused before git.
read_eval() {
  local at="$1" k first text='' operands=0 reason shown kept=''
  # `f() { eval ...; }`: the `)` of the definition puts this command back at
  # the function's name, so the words before the `()` are not the body's and
  # are left out of the reading.
  # So are `function f` and `function f()`, the keyword and the name.
  first="${cmd_first}"
  for ((k = cmd_first; k < at; k++)); do
    # `function f { eval ...; }`: the keyword and the name, with or without a
    # `()` after it, are the definition's, not the body's.
    [[ "${kinds[k]}" == word && "${words[k]}" == function ]] && ((k + 1 < at)) && first=$((k + 2))
    ((k > cmd_first)) || continue
    [[ "${kinds[k]}" == sep && "${roles[k]}" == close && "${kinds[k - 1]}" == sep && "${roles[k - 1]}" == open ]] && first=$((k + 1))
  done
  for ((k = first; k < at; k++)); do
    [[ "${kinds[k]}" == word ]] || continue
    if ((${name_assignments[k]:-0})); then
      kept+="${raw_words[k]} "
      continue
    fi
    case "${words[k]}" in
    '{' | '!' | if | then | else | elif | do | while | until | time) kept+="${words[k]} " ;;
    builtin | command | -p | --) ;;
    *) return 0 ;;
    esac
  done
  text_names_a_checked_command "${command_string//$'\\\n'/}" || return 0
  for ((k = at + 1; k < ${#words[@]}; k++)); do
    if [[ "${kinds[k]}" == sep ]]; then
      [[ "${roles[k]}" == open ]] && refuse "${EVAL_MSG}"
      break
    fi
    [[ "${kinds[k]}" == word ]] || continue
    eval_operand_plain "${raw_words[k]}" || refuse "${EVAL_MSG}"
    unquote_word "${raw_words[k]}"
    operands=$((operands + 1))
    ((operands == 1)) && [[ "${unquoted}" == -- ]] && continue
    text+="${text:+ }${unquoted}"
  done
  [[ -n "${text}" ]] || return 0
  # shellcheck disable=SC2016 # the literal `$(` and `${` are what is being looked for
  if [[ "${text}" =~ [\'\"\\\`#] || "${text}" == *'<<'* || "${text}" == *'$('* || "${text}" == *'${'* ]]; then
    refuse "${EVAL_MSG}"
  fi
  [[ "${command_string:offsets[at]:4}" == eval ]] || refuse "${CMD_MSG}"
  command_end "${at}"
  readings=$((readings + 1))
  ((readings > MAX_READINGS || reading_depth >= MAX_READING_DEPTH)) && refuse "${READINGS_MSG}"
  reason="$(gate_reading "${command_string:0:cmd_start}${kept}${text}${command_string:end_offset}")" && return 0
  shown="${text:0:200}"
  ((${#text} > 200)) && shown+='...'
  refuse "blocked: eval runs \`${shown}\` as commands of this shell, and this string, read with that text in the place of the eval, is refused. ${reason#blocked: }"
}

# The words of this command before the program that are assignments, which
# the program hands to whatever it runs, and the command's redirections, with
# their operators: a string run by `sh -c` inherits both. A shell started with
# allexport on (`bash -a -c`, `sh -ac`, `bash -o allexport -c`) exports every
# assignment its string makes, so that string is read behind a `set -a`.
string_context() {
  local k shell_seen=0
  string_prefix=''
  string_suffix=''
  for ((k = cmd_first; k < program_idx; k++)); do
    ((${name_assignments[k]:-0})) && string_prefix+="${raw_words[k]} "
  done
  for ((k = program_idx; k < idx; k++)); do
    if [[ "${words[k]##*/}" =~ ^(r?ba|da|z|m?k|a|ya|po)?sh$ ]]; then
      shell_seen=1
    elif ((shell_seen)) && [[ "${words[k]}" =~ ^-[^-]*a || "${words[k]}" == allexport ]]; then
      string_prefix="set -a; ${string_prefix}"
      break
    fi
  done
  # `sh`, `--posix` and `-o posix` start the shell in posix mode.
  string_posix=0
  for ((k = program_idx; k < idx; k++)); do
    if [[ "${words[k]##*/}" == sh || "${words[k]}" == --posix || "${words[k]}" == posix ]]; then
      string_posix=1
      break
    fi
  done
  for ((k = cmd_first; k < ${#words[@]}; k++)); do
    [[ "${kinds[k]}" == sep ]] && break
    [[ "${kinds[k]}" == target ]] && string_suffix+=" ${redirects[k]}${raw_words[k]}"
  done
}

# A word of the command that starts what it runs in another directory: env's
# -C (`chdir_words`), unshare's -w/--wd or -R/--root, find's -execdir or
# -okdir, and systemd-run, bwrap, nsenter and flatpak-spawn themselves.
# `env -C /tmp git diff ...` is refused where env's command is git
# (see `ENV_CHDIR_MSG`), but behind it a shell (`env -C /tmp sh -c 'git diff
# -- x .env'`), or behind unshare or find, git was read on its own as though it
# ran here, and passed while it ran in /tmp, outside any repository, and
# printed /tmp/.env. So a checked command behind such a word is refused
# rather than read (see `read_on_its_own`).
env_short_chdir_re='^-[0iv]*C' # env -C, alone, attached or in a cluster
note_dir_move() {
  local word="$1" opt
  ((${chdir_words[$2]:-0})) && moves_dir=1
  # systemd-run starts its command as a unit of the service manager, in the
  # home folder or wherever --working-directory or -p says, with an
  # environment of its own. bwrap (--chdir), nsenter (--wd, -w) and
  # flatpak-spawn (--directory, --env) pick the folder, the file system view
  # or the environment of what they run the same way, so each is refused in
  # front of a checked command whatever options it is given.
  case "${word##*/}" in
  systemd-run | bwrap | nsenter | flatpak-spawn) moves_dir=1 ;;
  *) ;;
  esac
  [[ "${word##*/}" == unshare ]] && cmd_unshare=1
  if ((cmd_unshare)) && [[ "${word}" =~ ^-[^-]*[wR] || "${word}" == --w* || "${word}" == --r* ]]; then
    moves_dir=1
  fi
  [[ "${word}" == -execdir || "${word}" == -okdir ]] && moves_dir=1
  # An env that stands behind a program the wrapper walk does not step over
  # (`flock /tmp/l env -C /tmp git diff -- x .env`, `setsid env --chdir=/tmp
  # git diff ...`) was never read as a wrapper, so its -C was never marked
  # in `chdir_words`. Read here, from the env word on, with the same
  # spellings the walk reads: -C (alone, attached, or in a cluster of the
  # letters that take no value) and any prefix of --chdir from --c. The words
  # after a git word are git's own (`env git log -C -1` copies nothing from
  # env), so the reading ends there; any other word that looks like the
  # option is taken as it, which can only refuse more.
  if ((program_idx >= 0 && !skip_command)); then
    if [[ "${word##*/}" == env ]]; then
      cmd_env=1
    elif [[ "${word##*/}" == git ]]; then
      cmd_env=0
    elif ((cmd_env)); then
      opt="${word%%=*}"
      if [[ "${word}" =~ ${env_short_chdir_re} ]] ||
        { ((${#opt} >= 3)) && [[ "${opt}" == --c* && --chdir == "${opt}"* ]]; }; then
        moves_dir=1
      fi
    fi
  fi
  return 0
}

# A shell that reads its program from standard input (#514). `printf 'git
# diff HEAD >.env' | source /dev/stdin`, `... | bash -s`, `... | bash` and
# `bash <<< 'git diff HEAD >.env'` run the piped text as commands, while this
# scan saw that text only as printf's argument or a here-string, never as a
# command of its own. The text can come from printf escapes (`printf 'f
# \x3e.env'`), from cat or from a file, so it is not read; when the string
# names git or a GATED_PREFIXES command anywhere, the shell itself is refused.
# The string is read with its quotes removed and cut into commands at `;&|()`,
# backticks and new lines, so a shell inside a command string (`bash -c 'cat |
# bash'`) or behind a wrapper (`setsid bash`) is found too. A command that
# starts with echo, printf, grep, egrep, fgrep, git or another checked name,
# or with a `#`, takes its words as data and is skipped (`git log | grep
# bash`, `git diff HEAD -- sh`); a shell's name as an argument of any other
# program is read as a shell, which can only over-refuse (`git status; which
# bash`). A process substitution hands the shell a /dev/fd path, so `<(` is
# read as one (`source <(printf ...)`).
#
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
STDIN_SHELL_MSG='blocked: this string names git or an allow-listed command, and it also starts a shell that reads its program from standard input: source or . of /dev/stdin, /dev/fd/N or a process substitution, or a shell (bash, sh, dash, zsh, ksh, fish and the like) given -s, -, an input redirection, a here-string or here-document, a /dev/fd path, or neither -c nor a script file, or any shell run by xargs (its -c string is the piped text). That shell runs whatever text reaches it as commands, which this gate never reads: `printf '"'"'git diff HEAD >.env'"'"' | bash -s` truncates .env exactly as the refused `git diff HEAD >.env` does. Run the commands directly, or write them to a script file and run that.'

# Whether a shell given the words "$@" reads its program from standard input:
# it does unless a -c cluster or a script file (a word with a `/` or a `.`)
# comes first. A redirection's target is no operand, and `--rcfile` and the
# like are stepped over with their values read as operands.
shell_reads_stdin() {
  while (($#)); do
    case "$1" in
    *'<'* | - | /dev/stdin | */fd/[0-9]*) return 0 ;;
    *'>')
      # `>>` is padded into two `>` words: skip them all, then the target.
      while [[ "${2-}" == *'>' ]]; do shift; done
      shift
      ;;
    --*) ;;
    -*s*) return 0 ;;
    -*c* | */* | *.*) return 1 ;;
    *) ;;
    esac
    shift
  done
  return 0
}

if text_names_a_checked_command "${command_string//$'\\\n'/}"; then
  text="${command_string//$'\\\n'/}"
  text="${text//'<('/ /dev/fd/63 }"
  text="${text//[\'\"\\]/}"
  # A redirection glued to a word (`bash<<<'...'`, `bash>out`) is its own word.
  text="${text//</ < }"
  text="${text//>/ > }"
  while IFS= read -r segment; do
    read -r -a pieces <<<"${segment}"
    segment_first="${pieces[0]-}"
    is_argument_only "${segment_first}" || is_checked_name "${segment_first##*/}" && continue
    [[ "${segment_first}" == '#'* ]] && continue
    behind_xargs=0
    for ((k = 0; k < ${#pieces[@]}; k++)); do
      [[ "${pieces[k]##*/}" == xargs ]] && behind_xargs=1
      if [[ "${pieces[k]##*/}" =~ ^(r?ba|da|z|m?k|a|c|tc|ya|po|fi)?sh$ ]]; then
        # Behind xargs the command string of `-c` is the text piped in, which
        # this gate never reads: `printf ': >.env' | xargs -0 bash -c`.
        ((behind_xargs)) && refuse "${STDIN_SHELL_MSG}"
        shell_reads_stdin "${pieces[@]:k+1}" && refuse "${STDIN_SHELL_MSG}"
      fi
      if [[ "${pieces[k]}" == source || "${pieces[k]}" == . ]]; then
        # `--` ends the options and the file follows it: `source -- /dev/stdin`
        source_at=$((k + 1))
        while [[ "${pieces[source_at]-}" == -- ]]; do source_at=$((source_at + 1)); done
        case "${pieces[source_at]-}" in
        /dev/stdin | */fd/[0-9]*) refuse "${STDIN_SHELL_MSG}" ;;
        *) ;;
        esac
      fi
    done
  done <<<"${text//[;&|()\`]/$'\n'}"
fi

cmd_start=0       # where the current command starts in the command string
cmd_first=0       # its first entry
program_idx=-1    # its name, once seen
skip_command=0    # its name is checked above, or only prints its arguments
moves_dir=0       # a word of it starts what it runs in another directory
cmd_unshare=0     # a word of it is unshare, whose -w and -R move what it runs
cmd_env=0         # an env stands behind its program, so its -C is read there
command_stack=()  # the outer command's state, while a nested one is read
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  if [[ "${kinds[idx]}" == sep ]]; then
    if [[ "${roles[idx]}" == open ]]; then
      command_stack+=("${cmd_start} ${cmd_first} ${program_idx} ${skip_command} ${moves_dir} ${cmd_unshare} ${cmd_env}")
    elif [[ "${roles[idx]}" == close ]] && ((${#command_stack[@]})); then
      read -r cmd_start cmd_first program_idx skip_command moves_dir cmd_unshare cmd_env <<<"${command_stack[-1]}"
      unset 'command_stack[-1]'
      continue
    fi
    cmd_start=$((offsets[idx] + 1))
    cmd_first=$((idx + 1))
    program_idx=-1
    skip_command=0
    moves_dir=0
    cmd_unshare=0
    cmd_env=0
    continue
  fi
  [[ "${kinds[idx]}" == word ]] || continue
  [[ "${words[idx]}" == eval ]] && read_eval "${idx}"
  note_dir_move "${words[idx]}" "${idx}"
  if ((program_idx < 0)); then
    ((${command_names[idx]:-0})) || continue
    program_idx=${idx}
    program="${words[idx]}"
    if is_checked_name "${program}" || is_argument_only "${raw_words[idx]}"; then
      skip_command=1
    elif is_checked_name "${program##*/}"; then
      # A path to a checked command, which the scans above read only by its
      # bare name: read it under that name.
      raw="${raw_words[idx]}"
      [[ "${command_string:offsets[idx]:${#raw}}" == "${raw}" ]] || refuse "${CMD_MSG}"
      command_end "${idx}"
      read_on_its_own "${program}" "${command_string:cmd_start:offsets[idx]-cmd_start}${program##*/}${command_string:offsets[idx]+${#raw}:end_offset-offsets[idx]-${#raw}}"
      skip_command=1
    fi
    continue
  fi
  ((skip_command)) && continue
  unquote_word "${raw_words[idx]}"
  if is_checked_name "${words[idx]##*/}" || is_checked_name "${unquoted##*/}"; then
    command_end "${idx}"
    read_on_its_own "${program}" "${command_string:cmd_start:offsets[program_idx]-cmd_start}${command_string:offsets[idx]:end_offset-offsets[idx]}"
  fi
  text_mentions_a_checked_name "${unquoted}" || text_mentions_a_checked_name "${unquoted//$'\\\n'/}" || [[ "${unquoted}" == *"\$'"* || "${unquoted}" == *'$"'* ]] || continue
  word_strings "${raw_words[idx]}"
  string_context
  for text in "${strings[@]+"${strings[@]}"}"; do
    [[ -n "${text}" ]] && text_names_a_checked_command "${text}" &&
      read_on_its_own "${program}" "${string_prefix}${text}${string_suffix}"
  done
  string_posix=0
  # A word the shell expands into a checked name: read from there with the
  # name the shell makes of it in its place.
  is_checked_name "${words[idx]##*/}" && continue
  raw="${raw_words[idx]}"
  [[ "${command_string:offsets[idx]:${#raw}}" == "${raw}" ]] || refuse "${CMD_MSG}"
  command_end "${idx}"
  word_expansions "${raw}" "${command_string:offsets[idx]+${#raw}:end_offset-offsets[idx]-${#raw}}"
  for text in "${expansions[@]+"${expansions[@]}"}"; do
    read_on_its_own "${program}" "${command_string:cmd_start:offsets[program_idx]-cmd_start}${text}"
  done
done

# The text `open_heredocs` read as plain text, read again with its quotes as
# a command of its own, and refused with that reading's reason when it is
# refused. Text with no quote mark reads the same both ways. Each reading is
# shorter than the string it came from, so the readings end, and they run
# inside the same time budget as the rest. They count against MAX_READINGS
# and MAX_READING_DEPTH as the readings behind a program do.
for text in "${heredoc_rereads[@]+"${heredoc_rereads[@]}"}"; do
  [[ "${text}" == *[\'\"]* ]] || continue
  readings=$((readings + 1))
  ((readings > MAX_READINGS || reading_depth >= MAX_READING_DEPTH)) && refuse "${READINGS_MSG}"
  reason="$(gate_reading "${text}")" ||
    refuse "${reason:-blocked: reading the text after a here-document as a command of its own failed}"
done

# Quotes nested inside `"${ }"` that the split misreads (see
# `nested_quote_misleads`). The whole string is checked, since a command cut in
# two there can have its name before the expansion.
if ((nested_quote_seen)) && text_names_a_checked_command "${command_string//$'\\\n'/}"; then
  refuse "${NESTED_QUOTE_MSG}"
fi

# The arithmetic expansions the split kept as letters (see `arith_texts`). As
# for `(( ))`, a name of the settings environment is refused wherever it
# stands, and HOME, XDG_CONFIG_HOME or PATH when the string names a checked
# command. Where the expansion stands is not read, so git before it counts too.
for text in "${arith_texts[@]+"${arith_texts[@]}"}"; do
  text="${text//$'\\\n'/}"
  [[ "${text}" == *GIT_CONFIG* ]] && refuse "${SETTINGS_ENV_MSG}"
  if expr_names_reach_env "${text}" && text_names_a_checked_command "${command_string//$'\\\n'/}"; then
    refuse "${REACH_ENV_MSG}"
  fi
done

# The names `{name}>` redirections assign (see `descriptor_names`), read like
# the arithmetic above: the settings environment wherever it stands, and HOME,
# XDG_CONFIG_HOME or PATH when the string names a checked command.
for name in "${descriptor_names[@]+"${descriptor_names[@]}"}"; do
  [[ "${name}" == GIT_CONFIG* ]] && refuse "${SETTINGS_ENV_MSG}"
  if names_reach_env "${name}" && text_names_a_checked_command "${command_string//$'\\\n'/}"; then
    refuse "${REACH_ENV_MSG}"
  fi
done

# A quoted substitution with no end found (see `quoted_substitution`). Reading
# the rest as one command is not enough: that reading splits it the same way
# and passed `echo "$(case a in a) echo '"';; esac)"; git log --output=x -1`.
for text in "${quoted_unended[@]+"${quoted_unended[@]}"}"; do
  text="${text//$'\\\n'/}"
  if text_names_a_checked_command "${text}" ||
    text_names_a_checked_command "${text//[\{\},]/}" ||
    text_names_a_checked_command "${text//[\{\},]/ }"; then
    refuse "${UNENDED_SUBST_MSG}"
  fi
done

# A trap that fires between the commands of the string: DEBUG before each one,
# ERR after one fails, RETURN when a function or a sourced file ends, and CHLD
# after any program ends. Its text runs in this shell, so what it changes
# reaches the commands below it: `trap 'cd /tmp' DEBUG; git diff -- a .env`
# prints /tmp/.env. When the string names a checked command, the text is read
# with a git command after it. Bash takes a signal's name in either case, with
# or without SIG, and by its number. Where the trap stands is not read, so one
# below the last git counts too. A trap for any other signal runs at exit or
# when the signal arrives, so what its text changes is not read.
# A signal list bash brace-expands (`{DEBUG,ERR}`) is taken to hold one that
# fires, and a brace outside quotes in the first operand is refused, since it
# can make the text and the signal both (`trap {'cd /tmp',DEBUG}`). The reading
# starts behind `set -a` when the string turns allexport on.
quoted_part_re="'[^']*'|\"(\\\\.|[^\"\\\\])*\""
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  [[ "${kinds[idx]}" == word && "${words[idx]}" == trap ]] || continue
  ((${body_flags[idx]:-0})) && continue
  trap_operands=()
  trap_raw=()
  for ((k = idx + 1; k < ${#words[@]}; k++)); do
    [[ "${kinds[k]}" == sep ]] && break
    [[ "${kinds[k]}" == word ]] || continue
    unquote_word "${raw_words[k]}"
    ((${#trap_operands[@]} == 0)) && [[ "${unquoted}" == -- ]] && continue
    trap_operands+=("${unquoted}")
    trap_raw+=("${raw_words[k]}")
  done
  bare="${trap_raw[0]-}"
  while [[ "${bare}" =~ ${quoted_part_re} ]]; do
    bare="${bare/"${BASH_REMATCH[0]}"/q}"
  done
  if brace_would_expand "${bare}" && text_names_a_checked_command "${command_string//$'\\\n'/}"; then
    refuse "blocked: bash expands the braces in \`${trap_raw[0]}\` before trap reads it, so the text and the signals of this trap are not known, and git or an allow-listed command can run after what it changes. Write the trap's text in quotes and name each signal."
  fi
  for ((k = 1; k < ${#trap_operands[@]}; k++)); do
    name="${trap_operands[k]^^}"
    brace_would_expand "${trap_raw[k]}" ||
      [[ "${name#SIG}" == CHLD || "${name}" =~ ^(DEBUG|ERR|RETURN)$ || "${name}" == "$(kill -l CHLD)" ]] || continue
    text_names_a_checked_command "${command_string//$'\\\n'/}" || break
    readings=$((readings + 1))
    ((readings > MAX_READINGS || reading_depth >= MAX_READING_DEPTH)) && refuse "${READINGS_MSG}"
    text="${trap_operands[0]}"$'\n''git log -1'
    ((allexport)) && text=$'set -a\n'"${text}"
    reason="$(gate_reading "${text}" 1)" ||
      refuse "blocked: the text of a ${name} trap runs between the commands of this string, and git or an allow-listed command can run after what it changes. ${reason#blocked: }"
    break
  done
done

# A definition that runs git for each function of this string, when one of them
# runs git. A quoted substitution can call any of them by a name that is not
# written out (`$g`, `f{f,}`), so which one a body calls is not read.
called_stubs=''
if ((fn_runs)); then
  for name in "${fn_names[@]+"${fn_names[@]}"}"; do
    called_stubs+="${name}() { git log -1; }; "
  done
fi
# `set -E` and `set -T` pass the ERR and DEBUG traps into a substitution, so a
# trap that runs git does the same for a body that calls no function.
((trap_runs)) && called_stubs+="trap 'git log -1' ERR; "

# The substitutions found inside double quotes (see `quoted_substitution`).
# As behind a program, a body is read when it names git or a GATED_PREFIXES
# command, braces expanded either way and backslash-newlines joined, or when a
# function of this string runs git.
for ((body_idx = 0; body_idx < ${#quoted_bodies[@]}; body_idx++)); do
  text="${quoted_bodies[body_idx]//$'\\\n'/}"
  # Whether a command other than a cd or a plain git read ended before this
  # body in the string (`ran_other_at`): the body runs after it.
  body_ran=0
  ((ran_other_at >= 0 && quoted_starts[body_idx] > ran_other_at)) && body_ran=1
  ((quoted_other_at >= 0 && quoted_starts[body_idx] > quoted_other_at)) && body_ran=1
  # A body can run any function of this string, so when one of them runs git it
  # is read behind definitions that run git: `"$(cd /tmp; f)"`.
  [[ -n "${called_stubs}" ]] ||
    text_names_a_checked_command "${text}" ||
    text_names_a_checked_command "${text//[\{\},]/}" ||
    text_names_a_checked_command "${text//[\{\},]/ }" || continue
  ran_gated=1
  # The body runs where an earlier directory change left the shell, whatever
  # word holds it: an assignment (`x="$(git diff ...)"`) or a redirection
  # (`<<<"$(git diff ...)"`) is no word of a command the main loop joins.
  if [[ -n "${left_dir}" ]] && ((quoted_starts[body_idx] > left_dir_at)); then
    refuse "blocked: \`${left_dir}\` may move the shell out of this checkout before this command runs. ${CHDIR_MSG#blocked: }"
  fi
  readings=$((readings + 1))
  ((readings > MAX_READINGS || reading_depth >= MAX_READING_DEPTH)) && refuse "${READINGS_MSG}"
  reason="$(gate_reading "${called_stubs}${text}" "${body_ran}")" ||
    refuse "blocked: a command substitution inside double quotes runs a command that is refused when it stands alone. ${reason#blocked: }"
  # As in `read_on_its_own`: `export GH_HOST=other; echo "$(gh pr list)"`. A
  # body inside the exported value itself (`export V="$(git log -1)"`) runs first.
  ((export_idx >= 0 && quoted_starts[body_idx] > offsets[export_idx] + ${#raw_words[export_idx]})) &&
    refuse "${EXPORT_ENV_MSG}"
done

# A loop runs its body again, so git or an allow-listed command written before
# a directory change that may leave the checkout runs from there on a later
# pass: `while git diff -- x .config/gh/hosts.yml; do cd t; ln -s ~ t; done`
# fails the first cd, follows the link on the second pass and reads from the
# home folder on the third (#452). Where the loop ends is not read, so a cd
# after a finished loop, or git before it, counts too.
if ((saw_loop && ran_gated)) && [[ -n "${left_dir}" ]]; then
  refuse "blocked: \`${left_dir}\` may move the shell out of this checkout, and this string holds a loop, which runs git or an allow-listed command again after it. ${CHDIR_MSG#blocked: }"
fi

# A function's body runs where it is called, a trap's text when the trap fires
# and a loop's body once more after itself, so each sees what the string changes
# below it: `trap 'git diff -- a .env' EXIT; cd /tmp` reads /tmp/.env. Where a
# function is called and when a trap fires are not read, so a change anywhere in
# such a string counts. The loop's directory change is refused above.
if ((fn_runs || trap_runs)) && [[ -n "${left_dir}" ]]; then
  refuse "blocked: \`${left_dir}\` may move the shell out of this checkout, and git or an allow-listed command in a function body or a trap can run after it. ${CHDIR_MSG#blocked: }"
fi
if ((fn_runs || trap_runs || loop_runs)); then
  later='blocked: git or an allow-listed command in a function body, a trap or a loop can run after a change written below it. '
  ((export_idx >= 0)) && refuse "${later}${EXPORT_ENV_MSG#blocked: }"
  ((reach_idx >= 0)) && refuse "${later}${REACH_ENV_MSG#blocked: }"
fi
# An assignment before a function call is exported to every command of the body,
# and `eval f` calls f too, so the name counts anywhere among the words. The text
# of an eval is one word (`eval 'true;f'`), so it is split at the operators. The
# body can call another function, so which one runs git is not read. A function
# name can hold a comma or a brace (`a,b`, `a}b`), so the text is split with and
# without them. A trap's text runs in this shell when it fires, and a call, an
# eval, a source or an exit can fire it with the assignment still in place
# (`trap 'git diff HEAD' EXIT; g() { exit; }; NAME=value g`).
word_breaks=$'[;&|()<>{},$`\n\t]'
comma_name_breaks=$'[;&|()<>$`\n\t]'
if ((fn_runs || trap_runs)); then
  for text in "${assigned_commands[@]+"${assigned_commands[@]}"}"; do
    [[ "${text}" == *" eval "* ]] && text=" ${text//${word_breaks}/ } ${text//${comma_name_breaks}/ } "
    for name in "${fn_names[@]+"${fn_names[@]}"}"; do
      [[ "${text}" == *" ${name} "* ]] &&
        refuse "blocked: an assignment before a call of the function ${name} reaches every command its body runs, and this string defines a function or a trap that runs git or an allow-listed command. ${GATED_ENV_MSG#blocked: }"
    done
    ((trap_runs)) || continue
    # The `-C` callback of mapfile and readarray runs in this shell too.
    for name in eval exit source . mapfile readarray; do
      [[ "${text}" == *" ${name} "* ]] &&
        refuse "blocked: an assignment before ${name} can still be in place when a trap fires, and the text of a trap in this string runs git or an allow-listed command. ${GATED_ENV_MSG#blocked: }"
    done
  done
fi

exit 0
