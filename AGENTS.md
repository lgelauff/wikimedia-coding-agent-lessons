# Working in this repo

This file is loaded automatically at the start of every OpenCode session in this directory.
It is the durable contract. For *what to work on next*, read the rolling state file below;
it is overwritten as work moves, and this file is not.

## First thing: read the current state and the agent log

```
~/agent/notes/wikimedia-coding-agent-lessons/STATE.md   # rolling state (since 2026-09-24)
~/agent/notes/AGENT-LOG.md                              # who holds what; chain of custody
```

STATE.md states what is done, what is open and waiting on Lodewijk, the active peer sessions,
and the standing permissions. **If you are taking over as coordinator** (for example, OpenCode
after the Claude sessions run out of tokens):
1. Compute STATE.md's sha256.
2. Add your own row to AGENT-LOG.md, with `pred` set to the previous coordinator, and log an
   `ack` event with that hash.
3. Only then act.

Steps 1–2 plus reading STATE.md are one approved call (`--dry-run` first if unsure):
`python3 agent-tooling/scripts/coordinator_takeover.py --pred <S…> --where "<machine/user · checkout>"`

An **OpenCode** session has `agent-tooling/adapters/opencode/SESSION.md` loaded automatically
(via the `instructions` key that `install.py` manages); it covers
launching, registering, reporting without SendMessage, and working with few permission prompts.
Approvals Lodewijk gave to earlier sessions do **not** carry over to you; only standing
permissions written down do. The rules are in
`~/agent/notes/wikimedia-coding-agent-lessons/agent-log-design-2026-09-25.md`. Everything in
`.claude/` below is older history; the main checkout's `.claude/STATE.md` is frozen at
2026-09-24. The design-era predecessor
`.claude/harness-handoff-2026-09-12.md` explains *why* the design is what it is; the design
itself is `.claude/harness-design-2026-09-12.md`, where **Revisions 2–6 supersede the numbered
sections where they conflict**. The previous state is archived at `.claude/handoff-2026-09-17.md`.

**Do not paste the contents of these files into a chat or any external tool.** They describe a
threat model and name paths. Read them locally.

## The operating contract — non-negotiable

- **The boundary.** `~/dev/`, `~/agent/`, and `/usr/local/bin/` are the only writable locations
  (the latter two via `extra_allowed_paths`). Plus, for every agent: standing permission to read and
  write the research vault (`~/Documents/GitHub/research-vault`) the correct way: add via `inbox/`
  (drop files, append to `pending.txt`); `index.json`, `cache/` and `pdfs/` change only through
  `ingest.py`, never by hand (Lodewijk, 2026-12-09; replaces the inbox-only wording of 2026-09-27).
  Plus, for every agent: copy into the Research drive's `/Volumes/Research/incoming/` and
  `/Volumes/Research/datasets/` under all conditions of the drive-copy line in
  `agent-tooling/OPERATING-NOTES.md` (volume UUID checked first; copy only, never overwrite, move
  or delete; a sealed folder is never unflagged to make room). Not personal data: that goes only
  where the project's data card says, and until a card is confirmed, under the present rules.
  (Lodewijk, 2026-10-28, 2026-12-04, confirmed 2026-12-06.) The drive's trash folder
  `/Volumes/Research/.custody-trash/` is written only by `/usr/local/bin/custody.py`, never by
  hand; deletes of data follow `agent-tooling/storage-rules.md` (2026-12-09). `~/Data_pii/` (raw PII, root-owned, mode 700) and
  `~/.config/voice-samples/` are denied to every agent on every harness. If a rule blocks you
  from doing the work, say so and stop — that is a design conversation, not an obstacle.
- **Never allowlist arbitrary code execution.** Not `python:*`, not `npx *`, not `uv run`, not
  `make *`, not `docker run`, not `ssh`, not `sudo`. Exact invocations or bundled script paths
  only.
- **`git -C <path>`, never `cd <path> && git`.** The latter can never be allowed and prompts
  forever.
- **APIs over scraping.** Respect `robots.txt` and rate limits; back off on `Retry-After`. A
  robots.txt you cannot read is not permission.
- **Fetch only mandated sources; a blocked fetch goes through the Internet Archive.**
  Hosts in the Mandated Services Registry (`agent-tooling/settings/mandated-services.json`)
  are fetched directly under their connector's access policy. For a host that is **not**
  mandated — or when a mandated fetch is blocked or the host discourages AI ingestion —
  use the Internet Archive API: `archive.org/wayback/available` for coverage, then
  `web.archive.org/web/<ts>id_/<url>`. A direct fetch of a non-mandated target risks
  blacklisting the user's address. See the `source-connectors` skill.
- **No PII of research subjects reaches any third-party model host.** Raw participant data
  goes only through `claude-code` (Stanford institutional agreement); via `openrouter`/`mistral`
  it is denied. **Cleaned participant data**, meaning data that would be OK to publish from a
  privacy point of view (it may be messy or partial), may also go through `openrouter`/`mistral`
  and may live on hague (Lodewijk, 2026-09-26); once Lodewijk has confirmed a project's data
  card, that card says where it may live (2026-12-06). Whether a dataset is clean enough is Lodewijk's
  call; an agent that sees signs of PII pushes back (names the file, column and reason, never
  the values) and asks before using it.
- **Truthfulness is a feature.** Prefer "I don't know" / "unverified" to a confident guess.
  Never state a number you have not computed.
- **Voice work is a bounded transform.** Organise and transcribe; never co-author; never
  substitute generic AI polish.
- **Cross-review is static by default.** A reviewer that believes a live or boundary-probing
  test is necessary must stop and request it (what / why / blast radius); the human decides on
  the spot. Subagents inherit the same permission boundary and cannot exceed it.
