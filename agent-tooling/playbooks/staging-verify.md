# Playbook: staging-verify

Agent-neutral procedure for running a **provided set of tests** against a **bundle of
changes** deployed to a **remote staging or sandbox host**. The verdict labels and probe
rules are browser-verify's; this playbook adds what a local stack never needs: proof that the
target is pre-agreed staging, proof that staging runs every change in the bundle, a
purpose-made account acting only as a user, rules for data other people share, manners on
someone else's server, and staying inside the test environment. An adapter (for example a
Claude skill) supplies the host-specific wiring.

DRAFT, for Lodewijk's review. Written 2026-11-29; first used on a shared staging target on
2026-12-03; revised 2026-12-04 after an independent review of that run. The rules trace to
the gaps in browser-verify, session-login and pr-check step 6, and to Lodewijk's decisions of
2026-11-29: shared vs sandbox targets, respect for the server, never leaving the test
environment, targets both named and pre-agreed in a doc, purpose-made accounts, acting only
as a user (API only for pre-approved shortcuts), and a provided test set over a bundle. The
2026-12-03 run backs four of them with observations (marked "Seen on 2026-12-03" below).

## Contents
- The pre-agreed targets doc
- Act as a user, not as an operator
- Two kinds of target: shared and sandbox
- Inputs and project config
- Step 0: host identity (refuse anything else)
- Step 1: deployed version
- Step 2: the check list (read-only first); refused whatever the approval
- Step 2b: the setup; setup only the user can do; fixture accounts; dev-login users;
  standing sign-in permission
- Step 3: sign in with a purpose-made account
- Step 4: run the read-only checks; driving the browser (staging_drive.py)
- Step 4b: watch and explore
- Step 5: run the approved writing checks, then clean up
- Step 6: when staging and local disagree
- Step 7: verdict and run record
- Plugging into pr-check

## The pre-agreed targets doc

A target is usable only when it is **both** named by the user in this session **and** listed
in the pre-agreed targets doc. Either one alone is a refusal.

- **Where:** `~/.config/agent-sessions/staging-targets.json`, beside session-login's
  `profiles.json`, outside every repo (it names hosts and accounts).
- **Who writes it:** the user, and only the user. An agent never creates, edits or appends
  to it, not even to "add the target the user just named": a doc the agent can fill in
  agrees to nothing. If a target is missing, say so and stop.
- **This is convention, not containment**, as with session-login: an agent running as the
  same user could edit the file. A deny rule on agent file tools for it is the user's
  decision to add.
- **What it holds, per target name:**

  | Field | Meaning |
  |---|---|
  | `base_url` | The target's origin (https only). |
  | `also_in_env` | Other hosts that belong to the same test environment (an asset or API host). |
  | `kind` | `shared` (the default) or `sandbox`, with `sandbox_basis` and `reset` for a sandbox. |
  | `accounts` | The login profiles the agent may use here, each with `purpose` and `role` (see step 3). |
  | `version_url`, `version_field` | Where the deployed commit can be read. |
  | `api_shortcuts` | API calls the agent may use instead of the UI, as `METHOD /path` entries. Default: none. |
  | `fixture_accounts`, `fixture_max`, `fixture_login` | Whether the agent may create fixture user accounts here (default false), how many may be live at once (default 10), and how they sign in (`login_path`, `check_path`, optional fields as in session-login). |
  | `max_requests_per_minute`, `concurrency` | Politeness limits. Defaults 30 and 1. |
  | `approved_on` | The date the user agreed to this target, so stale entries can be reviewed. |

  The doc also holds `production_hosts` (never targeted, even if listed or named) and
  `label_pattern` (default `^(staging|stage|test|dev|qa|sandbox|preview)[0-9-]*$`).

Everything that decides what the agent may do lives in this doc. The repo config only says
which targets a project uses.

## Act as a user, not as an operator

On every target, the agent interacts **only as a user would**: through the app's pages, in a
browser, signed in with the purpose-made test account. It does not use:
- the app's API, except the calls listed in the target's `api_shortcuts`. A shortcut saves
  clicks (seed a test item, read a status); it never reaches data or actions the account
  could not reach through the UI;
- admin consoles, database access, shells, ssh, deploy tools, log servers or internal hooks,
  even where the account could;
- tricks a user could not perform: hand-made requests, edited cookies, injected scripts that
  change the page's state. Reading the page (the DOM, console, network) to collect evidence
  is fine.

