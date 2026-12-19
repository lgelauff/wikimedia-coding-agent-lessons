# Wikimedia agent skills by others

Skills and tools for AI agents that other people maintain, found on GitHub on 2026-12-19. We link to
them instead of copying them, because they change often and each has its own licence.

**We have not reviewed these in full.** A skill is a set of instructions that your agent will follow,
sometimes with scripts. Read it before you install it.

| Project | What it offers | Licence |
|---|---|---|
| [fuzheado/Wikipedia-AI-Skills](https://github.com/fuzheado/Wikipedia-AI-Skills) | The widest collection: 64 skills for editors and tool builders, with a [searchable directory](https://fuzheado.github.io/Wikipedia-AI-Skills/skills-explorer.html) | MIT |
| [wikimedia-enterprise/agent-skills](https://github.com/wikimedia-enterprise/agent-skills) | Wikimedia Enterprise's own skill for its API | Apache-2.0 |
| [santhoshtr/wiki-skills](https://github.com/santhoshtr/wiki-skills) | 7 skills, including Gerrit, database tables, extension development and Codex design tokens | MIT |
| [xiplus: wikimedia-text-to-sql-workspace](https://github.com/xiplus-mediawiki-programs/wikimedia-text-to-sql-workspace) | Turns questions into Wiki Replicas SQL for Quarry or Toolforge | GPL-2.0 |
| [Lazywilin/wikipedia-editing-standards](https://github.com/Lazywilin/wikipedia-editing-standards) | A digest of English Wikipedia's content, sourcing and conduct rules | MIT |
| [tieguy/wm-fetch](https://github.com/tieguy/wm-fetch) | A tool, not a skill: fetches Wikimedia pages with the user-agent, pacing and robots.txt rules built in | BlueOak-1.0.0 |
| [tieguy/wikidata-SIFT](https://github.com/tieguy/wikidata-SIFT) | Experiments in checking Wikidata edits with LLMs, with results. Archived, so no longer maintained | CC0-1.0 |
| [wikimedia/machinelearning-liftwing-inference-services](https://github.com/wikimedia/machinelearning-liftwing-inference-services) | 8 skills for people who work on LiftWing itself, not for its users | GPL-3.0 |

## Where to start in Wikipedia-AI-Skills

| You want to | Skill |
|---|---|
| Call LiftWing models | `wikimedia-ml-services` |
| Build or run something on Toolforge | `wikimedia-toolforge`, `toolforge-python`, `toolforge-nodejs` |
| Query the replica databases | `wikimedia-database` |
| Work with citations | `wikipedia-citations`, `wikipedia-reference-verifiability` |
| Handle API errors and rate limits | `wikipedia-error-handling` |

Check a claim against wikitech before you build on it: on 2026-12-19 its LiftWing pages still gave the
old `:predict` route for some models. For LiftWing, see also our own
[playbook](../agent-tooling/playbooks/liftwing-llm.md).

**Before you edit a wiki with any of these:** many Wikimedia projects restrict or ban posting text
written by an LLM. Check the rules of the wiki you work on.
