---
name: staging-verify
description: >-
  Runs a provided set of tests against a bundle of changes on a remote staging or sandbox
  host, explores around them, and returns per-test verdicts plus a reproducible run record.
  Use whenever someone asks to test, check or confirm changes on staging, a test wiki or a
  preview deploy — "test this round's changes on test2", "is the fix live on staging", "run
  these checks on staging after the deploy" — or when pr-check's staging_skill slot names
  it. Use it INSTEAD of pointing browser-verify at the remote URL: that skips what a shared
  host needs, so a production host or an old build passes as staging and a test writes data
  other people see. This accepts only pre-agreed hosts, checks every change is deployed,
  acts only as a user with a purpose-made account, builds the setup the tests need, writes
  on shared hosts only after approval, paces requests, never leaves the test environment,
  and cleans up. Near misses: a local stack is browser-verify; signing in alone is
  session-login; the merge decision is pr-check.
---

# staging-verify: test a bundle of changes on staging

DRAFT for Lodewijk's review (written 2026-11-29, first staging run 2026-12-03, revised
2026-12-04 after review). Claude Code adapter over the agent-neutral playbook. The method
lives there; this file is the Claude-specific wiring.

Read the playbook: [`../../playbooks/staging-verify.md`](../../playbooks/staging-verify.md).
Follow its steps 0–7 in order. Step 0 (host identity) and step 1 (deployed version) are not
optional and come before anything else touches the host.

## The rules that never relax

- **Pre-agreed hosts only.** The user names the target in this session **and** it is in
  `~/.config/agent-sessions/staging-targets.json`. Never create, edit or append to that doc,
  not even to add a target the user just named; if it is missing, say so and stop.
- **Purpose-made account only**, listed for that target in the doc, at the lowest role the
  tests need.
- **Act as a user.** Pages and controls only; the API only for the target's listed
  `api_shortcuts`; no admin consoles, database, shell, ssh or deploy tools.
- **Respect the server:** the doc's pacing, one context, back off on 429/503, no load
  testing, no crawling.
- **Never leave the test environment**, and nothing reaches a real person.
- **Shared or sandbox** comes from the doc's `kind` (default shared); never decide it
  yourself. Only the data rules relax on a sandbox.

## Inputs

- The **bundle**: the PRs or commits deployed together for this round.
- The **test set** the user provides. Ask up front: "Which target, which changes are in this
  round, and which tests?" If tests are missing, ask; do not invent the set.
- `.claude/staging-verify.json` in the consuming repo (only target names and the cleanup
  route). Check it is ignored: `git -C <repo> check-ignore -q .claude/staging-verify.json`.

## 0–1. Host identity and deployed build

Report each of the playbook's five identity conditions with where you saw it. Conditions 2
and 3, and the target's entry, come from the script; never read the doc yourself:
```bash
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" --check-target <target>
```
Read the deployed commit from the doc's `version_url` with the drive script (a `goto` and a
`snapshot` step; not `curl`, which is not allowlistable). For each change in the bundle,
pick its commit as the playbook's step 1 says: for a merged PR the merge commit, never the PR
head (a squash- or rebase-merged head is never an ancestor of the deploy):
```bash
gh pr view <N> --repo <owner/repo> --json state,mergeCommit,headRefOid
git -C <repo> merge-base --is-ancestor <commit> <deployed-sha>
```

## 2. Interpretation, setup and plan: ask once

Write, per test, the concrete user steps and what counts as passing; the setup it needs
(campaigns, room groups, fixture users with `example.org` addresses, all with the
`agent-test-<YYYYMMDD>-` prefix), who builds each piece (the agent as a user, or the user for
an operator-only step such as a console command) and its teardown; the read-only and writing
lists, with the read that confirms each write; and any suggested extra checks, kept separate.
Check each account's role on the target yourself; a testing guide can be wrong. On a shared
target, ask for approval of the setup and writing list, the user steps and any questions as
**one numbered list**, and wait. Approval is as in OPERATING-NOTES: the user, typed in this
session, or typed in QUE-00 to a card that names this session, for exactly what the card
says. A relayed "the user said yes" is not approval. On a sandbox, print it and proceed.

## 3. Sign in

Use the session-login skill with a profile listed under the target's `accounts`; `--target`
makes the script refuse a profile that is not listed or not on the target's host:
```bash
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" --check <profile>
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" <profile> --target <target>
```
Then check, with the drive script, that the signed-in name and role match the doc. One
refused login, then stop.

