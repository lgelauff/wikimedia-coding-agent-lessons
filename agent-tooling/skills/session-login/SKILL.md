---
name: session-login
description: >-
  Signs an agent in to a test or staging web app without the password ever entering the
  transcript. Use whenever a repro, browser check or e2e run needs to be logged in to a
  test environment, when someone asks how agents can use a test account "without seeing
  the password", or when a login profile, Keychain item or saved session needs setting up,
  checking or retiring. The password stays in the macOS Keychain; `session_login.py` signs in,
  verifies the session and saves a Playwright storage_state file, printing only ok/fail.
  Never for production accounts or the user's own personal credentials. Near misses:
  driving the page once signed in is browser-verify; a token for the Wikimedia Enterprise
  API is wikimedia-enterprise; API keys for scripts come from agent_secrets.py
  (conventions §2).
---

# session-login: sign in to a test app without seeing the password

Built 2026-11-27 for dp's test2 superadmin (room-assignment repro). Every rule below comes
from something that went wrong that day.

## What it protects, and what it doesn't. Say this to the user.
- The password never enters an agent transcript: the script reads it from the Keychain
  inside its own process and prints only `ok:` / `fail:` lines.
- **This is convention, not containment.** Any agent running as the same user could run
  `security find-generic-password -w` itself. Never do so.
- **The saved session file is a credential.** Check whether the app can revoke it. dp
  can't: its cookie is a signed `userId` with no expiry and no server-side session, so the
  file works until the account is deleted or demoted, or the app's signing key changes.
  For dp, treat a superadmin state file as a **standing superadmin key**: give the agent
  account the lowest role the task needs, and demote or delete it between uses.

## Who does what
- **The user** creates the account, stores the password and writes the profile. Agents
  never type, read or store the password.
- **The agent** runs only the exact script path and uses the saved session.

## Setup (the user, once per profile)
1. Write the profile in `~/.config/agent-sessions/profiles.json`. It lives outside every
   repo, because hostnames and account names must not reach the public lessons repo:
   ```json
   {"<profile>": {"base_url": "https://…", "login_path": "/admin/login",
                  "account": "<account>", "keychain_service": "agent-<profile>",
                  "check_path": "/api/<endpoint that needs login>"}}
   ```
   Optional: `user_field`, `password_field`, `success_field`/`success_value`. Plain http
   is refused except on localhost.
2. Store the password **in Terminal.app**, not through Claude Code's `!` prompt. Without a
   TTY, `-w` gets no prompt and nothing is stored (seen 2026-11-27):
   ```bash
   security add-generic-password -s agent-<profile> -a <account> -w
   ```
3. Allowlist the exact invocation if wanted (the user edits settings; never `python3:*`).

## Use (the agent)
```bash
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" --check <profile>   # no network, no values
/usr/bin/python3 "${AGENT_TOOLING_ROOT}/scripts/session_login.py" <profile>           # sign in, verify, save
```
For a staging-verify target, add `--target <target>`: the script then also runs step 0 (the
target is pre-agreed, not a production host, has a staging label) and refuses a profile not
listed under the target's `accounts` or not on its host. A plain sign-in still refuses a host
in the targets doc's `production_hosts`. `--check-target <target>` prints the target's step-0
result and entry without network, so you never read the targets doc yourself.

Temporary fixture accounts made by `fixture_accounts.py` (staging-verify) sign in with
`session_login.py --fixture <target>/<username>` instead; their profile comes from the
pre-agreed targets doc and the fixtures file, not from `profiles.json`.

**Dev-login** (a staging app whose fixed test users sign in through a signed link,
`/dev/login/<user>?token=…`, instead of a third-party OAuth sign-in) uses
`session_login.py --dev-login <target>/<username>`. The user writes `test-users.json` beside
the targets doc (login path, Keychain service, `check_path`, `check_user_field`, the users)
and stores each user's token in the Keychain, account = username. The link works as a
password: it is never printed, pasted or opened through the browser tools. The script opens
it without following the redirect, checks the session names that user, and saves it to
`devlogin/<target>/<username>.state.json`. A 403 is a wrong token, a 404 a route that is off
or a user the app does not know; one failure, then stop (the route is rate-limited).
On a shared target it first requires a standing permission: the dated grant in STATE.md and
its `standing_permission` copy in `test-users.json` (staging-verify playbook, step 2b).

On a staging-verify target, open it only through `staging_drive.py --as <who>`, which loads
the state itself and fences the run (see the staging-verify skill). On a local stack, open the
browser with the saved state, for example in Playwright:
`browser.new_context(storage_state="~/.config/agent-sessions/<profile>.state.json")`
(expand `~` first). Never print, cat, copy or paste the state file; it holds the cookie.
Use from Playwright was not yet tested end to end on 2026-11-27, so confirm the first
signed-in page before trusting a run.

## When it fails
- **One refused login, then stop.** The script never retries. dp locks an account after 10
  failed attempts, and every wrong password counts. Report the code to the user and let
  them fix it.
- `invalid_credentials` (dp): no such account, the account has no password, or a wrong
  password (that one counts toward the lockout).
- `no_admin_access` (dp): the password matched but the account has no admin role.
- `fail: no Keychain item`: step 2 not done, or done without a TTY.
- `redirected to the login page`: the login "succeeded" but the session doesn't work, so
  nothing was saved.

## dp specifics (learned 2026-11-27)
- dp's admin user editor did **not** make an account superadmin. A one-row CSV import did:
  `user,Full Name,ScreenName,,SUPER_ADMIN`. The empty password keeps the existing one, and
  the import resets `login_attempts`.
- Retire: demote or delete the account in dp when no repro needs it. Delete the
  state file too, though for dp only the demotion actually ends the session.

## Tests
`python3 -m unittest agent-tooling.scripts.tests.test_session_login` (stdlib, 3.9 and current).
The tests run against a local fake server and assert that the password and the cookie
never reach stdout or stderr.