A check that can only be done some other way is **COULD-NOT-RUN: needs access beyond a
user**, with what it would need, for the user to decide.

## Two kinds of target: shared and sandbox

Every target is exactly one of two kinds, declared by the user in the pre-agreed targets doc
(`kind`). The agent never infers it, and a target with no `kind` is **shared**.

- **shared:** other people use it, or it holds data or connections that matter: real
  contributors' accounts, copies of production data, mail or notifications that reach real
  inboxes, integrations with production services. Every rule in this playbook applies.
- **sandbox:** a place where the agent can do no real damage. It qualifies only when the user
  has confirmed all four:
  1. nobody but the user and agents relies on it;
  2. it holds no real personal data (seeded or synthetic data only);
  3. nothing leaves it: mail and notifications are disabled or caught by a sink, and it calls
     no production service;
  4. it can be reset or thrown away (a documented reset, a fresh preview deploy, a container).

  The user records these in the targets doc as `sandbox_basis`, one line per condition, saying how
  each holds. A sandbox entry with a condition missing is treated as shared.

What changes on a sandbox, and what does not:

| Rule | shared | sandbox |
|---|---|---|
| Step 0 host identity, step 1 deployed version | required | required |
| Sign-in via session-login, purpose-made accounts only (step 3) | required | required |
| Act as a user; API only for listed `api_shortcuts` | required | required |
| Writing checks | each approved by the user (step 2) | listed in the plan, then run without per-item approval |
| Cleanup | per item, confirmed by a read (step 5) | reset when the run ends, or left for the next reset; say which |
| Pacing, back-off, no crawling (step 4) | required | required, same defaults |
| Load or stress testing, fuzzing, scanning | refused | refused |
| Anything reaching a real person or a production system | refused | refused |
| Leaving the test environment (navigation, writes or side trips to other hosts) | refused | refused |

**Respect the server on both kinds.** A sandbox holds nothing that can be damaged, but it
still runs on a machine someone pays for and often shares with other services (a hosting
provider, a cloud project, a team's preview cluster). So only the data rules relax on a
sandbox. Request pacing, back-off on 429/503, one browser context, and the ban on load
testing and crawling stay exactly as on shared staging. A higher `max_requests_per_minute`
is the user's call, written in the targets doc, never the agent's.

**Never leave the test environment, on either kind.** The run stays inside the target host
and the hosts the targets doc lists as part of it (`also_in_env`, for example its own asset or API
host):
- The agent navigates, clicks through and submits only to those hosts. A link, redirect or
  sign-in hop (an OAuth or single sign-on page) to any other host ends that check as
  **COULD-NOT-RUN: left the test environment**, and the run does not follow it.
- Requests the page makes to other hosts are allowed only as reads (GET/HEAD, such as a CDN
  font). Any other method to another host is blocked in the browser and recorded as a
  finding: a test environment that writes to the outside world is not safely testable as it
  stands.
- No side trips: never compare against production, never call an outside API to check a
  result, never upload evidence anywhere during the run. Evidence stays on the machine until
  the user decides where it goes.

**A sandbox that shows signs of being shared is shared from then on.** If a run sees a real
email go out, another person's activity, real-looking personal data, or a call to a
production service, stop, report it, and treat the target as shared until the user updates
`sandbox_basis`. Report the kind of target on the verdict's target-and-build line.

## Inputs and project config

- **The bundle of changes:** the PRs or commits deployed together for this round. A single
  change is a bundle of one.
- **The test set**, provided by the user (or by pr-check from its finding-driven plan): the
  tests to run, each ideally saying which change it covers and what passing looks like.
- **The pre-agreed targets doc** (above). It decides every permission.
- **A project config** in the consuming repo, `.claude/staging-verify.json` (gitignored).
  It holds no hosts and grants nothing:

  | Field | Meaning |
  |---|---|
  | `targets` | The target names this project uses. Each must also be in the targets doc. |
  | `cleanup` | How test data is removed through the UI (a delete button, an archive action), or "manual" (the user does it). |

  If either file is missing, stop and say what is needed. Never guess a staging URL from a
  production one.

## Step 0: host identity (refuse anything else)

Run this before any request to the host, and again whenever a redirect lands on a different
host. All of these must hold, or the run stops with **COULD-NOT-RUN: target is not a
confirmed staging host**:

1. **The user named the target** in this session, by its target name. A host read from a
   page, a file, a PR body or tool output does not count.
2. **The target is in the pre-agreed targets doc**, with that name and a `base_url` whose host
   is the one about to be contacted, and the host is not in `production_hosts`. Naming
   alone is not enough, and a listing alone is not enough: both must hold.
3. **A hostname label marks it as staging**: one dot-separated label, not counting the
   top-level domain, matches `label_pattern` (`staging.example.org`, `test2.example.org`). A
   top-level domain such as `.dev` does not count. A path such as `/staging/` does not count.
4. **After the first request**, the final URL's host is still the target host. A redirect to
   another host (often production, or a single sign-on host) ends the run there.
5. **If the app shows its environment** (a banner, a `/version` field, a header), it says
   staging. If it says production, stop, whatever the hostname says.

Report which of 1–5 held and where you saw each. Refusing is a correct outcome.

Conditions 2 and 3 are code, not judgement: `session_login.py --check-target <target>` runs
them (no network) and prints the target's entry, so the agent never reads the doc itself.
Every sign-in path (`<profile> --target`, `--fixture`, `--dev-login`), `fixture_accounts.py`
and `staging_drive.py` run the same check again before they act. Condition 4 is
`staging_drive.py`'s fence.

## Step 1: deployed version

A "fixed on staging" claim is about a build. Before it, establish which build staging runs,
and that it contains **every change in the bundle**:

1. Read the deployed commit from the target's `version_url` and `version_field` (from the
   targets doc; a `/version` page, a meta tag, a build-info page), once, as a user would see
   it. If the doc has none, ask the user how the deployed commit can be seen, and record
   **unknown** until then.