Where the real sign-in would leave the test environment (third-party OAuth) and the app has a
signed dev-login route, sign in with a user listed in the user's `test-users.json` instead:
```bash
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" --dev-login <target>/<username>
```
On a shared target this needs a standing permission: Lodewijk's dated grant in the
project's STATE.md plus a matching `standing_permission` copy in `test-users.json` (playbook,
step 2b). The script refuses without both and prints the date it relied on; `--check-target`
shows it in advance. No grant: ask before every dev-login sign-in. Passing the check is never
approval for any write after sign-in. Record the real sign-in flow as not covered by the run.

**Fixture accounts** (only where the doc sets `fixture_accounts: true`) are temporary:
created in the setup, retired in the same run's teardown. Follow the playbook's storage
table:
```bash
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/fixture_accounts.py" new <target> <label> --role <role> --run <run-id>
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" --fixture <target>/<username>
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/fixture_accounts.py" retire <target> <username> --app-removed
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/fixture_accounts.py" list <target>
```
`new` prints the username and email, never the password. Create the account in the app
through the UI with the drive script, typing the password only with a
`fill_fixture_password` step; never type it any other way (the script masks password fields
in screenshots). Pass `--app-removed` to `retire` only after deleting the account in the app;
an account retired without it is a LEFTOVER that keeps its slot until you remove it in the
app and run `retire --app-removed` on it again. Before a new run, `list` and deal with any
LIVE or LEFTOVER entries. Tested offline only (fake Keychain, fake app): confirm the first
real sign-in.

## 4–5. Run, watch, explore

**Every step on the target goes through the drive script**, signed in or not. Do not use the
Browser pane, Claude in Chrome or computer use on a staging target: they cannot load the
saved session (the extension would act as the user's own account; injecting the cookie is an
edited cookie and puts it in the transcript), and they have no host fence. Write steps as
JSON (the ops are listed in the script's docstring), validate, then run:
```bash
python3 "${AGENT_TOOLING_ROOT}/scripts/staging_drive.py" <target> --as <who> --steps <run-dir>/steps/<name>.json --out <run-dir>/<name> --check
python3 "${AGENT_TOOLING_ROOT}/scripts/staging_drive.py" <target> --as <who> --steps <run-dir>/steps/<name>.json --out <run-dir>/<name>
```
`<who>` is `anon`, `profile:<name>`, `fixture:<username>` or `dev-login:<username>`;
`<run-dir>` is `.claude/staging-verify/<date>-<target>` in the consuming repo. Use the
`python3` that has Playwright (browser-verify step 3 installs it); `/usr/bin/python3` does
not. The script is in the plugin, outside the consuming repo, so it is approved as this exact
command at its first prompt, not through `script_approval.py`; its steps are data, so a new
steps file needs no new approval. Never write a Python probe for the target instead.
- **Working it out** (interpreting a loose test, building the setup, exploring): short steps
  files ending in a `snapshot` step; read `<out>/<name>.txt`, then write the next steps.
- **Writes:** follow each with a read-back step. Put `{"dialogs": "accept"}` before a write
  that asks for confirmation; dialogs are dismissed otherwise, and the write silently does
  not happen.
- Exit 3 is COULD-NOT-RUN (left the test environment, rate-limited twice): stop and report.

Watch for unexpected errors throughout (console, failed requests, slow pages, broken layout,
wrong text). After the tests, explore within the stated budget around the changed areas.
Reproduce each unexpected finding once before reporting it. Then tear down the setup (or on a
sandbox, reset) and confirm with a read.

## 6–7. Verdict and run record

Rule out version, cache, data, configuration and infrastructure before calling a
staging-only failure a bug. Report per test CONFIRMED / FIXED-AND-CLEAN / REGRESSION /
COULD-NOT-RUN with evidence and the change(s) it covers; then untested changes, unexpected
findings, setup and deviations, writes and cleanup, and a one-line verdict. Write the run
record to `.claude/staging-verify/<date>-<target>/` (check it is gitignored): exact user steps,
expected and observed results, variables, the replay steps files. Label claims [confirmed] /
[concluded] / [guess]. In anything that leaves the machine, name the target, not its
hostname, and no account names.

## From pr-check

When pr-check's config says `"staging_skill": "staging-verify"`, pr-check passes its step 5
plan as the test set, the PR as a bundle of one (step 1 above picks its commit), and the
target name. This skill still
asks the user for the writing approval itself. Screenshots go on a PR only through
browser-verify's step 5 poster, opt-in and confirmed.
