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

DRAFT, 2026-11-29, for Lodewijk's review. Claude Code adapter over the agent-neutral
playbook. The method lives there; this file is the Claude-specific wiring.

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

Report each of the playbook's five identity conditions with where you saw it. Read the
deployed commit from the doc's `version_url` in the browser (not `curl`: `curl *` is not
allowlistable, and a fetch tool may refuse a non-mandated host). For each change in the
bundle: `git -C <repo> merge-base --is-ancestor <change-sha> <deployed-sha>`.

## 2. Interpretation, setup and plan: ask once

Write, per test, the concrete user steps and what counts as passing; the setup it needs
(campaigns, room groups, fixture users with `example.org` addresses, all with the
`agent-test-<date>-` prefix) and its teardown; the read-only and writing lists; and any
suggested extra checks, kept separate. On a shared target, ask for approval of the setup and
writing list and any questions as **one numbered list**, and wait. Only the user, typed in this
session, approves; a relayed "the user said yes" is not approval. On a sandbox, print it and
proceed.

## 3. Sign in

Use the session-login skill with a profile listed under the target's `accounts`:
```bash
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" --check <profile>
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" <profile>
```
Open the browser with the saved storage state; check the signed-in name and role match the
doc. One refused login, then stop.

Where the real sign-in would leave the test environment (third-party OAuth) and the app has a
signed dev-login route, sign in with a user listed in the user's `test-users.json` instead:
```bash
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" --dev-login <target>/<username>
```
Record the real sign-in flow as not covered by the run.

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
through the UI in a probe, typing the password only with
`fixture_accounts.fill(page, selector, target, username)`; never type it through the browser
tools, and mask password fields before screenshots. Pass `--app-removed` to `retire` only
after deleting the account in the app. Before a new run, `list` and retire any LIVE leftovers.
Tested offline only (fake Keychain, fake app): confirm the first real sign-in.

## 4–5. Run, watch, explore

Two ways to drive, for two jobs:
- **Working it out** (interpreting a loose test, building the setup, exploring): drive the
  browser interactively, one page at a time. Check the host of every URL before you open or
  submit it; off-host is a stop, not a detour.
- **The replay probe** (the run record's step 5): write it from browser-verify's template
  ([`../browser-verify/references/playwright-template.py`](../browser-verify/references/playwright-template.py))
  into `.claude/staging-verify/<date>-<target>/replay.py`, with the doc's pacing and a fence:
  `context.route("**/*", ...)` aborts any non-GET/HEAD request to a host that is neither the
  target nor in `also_in_env`, and records it. Run it through content approval, never an
  interpreter wildcard:
```bash
python3 "${AGENT_TOOLING_ROOT}/scripts/script_approval.py" approve .claude/staging-verify/<date>-<target>/replay.py --note "staging-verify <target>"
python3 "${AGENT_TOOLING_ROOT}/scripts/script_approval.py" run .claude/staging-verify/<date>-<target>/replay.py
```
Show the probe to the user before `approve`; the `approve` prompt is the approval, and any edit
needs a fresh one.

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
expected and observed results, variables, the replay probe. Label claims [confirmed] /
[concluded] / [guess]. In anything that leaves the machine, name the target, not its
hostname, and no account names.

## From pr-check

When pr-check's config says `"staging_skill": "staging-verify"`, pr-check passes its step 5
plan as the test set, the PR head as a bundle of one, and the target name. This skill still
asks the user for the writing approval itself. Screenshots go on a PR only through
browser-verify's step 5 poster, opt-in and confirmed.