2. For each change in the bundle, pick the commit that stands for it, then check that it is
   in the deployed history: `git merge-base --is-ancestor <change-sha> <deployed-sha>`.
   - **A merged PR:** its merge commit, from `gh pr view <N> --json state,mergeCommit`.
     Never the PR head: after a squash or rebase merge the head is not an ancestor of
     anything deployed, so every test would end COULD-NOT-RUN. GitHub's `mergeCommit` is the
     merge commit, the squashed commit, or the last rebased commit, as the merge method made.
   - **An open PR deployed from its branch** (a preview deploy): its head SHA.
   - **A named commit:** that commit.
   - If the merge commit is not an ancestor but the deploy branch was built by cherry-picks,
     say so and record the change as **unknown**; do not guess from commit messages.

   Many apps
   show only a short SHA (`git rev-parse --short`). Accept one of at least 7 hex characters
   if, in a freshly fetched clone, it resolves to exactly one commit
   (`git rev-parse --verify <short>^{commit}`); compare the full SHA and record both forms.
   A value that is shorter, not hex (`unknown`, a branch or tag name), ambiguous or not
   found counts as an **unknown** version. Also note deployed commits that are **not**
   in the bundle: they can explain a failure the bundle did not cause.
3. Outcomes, per change:
   - **deployed**: tests covering this change may say FIXED-AND-CLEAN or CONFIRMED.
   - **missing or unknown**: the tests may still run, but no verdict may say this change is
     fixed or broken on staging. Those verdicts are capped at **COULD-NOT-RUN: `<change>` is
     not in the deployed build `<sha>`**. Say whether a deploy is needed and who does it;
     never deploy as part of this playbook.
4. Note caches. A CDN or service-worker cache can serve an old bundle on a new deploy. Record
   the asset hash or bundle URL the page actually loaded, next to the deployed SHA.

## Step 2: the check list (read-only first)

**The provided test set is the plan.** Run every test the user gave and map each one to the
change(s) in the bundle it covers. Do not drop or merge a test.

