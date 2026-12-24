# Overnight launcher (Claude rounds with hard limits)

`run_package.mjs` runs one package as headless `claude -p` rounds and enforces the limits itself: tokens, dollars
(`--max-budget-usd`) and hours. Spend is kept in `<out>/<package>/spent.json`, so a restart never resets it.
Exit codes: 0 done, 3 limit reached, 4 stop time, 5 quota/API/start error, 6 two rounds without progress, 2 usage.

Use: copy `run_package.mjs` and a `limits.json` (see `limits.example.json`) into the run's `/in/scripts/`, put the
briefs in `/in/briefs/` (`COMMON.md` plus one per package), then
`node /in/scripts/run_package.mjs --package H1 --in /in --out /out --stop-at <ISO time> -- <permission option>`.
The permission option is the operator's choice and deliberately not in the script. Never delete `spent.json`.

What the launcher does NOT enforce: "write only under <out>" is an instruction in the prompt, and network, file and
permission limits come only from the cage (container) and the permission option the operator passes. Run it inside the cage.
`--stop-at` must carry a zone (`2026-12-25T07:00+01:00` or `...Z`); anything else is refused. If a launcher was killed
hard and its claude still runs, a restart refuses with exit 7 until that process group (in `child.pgid`) is stopped; the
orphan is still bounded by claude's own `--max-budget-usd`.

Tests use a fake `claude` and no tokens: `node --test tests/launcher.test.mjs`.
Checked with the fake only: every new machine needs one real run with a very low limit that is seen to stop.

Origin: DDR-00's dp launcher (21 Dec 2026, 9/9 tests), made project-neutral by AAA-00 (24 Dec 2026).