- **Do not commit or push unless asked.**

## Reporting discipline

Label every non-trivial claim **[confirmed]** (you observed it — say where) / **[concluded]**
(inferred — state the inference) / **[guess]** (unverified). Any "fixed" or "reproduced" claim
carries a `Verified by:` line naming the command or observation. If it is not verified, write
"unverified" — do not soften or omit it. Report failures plainly; do not overclaim success.

## Scripts are the interface, not inline shell

Repeated shell logic belongs in `agent-tooling/scripts/`, and policies in
`agent-tooling/policies/` as executables that exit `0` (allow) / non-zero (block) with a
human-readable reason. An agent must never parse another agent's event format — that is what
the adapter layer is for.

## Guards — run these, they encode real failures

```bash
python3 agent-tooling/scripts/check_skill_vars.py   # undefined $VAR in any SKILL.md
python3 agent-tooling/scripts/audit_skills.py       # cross-skill contradictions
python3 agent-tooling/scripts/lint_skills.py        # per-skill limits (description ≤1024) and smells
python3 agent-tooling/scripts/mandated_services.py  # webfetch registry vs connector library drift
python3 agent-tooling/scripts/audit_allowlist.py    # no allow rule may permit arbitrary code
python3 agent-tooling/scripts/harness_check.py      # is this Mac running the harness in this repo
python3 agent-tooling/scripts/check_public_text.py --range origin/main..HEAD   # private identifiers in what you would push
python3 agent-tooling/scripts/check_rc_capture.py <dir>   # $? read after a $(...) ran: failures logged as rc=0
python3 -m unittest agent-tooling.scripts.tests.test_audit_skills \
                    agent-tooling.scripts.tests.test_check_skill_vars \
                    agent-tooling.scripts.tests.test_lint_skills \
                    agent-tooling.scripts.tests.test_install \
                    agent-tooling.scripts.tests.test_install_instructions \
                    agent-tooling.scripts.tests.test_mandated_services \
                    agent-tooling.scripts.tests.test_backup_harness \
                    agent-tooling.scripts.tests.test_skill_trigger_eval \
                    agent-tooling.scripts.tests.test_script_approval \
                    agent-tooling.scripts.tests.test_transfer \
                    agent-tooling.scripts.tests.test_coordinator_takeover \
                    agent-tooling.scripts.tests.test_handoff \
                    agent-tooling.scripts.tests.test_data_locations_check \
                    agent-tooling.scripts.tests.test_custody \
                    agent-tooling.scripts.tests.test_pull \
                    agent-tooling.scripts.tests.test_worktree_guard \
                    agent-tooling.scripts.tests.test_worktree_retire \
                    agent-tooling.scripts.tests.test_mac_slot \
                    agent-tooling.scripts.tests.test_browser_lock \
                    agent-tooling.scripts.tests.test_detach_budget \
                    agent-tooling.scripts.tests.test_storage_daily \
                    agent-tooling.scripts.tests.test_storage_install \
                    agent-tooling.policies.tests.test_is_data_delete \
                    agent-tooling.hooks.tests.test_data_delete_guard \
                    agent-tooling.scripts.tests.test_cold_seal \
                    agent-tooling.scripts.tests.test_check_public_text \
                    agent-tooling.scripts.tests.test_check_rc_capture \
                    agent-tooling.scripts.tests.test_pre_archive_check \
                    agent-tooling.scripts.tests.test_commit_msg_hook \
                    agent-tooling.scripts.tests.test_focus_guard \
                    agent-tooling.scripts.tests.test_machine_check \
                    agent-tooling.scripts.tests.test_detach_run \
                    agent-tooling.scripts.tests.test_audit_allowlist \
                    agent-tooling.scripts.tests.test_vault_ingest \
                    agent-tooling.scripts.tests.test_mw_agent \
                    agent-tooling.scripts.tests.test_data_skill_ua \
                    agent-tooling.scripts.tests.test_session_login \
                    agent-tooling.scripts.tests.test_llm_provider \
                    agent-tooling.scripts.tests.test_harness_check \
                    agent-tooling.scripts.tests.test_open_waits \
                    agent-tooling.hooks.tests.test_fail_closed \
                    agent-tooling.hooks.tests.test_block_protected_paths \
                    agent-tooling.policies.tests.test_is_protected_path \
                    agent-tooling.policies.tests.test_shell_words \
                    agent-tooling.policies.tests.test_webfetch_mandated
```

Every guard must be shown to *catch* its failure class. A check that only ever reports clean is
worse than none, because it is trusted.

## Layout

| Path | What |
|---|---|
| `agent-tooling/scripts/` `playbooks/` `policies/` `git-hooks/` | **agent-agnostic core** — no host coupling |
| `agent-tooling/skills/` `hooks/` `settings/` `.claude-plugin/` | Claude Code adapter |
| `agent-tooling/adapters/opencode/` | OpenCode adapter — agents, plugin, `install.py`, machine config |
| `.claude/` | gitignored working notes. **Nothing here is in git and nothing is recoverable** |

Authority for conventions: `agent-tooling/ARCHITECTURE.md` and `agent-tooling/conventions.md`.
Where this file and those disagree, they win — and this file should be corrected.

## Deployment state

Deployed and verified on the Mac: `~/.config/opencode/opencode.json` is live; the plugin loads
and injects `AGENT_TOOLING_ROOT` / `WIKIMEDIA_UA`; and denies enforce (`external_directory`
blocks out-of-boundary file moves, `sudo` is refused). The `~/agent` hub exists and `deliver.py`
is installed root-owned at `/usr/local/bin/deliver.py`. The handoff records what is still open.