**A test is a loose script, not a program.** Tests usually describe a situation and what a
user should experience ("two facilitators in one room group; the second sees the first's
assignment"), not exact clicks. Running one takes judgement: the agent works out the
circumstances the test needs and the steps a user would take. That judgement is written down
before it is used:
- **Interpretation:** per test, the concrete steps the agent will take and what it will count
  as passing. Keep the test's intent; where two readings are plausible, ask rather than pick.
- **Setup:** the circumstances to create first (step 2b).
- **Deviations:** during the run, whatever had to be done differently from the written
  interpretation, and why. A deviation that changes what a test proves is reported against
  that test.

**Loose in, deterministic out.** Judgement is allowed while working out how to run a test;
it is not allowed in the result. Every run ends with a **run record** (step 7) that
describes the tested workflow so exactly that someone else, or a later run, can repeat it
step for step and get a comparable result. A test the agent cannot describe that way is not
reported as passed.

If a test is ambiguous or cannot be done as a user, say so and ask, in one numbered list with
any other questions.

**Suggestions are separate.** If the bundle's diff shows a risky neighbour the set does not
cover (browser-verify's step 1 method), or a change no test covers, list it under
"suggested extra checks", with the reason. These run only if the user adds them. A change in
the bundle with no test is reported as **untested**, never as passing.

Then sort every check into one of two lists before touching the host:

- **Read-only:** navigation, rendering, reading lists and detail pages, console and network
  inspection, searches that store nothing.
- **Writing:** anything that creates, changes or deletes data, sends a message or an email,
  triggers a notification, a webhook or a job, uploads a file, or changes a setting. A check
  whose effect is unknown is **writing** until shown otherwise.

For each writing check, list: what it writes, which account, who could see the effect, how
the write will be confirmed by a read, and how it is cleaned up. On a **shared** target,
**print both lists and wait for the user to approve the writing list**, item by item. An
approval covers the items named, in this run only. A writing check nobody approved is
reported as **COULD-NOT-RUN: not approved**, never run "just once". On a **sandbox**, print
both lists and proceed; the refusals below still hold.

**Check the accounts' roles yourself.** Before planning which account does what, confirm
each account's role on the target as a user would see it (a profile page, an admin link that
appears or not), and record where you saw it. A testing guide or the doc's `role` field can be
wrong. Seen on 2026-12-03: a dev-login user the guide called a participant was a site admin.

### Refused whatever the approval

On every target, shared or sandbox, refuse any check that would:
- reach a real person (an email, a notification, a message, a mention, a page they watch);
- write to a production system the staging host talks to (a shared mail relay, a
  payment provider in live mode, an external wiki);
- load-test, stress-test, fuzz or scan the host.

### Step 2b: the setup

Most tests need circumstances that do not exist yet: a campaign, room groups, a few
participant accounts, an item in a given state. Building them is part of the job, and it is
writing. Produce a **setup** before the run, as its own list:

- each fixture to create (for example "campaign `agent-test-20261129-rooms`, two room
  groups, three participant accounts"), which test needs it, and how it is created: through
  the UI as the purpose-made account, through a listed `api_shortcut`, or by the user
  (below);
- every name carries the run's marker prefix (`agent-test-<YYYYMMDD>-`, the same form as
  fixture usernames), so it is findable and cannot be mistaken for real content;
- **fixture user accounts** get the lowest role the test needs (never stronger than the
  purpose-made account's) and no real email address: an address on a reserved domain
  (`example.org`, or `.invalid` if the app accepts it), never a real inbox and never the
  user's own. They are created and stored as in "Fixture accounts" below, and only on a
  target whose doc entry sets `fixture_accounts: true`;
- the teardown for each fixture: how it is removed, and in what order (users last, if
  deleting them would orphan content), or on a sandbox the reset.

The setup is part of the writing list: on a shared target it is approved with the writing
checks, item by item; on a sandbox it is printed and run. A test whose setup is refused or
fails is **COULD-NOT-RUN: setup**, with what was missing. Keep the setup reusable: write it
so the same circumstances can be rebuilt on the next round's bundle.

**When it is built.** Right after signing in (step 3), before the step-4 checks that need it.
Read-only checks that need no setup may run first. Steps 3 and 4 never wait for step 5: only
the writing *checks* do.

### Setup only the user can do

Some circumstances can only be made by an operator: a console command, a shell on the host,
an admin action the test account may not take. The agent never does these (it acts only as a
user), but a test that needs one is not lost. List it in the setup as a **user step**: the
exact command or action, where it runs (as a full path or host the user will recognise),
what it should produce, and which test needs it. Ask for it in the same numbered list as the
approvals. When the user reports it done, check its effect as a user would (the code works,
the item appears) before relying on it. Not done, or not visible: that test is
**COULD-NOT-RUN: setup (user step not done)**. Seen on 2026-12-03: access codes could only be
made with an operator command in the Toolforge shell, and with no such path the test that
needed them could not run.

### Fixture accounts: how usernames and passwords are stored

There are two kinds of account, and they are stored apart because different people write
them:

| | Purpose-made account | Fixture account |
|---|---|---|
| Created by | the user, once | the agent, during setup |
| Lives | until the user retires it | temporary: created in the setup, destroyed in the same run's teardown |
| Profile | `~/.config/agent-sessions/profiles.json` (user-written) | `~/.config/agent-sessions/fixtures/<target>.json` (helper-written) |
| Password | stored by the user in Terminal (session-login setup) | generated by the helper, straight into the Keychain |
| Keychain item | service `agent-<profile>` | service `agent-fixture-<target>`, account = the username |
| Session file | `<profile>.state.json` | `fixtures/<target>/<username>.state.json` |

**Usernames are not secret; passwords never pass through the agent.**

- **Username and email:** `agent-test-<YYYYMMDD>-<label>`, for example
  `agent-test-20261129-facilitator2`, with email `<username>@example.org`. Both go in the run
  record and the fixtures file, so the run stays reproducible.
- **The fixtures file** (`fixtures/<target>.json`, mode 600) holds per account: username,
  email, role, the run it belongs to, created and retired timestamps, and the Keychain service
  name. It never holds a password or a cookie. It grants nothing: an entry is usable only on a
  target whose pre-agreed doc entry sets `fixture_accounts: true`, up to its `fixture_max`
  (default 10 live accounts).
- **The password** is generated inside the helper's own process (`secrets.token_urlsafe`,
  at least 24 characters) and written to the Keychain through `security -i` on stdin, so it
  appears neither in the transcript nor on a command line. The helper prints only `ok:` /
  `fail:` lines, like session-login.
- **Typing it into the app** (the sign-up form, a set-password page, a sign-in form) happens
  only inside the drive script's process (`fill_fixture_password`, which calls
  `fixture_accounts.fill()`), which reads the Keychain itself and fills the field. The agent
  never types a password through interactive browser tools, never prints one, never puts one
  in a screenshot (mask password fields before capturing), and never reads one back.
