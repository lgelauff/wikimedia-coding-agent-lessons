# Playbook: LiftWing LLMs — the cheap external model for bulk work

Wikimedia LiftWing serves open-weight models (Qwen and a few task models) through a **keyless,
OpenAI-compatible** endpoint on `api.wikimedia.org`. It is the cheap external LLM for bulk
classification, extraction, scoring and validation — and the privacy-preferable option when
the input is wiki content.

Replaces the former `liftwing-llm` skill. The knowledge lives here and in
`scripts/llm_provider.py`; there is no skill wrapper, because "which cheap model do I delegate
to" is answered by configuration (`AGENT_LLM_PROVIDER`) rather than by a procedure.

## Never hand-roll the HTTP call

```bash
AGENT_LLM_PROVIDER=liftwing python3 "${AGENT_TOOLING_ROOT}/scripts/llm_provider.py" "your prompt"
```

`llm_provider.py` dispatches on `AGENT_LLM_PROVIDER` across `claude-code | liftwing |
openrouter | mistral`. It handles the endpoint, the default model (`llm-qwen3-14b`) and the
rate budget. Hand-rolling a `curl` re-implements all three, badly.

## Models

Source: wikitech
[`Machine_Learning/LiftWing/Large_Language_Models`](https://wikitech.wikimedia.org/wiki/Machine_Learning/LiftWing/Large_Language_Models),
revision of 2026-12-17, read 2026-12-19. The page is marked as a draft and says models and
endpoints may change without notice: re-read it before a large run.

| Model | Context | Use | Through `llm_provider.py`? |
|---|---|---|---|
| `llm-qwen3-14b` | 16,384 | general purpose; our default | yes |
| `llm-qwen36-27b` | 32,768 | general purpose, text only; may be retired (below) | yes |
| `llm-qwen38-27b` | 262,144 (below) | general purpose, text only; the newer version | yes |
| `llm-gpt-oss-safeguard-20b` | 16,384 | classifies text against a policy you put in the prompt | yes (one live call, 2026-12-19) |
| `llm-clef-flash` | 16,384 | decision model, `:predict` endpoint only | no |
| `llm-clef-omni` | 65,536 | decision model (text, images), `/openai/v1/systemone` only | no |

**The page contradicts itself on `llm-qwen38-27b`:** 262,144 tokens in the model table, 32,768 in
the deployment table and under capabilities. Wikimedia's
[deployment settings](https://github.com/wikimedia/operations-deployment-charts/blob/master/helmfile.d/ml-services/llm/values-ml-serve-eqiad.yaml)
say 262,144 (read 2026-12-19). We have not tried a long prompt.

**`llm-qwen36-27b` may be retired; this is second-hand.** The citation checker below reports that
Wikimedia's ML team asked it in October 2026 to move to `llm-qwen38-27b` so the older model can be
retired. We found no statement by Wikimedia itself (checked 2026-12-19): wikitech doesn't mention it,
and Wikimedia still upgraded the model's server on 2026-11-12. Ask the ML team before relying on it.

### What each is good at

Thin evidence, read 2026-12-19: small samples, few tasks, mostly other people's runs. Wikimedia
publishes speed benchmarks, not task quality. Test on your own examples first.

| Model | Good at | Weak at |
|---|---|---|
| `llm-qwen3-14b` | speed under load: about twice the requests per second of the 27B models [S]; simple labels, if every category is defined in the prompt [E] | below the 27B on most of our classification tasks; worse in batches of more than about 10 items [E] |
| `llm-qwen36-27b` | extraction to JSON, short descriptions, citation templates, talk-page summaries (one or a few examples each) [F] | article quality grades, neutrality as a final verdict [F]; made-up quotes when asked to extract them [E] |
| `llm-qwen38-27b` | on citation checks equal to 3.6 within noise (81.8% vs 79.0% on "does the source support this, yes or no") [C] | which kind of failure it is: 47.5% exact; says "source unavailable" when it isn't [C] |
| `llm-gpt-oss-safeguard-20b` | a verdict against a written rule: 66.9% exact on the same citations, clearly above Qwen3.8; catches 94% of bad ones [C] | false alarms: flags 39% of good citations, against 25% for Qwen3.8 [C]. Made for safety policies; not a general writer |
| `llm-clef-flash` | many fixed questions at once, with probabilities, in about 0.15 s; also images [F] | no explanation or text. No independent quality figures found |
| `llm-clef-omni` | the same with longer input (64K) [wikitech] | the same. New since December 2026 |

[C] [citation checker, 181 citations, 2026-10-21](https://github.com/alex-o-748/citation-checker-script/blob/main/docs/liftwing-qwen36-vs-qwen38-2026-10-21.md) ·
[F] [fuzheado's LiftWing references](https://github.com/fuzheado/Wikipedia-AI-Skills/tree/main/.claude/skills/wikimedia-ml-services/references) ·
[S] [Wikimedia's speed benchmarks, October 2026](https://github.com/wikimedia/machinelearning-liftwing-inference-services/tree/main/benchmarks/results) ·
[E] [our evaluation, August 2026](../liftwing-evaluation.md), partly scored against labels made by a model

**Should the default move?** Open, Lodewijk's decision. In one trial `llm-qwen3-14b` was weak on
form checks. A follow-up comparison is planned in
[wiki-polis issue 737](https://github.com/lgelauff/wiki-polis/issues/737); it has not been run. It
covers checks on short statements only, so it cannot settle the default for extraction or long text.

## Two surfaces, two different limits — do not confuse them

| Surface | Limit |
|---|---|
| LiftWing `llm-*` models (`/service/lw/inference/…`) | **100 requests/hour anonymous**, one budget shared by all `llm-*` models |
| The same, from Cloud VPS or Toolforge | "effectively unlimited" |
| The wider `api.wikimedia.org` gateway | different, higher — see the API Gateway docs |

Conflating them produces a job that plans against the wrong ceiling.

## The rate limit is the design constraint, not a detail

**100 requests/hour is a hard floor.** It is not a number to route around; it determines the
shape of the job:

- A pass needing more than 100 requests **is an overnight run on hague**, not an afternoon one; from
  about 5,000 it becomes a Toolforge job (next section).
- **Batch items per request.** The cap is on *requests*, not tokens — putting 20 items in one
  prompt costs one request. This is the single largest lever on throughput.
- **Measure the error rate every pass.** A silently truncated batch looks like success.

Check headroom before launching:

```bash
python3 "${AGENT_TOOLING_ROOT}/scripts/rate_budget.py" --status   # headroom + who used it
```

The budget is **enforced, not remembered** — the script tracks it, so do not rely on knowing
the current count.

## Batches: three sizes

| Size | Where |
|---|---|
| Well under 100 calls per hour | locally or on hague |
| Up to about 5,000 calls in a batch | **on hague, at night**, under the shared 100 per hour. Save each answer and resume by id. ADR-02 schedules it |
| From about 5,000 calls, or when several projects need it | **one Toolforge job**. ADR-03 has the plan for a general runner, which **doesn't exist yet** and is built on Lodewijk's word |

Count the nights before choosing the middle row: our client paces at 90 calls per hour, so a
10-hour night is about 900 calls and 5,000 calls take about six nights.

The 100 per hour is shared by all sessions on the same address, so count the others too.
`rate_budget.py --status` shows only the machine it runs on.

**Toolforge is exempt from the cap** (checked 2026-12-19). The LiftWing page lists it as
"Effectively unlimited" and recommends it for a higher limit; the
[robot policy](https://wikitech.wikimedia.org/wiki/Robot_policy) exempts bots there but reserves the
right to limit or block one that threatens stability. Our own evidence is in
[`liftwing-evaluation.md`](../liftwing-evaluation.md#what-it-costs-and-what-you-get) (August 2026)
and in `feedback/liftwing.md`, entry 2026-08-14 (gitignored, so only in the main checkout).

**How, until the general runner exists:** the worked example is the benchmark suite's runbook in [`liftwing-bench-suite.md`](liftwing-bench-suite.md), section 8: one
file, a small smoke run first, then the Jobs framework.

Limits on Toolforge:

- **Agents don't SSH.** ADR-03 (the Toolforge director) prepares the job; Lodewijk launches it.
- **Stay at or below 2 requests per second**, the rate we have tested. The public models also serve
  live users, and the page says large batches take capacity from them. Its separate `llm-batch`
  copies are internal and not reachable from Toolforge. For a much larger job, ask the ML team first.
- **The 15-minute pause after a 5xx applies there too.** The exemption covers rate limits, not a
  failing service. A job with its own HTTP client must build the pause in, as `liftwing_suite.py`
  does. With `llm_provider.py`, set `AGENT_RATE_DISABLE=1` (no local bucket) and
  `AGENT_RATE_WAIT=1` (wait out a pause).
- **Copy the outputs off when the job ends.** Toolforge never counts as a kept copy
  ([`storage-rules.md`](../storage-rules.md)).
- **Only public or synthetic text. Never participant data**, cleaned or not.
- **Only Wikimedia-related work**, under the
  [Cloud Services terms](https://wikitech.wikimedia.org/wiki/Wikitech:Cloud_Services_Terms_of_use).
  Public text from elsewhere needs Lodewijk's decision first.

## After a server error (5xx): 15 minutes' pause

`llm_provider.py` never retries a LiftWing 5xx quickly. The call fails at once with
`ServicePaused`, and every process on this machine is refused, without sending a request, until
15 minutes have passed (longer if `Retry-After` says so). `rate_budget.py --status` shows the pause.

- **To wait instead of failing:** `AGENT_RATE_WAIT=1`. The call sleeps the pause out and then
  retries, so with the default two retries it can block for 30 minutes (45 if it starts during a
  pause). For unattended runs only.
- **In a batch script:** stop on `llm_provider.is_refusal(exc)`; every later item would be refused
  too. `ServicePaused` is a subclass of `RateBudgetExceeded`.
- **`AGENT_RATE_DISABLE=1`** turns off the request budget, not the pause.
- **Your own HTTP client is not covered.** It neither sees nor sets the pause.

Source: the [robot policy](https://wikitech.wikimedia.org/wiki/Robot_policy) (read 2026-12-19) asks
crawlers to pause for at least 15 minutes after a 5xx. The sentence stands under "Rules for other
resources" (Gerrit, Phabricator and the like); its API section has no 5xx rule. Applying it to
LiftWing is our cautious reading.

## What it cannot do — design around it, don't discover it at 3am

- **No tool calling through `llm_provider.py`.** The general-purpose models do accept a `tools`
  array (same page), but the script doesn't send one.
- **No JSON mode documented.** Ask for JSON in the prompt and parse defensively; expect prose wrappers
  and occasional truncation.
- Reasoning-heavy work is a poor fit. Use it for mechanical passes.

## What to use it for

- Bulk classification, extraction, scoring, validation.
- Any large mechanical pass where a frontier model would be wasteful.
- **Privacy-preferable default for wiki content** — WMF-hosted, so wiki text stays within
  Wikimedia infrastructure rather than going to a third-party host.

Not for: judgment calls, anything needing tools, anything where a wrong answer is expensive
and hard to detect.

## Choosing it over the alternatives

| Situation | Choice |
|---|---|
| Bulk mechanical pass over wiki content | **LiftWing**; where it runs depends on the size, see above |
| Bulk mechanical pass over non-wiki content | LiftWing is acceptable, not necessarily best; see the Toolforge limits |
| Needs JSON mode, real reasoning, or tools (without writing a tool loop for LiftWing) | A frontier model |
| Local-only, no data may leave the machine | Ollama (see `write-in-my-voice`'s design) |

## Log what you learn

Per-provider feedback goes in `agent-tooling/feedback/<provider>.md`. LiftWing's quirks are
worth recording — a batch that fails silently at item 17 is exactly the kind of thing that
costs an hour twice.

## Before a user study

Ask. Any LLM involved in a study is a methodology decision, not an implementation detail.