- **Signing in as a fixture account** goes through session-login's mechanism, pointed at the
  fixtures file instead of `profiles.json`, and gives a session file like any other. Treat it
  as a credential: never print, copy or attach it.
- **Retirement** is part of the teardown, in this order: delete or deactivate the account in
  the app through the UI (on a sandbox, the reset does it); delete its Keychain item; delete
  its session file; mark the fixtures entry retired. Anything that could not be retired is
  listed in the report for the user.
- **Temporary by design.** Fixture accounts are part of the workflow, not of the
  environment: every run creates its own in the setup and destroys them in its teardown, and
  the run record's setup recreates them on a replay. They are never reused across runs, never
  kept "for next time", and never promoted to a purpose-made account. A fixture account still
  live after its run is a teardown failure, reported as such; a new run on that target first
  retires any it finds.
- **Same honesty as session-login:** this keeps passwords out of transcripts; it does not
  contain an agent running as the same user, which could read the Keychain itself. Never do
  so.

**The helpers** (built 2026-11-29, tested offline only): `fixture_accounts.py` (`new`,
`retire`, `list`, and a `fill()` function the drive script uses) and `session_login.py
--fixture <target>/<username>`, which takes the login settings from the target's
`fixture_login` block in the targets doc (`login_path`, `check_path`, and session-login's
optional fields). Both run step 0's check first. A username is never reused, retired or not.
An account retired without `--app-removed` is a **LEFTOVER**: it keeps its slot under
`fixture_max` and `list` flags it, until it is removed in the app and `retire --app-removed`
is run on it. Their tests use a fake Keychain and a local fake app; neither has yet run
against the real Keychain or a real staging host, so confirm the first real fixture sign-in
before trusting a run. session-login's sign-in posts JSON; for an app whose login is an HTML
form, the drive script signs in through the page instead (`--as anon`, then `fill` and
`fill_fixture_password` steps), and that session lasts for that run of the script only.

**Dev-login users** (added 2026-12-03, tested offline only). When the app's real sign-in is
a third-party OAuth flow, driving it would leave the test environment. An app may instead
offer a fixed set of test users behind a signed link (`/dev/login/<user>?token=<HMAC>`).
`session_login.py --dev-login <target>/<username>` signs in that way. Its settings come from
`test-users.json`, which the user writes beside the targets doc: the login path template,
Keychain service, `check_path` and `check_user_field`, and the users the agent may act as.
Each token sits in the Keychain (account = username), and the target must still pass step
0's checks (the same `check_target` as every other path). These users are not purpose-made in the
fixture sense: they are shared, already exist, and may carry state from earlier checks
(joined consultations, votes). The plan says which state each test needs and how it was
checked. The OAuth sign-in itself is then not covered by the run; say so in the report.

**Standing sign-in permission** (decided by Lodewijk, 2026-12-05: option B of review defect 4).
A dev-login sign-in writes on a shared target: it creates or updates that user's participant
row. It may happen without a per-run ask only when **both** hold:
1. **The grant is in STATE.md.** The project's STATE.md (`$AGENT_NOTES_DIR/<project>/STATE.md`) has, under
   a `## Standing…` heading, a line naming the target, the date, `dev-login` and `sign-in`.
   It is written only after Lodewijk's yes, typed in a chat that counts, and quotes it with
   that date.
2. **A dated copy is in `test-users.json`.** The target's entry carries
   ```json
   "standing_permission": {"sign_in": true, "granted_on": "YYYY-MM-DD",
                           "target": "<target>", "state_md": "<notes dir>/<project>/STATE.md"}
   ```
   It has no other keys except an optional `note`. Lodewijk writes it; `~/.config/agent-sessions`
   is outside the agent write boundary, so an agent cannot grant itself the block.

`session_login.py --dev-login` (and `staging_drive.py --as dev-login:`) refuse a shared target
when the copy is missing, undated, names another target or claims more than sign-in, or when
the STATE.md it names no longer has the matching grant line. That last case is drift: STATE.md
is overwritten as work moves, so a grant dropped there ends the permission at the next sign-in.
On success the script prints the date it relied on; put that line in the report. `--check-target`
shows the same result without signing in. Sandbox targets need no grant.

The check is a floor, never approval. With no grant, **ask before every dev-login sign-in on a
shared target**, typed in the session. Every write after sign-in (joining, consenting,
voting) needs per-item approval either way.

## Step 3: sign in with a purpose-made account

Sign in only through the session-login mechanism, so the password never enters the
transcript, and only with an account that was **made for this purpose**:

- The login profile is listed under the target's `accounts` in the pre-agreed targets doc.
  A profile that exists in session-login but is not listed for this target is refused:
  `session_login.py <profile> --target <target>` enforces this, plus step 0, and refuses a
  profile whose host is not the target's.
- Its entry says what it was made for (`purpose`, for example "agent testing on this
  target") and its `role`. The account was created for agent testing and is used for nothing
  else: never the user's own account, never a real contributor's, never a shared team login,
  never an account repurposed from something else.
- Its role is the lowest the test set needs. If a test needs more than the listed role, that
  test is **COULD-NOT-RUN: needs role `<role>`**; never sign in with a stronger account to get
  around it.
- If the app shows the signed-in account's name or role, check it matches the doc before the
  first test, and stop if it does not.

If the profile is missing or refused once, stop: report the code and let the user fix it
(session-login never retries, and lockouts count every wrong password).

Treat the saved session file as a credential: never print, copy or attach it.

## Step 4: run the read-only checks

### Driving the browser: one fenced script

Every interaction with the target, signed in or not, goes through `staging_drive.py`. The
interactive browser tools are not used on a staging target: they cannot load the saved
session (so they would act as the user's own account, or need the cookie injected by hand,
which is an edited cookie and puts it in the transcript), and they have no host fence.

The agent writes **steps as data** (a JSON list: go to a path, click a control, fill a field,
expect a text, answer dialogs, take a screenshot or a text snapshot), and the script runs
them headless with the saved session of the chosen account. Before the browser starts it
checks step 0, that the account is allowed on the target, that its session file exists, and
every step: a goto off the test environment, a URL carrying a token, the dev-login route, or
an API call not in `api_shortcuts` is refused. While running, it aborts any navigation off
the environment's hosts (COULD-NOT-RUN: left the test environment) and any non-GET request to
another host, paces actions from the doc, and backs off on 429/503. Because the steps are not
code, one approval of the script covers the whole run, and a new steps file needs none.

- **Working it out** (interpreting a loose test, building the setup, exploring): run short
  steps files that end in a `snapshot`, read the snapshot, write the next steps.
- **Running the tests and the replay:** the run record's steps files (step 7) are replayed
  as they are.

Seen on 2026-12-03: without this, signing in as the test account needed an ad-hoc driver
script outside the approval flow.

### Probe rules

Use browser-verify's probe rules (headless, console/pageerror/requestfailed listeners
attached, wait on locators, never `networkidle`; the drive script does all of these), plus
these, on shared and sandbox targets alike:

- **Pace requests.** At most `max_requests_per_minute`, one browser context unless the
  targets doc says otherwise. Block what the check does not need (analytics beacons, video) only if it
  does not change the behaviour under test.
- **Back off.** On HTTP 429 or 503, honour `Retry-After`, or wait at least 60 seconds; after
  a second one, stop and report. Never retry a failing write.
- **No crawling.** Visit the pages the plan names and those step 4b's bounded exploring leads
  to, not every link found.
- **Record evidence** per check: final URL, status, the assertion text, the console and
  network failures, and a screenshot. Redact usernames and email addresses of anyone but the
  test account before the evidence leaves the machine.

## Step 4b: watch and explore

**Watch the whole time.** A test can pass while something else breaks next to it. During
setup, every test and exploring, note anything unexpected even when it is not what the test
asks about: console errors and page exceptions, failed or 4xx/5xx requests, a page much slower
than its neighbours, a layout that breaks, a control that does nothing, wrong or untranslated
text, a missing label, data that looks wrong.

**Then explore, in a bounded way.** After the tests, spend a stated budget (for example 15
minutes or 30 page views, whichever comes first, inside the pacing limits) acting as a curious
user around the bundle's changes: the screens the diff touches and their neighbours, the flows
the setup made possible, edge cases the tests skipped (empty states, long names, a second
user, the back button, a reload mid-flow, a narrow screen). Exploring is not crawling: it
follows what a user of these features would do next, not every link.

What exploring may write:
- **shared target:** read-only, plus actions on the run's own fixtures that the approved
  setup already covers. Anything else is listed as a suggested follow-up, not done.
- **sandbox:** any user action in the app, within the never-refused rules (nothing reaching a
  real person, never leaving the test environment).

**Every unexpected finding becomes deterministic.** Before reporting it, reproduce it once
and write it into the run record as numbered user steps with expected and observed results
and the evidence. One that will not reproduce is reported as **seen once, not reproduced**,
with what was seen. Say for each whether it looks caused by the bundle (it touches a changed
area, or is absent on a build without the change) or pre-existing, and label that
[confirmed] / [concluded] / [guess].

## Step 5: run the approved writing checks, then clean up

1. Mark everything you create so it is findable: the prefix `agent-test-<YYYYMMDD>-` in a
   title or name field, where the app allows one.
2. With the setup in place (step 2b), run only the writing checks in the plan (on a shared
   target, only the approved ones), in the order listed. Note every deviation from the
   written interpretation as it happens.
   - **Confirm every write with a read.** After each write, a step reads back its effect (the
     item listed, the count changed, the API shortcut returns it). A write with no read-back
     is not counted as done.
   - **Confirm dialogs on purpose.** Some writes ask "Are you sure?" in a native dialog. The
     drive script dismisses dialogs unless a `{"dialogs": "accept"}` step came first, and it
     logs every dialog. Seen on 2026-12-03: a dismissed confirm() made a write silently not
     happen; only the read-back showed it.
3. On a **sandbox**, reset it with its `reset` route when the run ends, or say that it is
   left for the next reset; the rest of this step is for shared targets.
   On a **shared** target, **clean up** through the UI with the project config's `cleanup`
   route (or a listed `api_shortcut`), then confirm with a read that each item is gone (or
   archived, if the app cannot delete: seen on 2026-12-03, an empty consultation could be
   deleted, one with votes only archived). An item you could not remove is listed in
   the report with its location, for the user to remove. Cleanup that only a human can do is
   handed over, never skipped silently.
4. If a writing check had an effect you did not expect (an email sent, a visible change for
   other users), stop the run and report it first, before any further check.

## Step 6: when staging and local disagree

A check that passes locally and fails on staging, or the reverse, is a finding in itself.
Before calling it a bug, rule out in this order, and say which one you ruled out and how:

1. **Version:** a change in the bundle is not deployed, or the build holds commits outside
   the bundle (step 1).
2. **Cache:** an old bundle or response was served (asset hash, `Cache-Control`, a hard reload
   in a fresh context).
3. **Data:** staging data differs from local fixtures (a record that exists only on one side,
   a different role on the test account, a long list that paginates).
4. **Configuration:** a feature flag, an environment variable, a service local mocks out
   (mail, search, an external API), a different locale or time zone.
5. **Infrastructure:** a proxy, a CDN, HTTPS-only behaviour, a different domain for cookies.

Report the disagreement as its own line: what differed, which causes were ruled out with
what evidence, and which remain. Trust the deployed system over the local one for "is it
broken for users"; trust neither alone for "is the code wrong".

## Step 7: verdict and run record

For each test in the set (and each extra check the user added), use browser-verify's labels
with evidence, and name the change(s) it covers:
- **CONFIRMED:** the bug reproduces on staging, on the build recorded in step 1.
- **FIXED-AND-CLEAN:** the behaviour now works, no console or page errors, **and** step 1
  showed the covered change deployed.
- **REGRESSION:** a test failed, or new console errors appeared.
- **COULD-NOT-RUN:** with the reason: not a pre-agreed staging host, change not deployed or
  version unknown, not approved, needs access beyond a user, needs a stronger role, left
  the test environment, sign-in failed, rate-limited, host down.

Then, as its own lines:
- **Target and build:** target name (not the hostname, if the report is public), its kind
  (shared or sandbox), the deployed SHA, and per change in the bundle: deployed or not.
- **Per change:** each change in the bundle with the tests that cover it and their verdicts;
  a change with no test is **untested**.
- **Suggested extra checks** that were not run, with why they were suggested.
- **Unexpected findings** (step 4b): each with its reproduction steps, reproduced or seen
  once, and whether it looks caused by the bundle or pre-existing. State the exploring budget
  used and which areas it covered, so "found nothing" has a known scope.
- **Setup and deviations:** the fixtures built, how each test was interpreted, and every
  deviation from that interpretation, so a person can judge whether the test proved what it
  was meant to.
- **Writes and cleanup:** each approved write, its read-back, whether it was cleaned up, and
  what is left for the user.
- **Disagreements with local** (step 6).
- **One-line overall verdict.**

### The run record (deterministic and reproducible)

Write it to the consuming repo's `.claude/staging-verify/<date>-<target>/` (check the path is
gitignored first). It describes **what was actually done**, not what was planned:

1. **Context:** target name and kind, deployed SHA, the bundle (each change and whether it
   was deployed), the account profile and its role, the date and time, the browser and its
   version, viewport and locale.
2. **Setup as executed:** each fixture with its exact name, the exact steps that created it
   (page, control, value), and its teardown.
3. **Each test as executed:** numbered steps, each one an action a user takes (go to page X,
   click the control labelled Y, type Z into field W) followed by the expected result and the
   observed result, with the evidence file for it. No step may say "set things up as needed"
   or "check it looks right": every step names its target and every check names what counts
   as passing.
4. **Variables:** whatever has to change on a re-run (the date in the marker prefix, a
   generated ID) is named as a variable, never left as a literal that only worked once.
5. **Replay steps:** where the steps can be automated, the `staging_drive.py` steps files
   that replay the setup and tests from the record, with the account each runs as, so the
   next round's bundle can be checked by running them again. Steps that need human
   judgement stay as written steps and are marked so.
6. **Unexpected findings**, each as its own numbered reproduction.
7. **Verdict per test**, matching the summary above.

A re-run of the record on the same build should give the same verdicts. If it does not, that
difference is itself a finding (flakiness, hidden state or timing) and is reported as such.

## Plugging into pr-check

pr-check's config has a `staging_skill` slot, and its step 6 recommends a human staging pass.
With `"staging_skill": "staging-verify"`:

- pr-check step 6 still decides **whether** staging is needed, by its own criteria.
- If it is, pr-check names this playbook and passes the finding-driven plan from its step 5
  as the test set, the PR as a bundle of one (step 1 picks its commit: the merge commit once
  merged), and the target name. It does not run it unasked: the writing-check approval in
  step 2 belongs to the user, in the session that runs the checks. pr-check's skill says the
  same from its side (its step 6).
- The verdict's staging section then carries this playbook's per-check verdicts and the
  target-and-build line. A COULD-NOT-RUN for version mismatch means "deploy, then re-run",
  not "verified".
- Checks that need human judgement (screen readers, wording, irreversible identity flows)
  stay recommended for a person; this playbook does not replace them.
