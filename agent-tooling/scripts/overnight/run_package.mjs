// Runs one overnight package as headless Claude rounds, with hard limits kept here, not in the brief.
// Usage: node run_package.mjs --package H1 --out <dir> --in <dir> [--claude <path>] [--stop-at <ISO time>] [-- <extra claude args>]
// Limits come from limits.json beside this script (copy both into the run's /in/scripts/); its optional "queue" names the queue in the prompt.
// Origin: DDR-00's dp-winter launcher (21 Dec 2026), made project-neutral by AAA-00. The extra arguments (permission mode) are the operator's choice.
// Tokens = input + output + cache writes, without cache reads. The spend is kept in <out>/<package>/spent.json, so a
// restart does not reset it. Exit: 0 done, 3 limit reached, 4 stop time, 5 quota or API error, 6 too many dead rounds, 2 usage,
// 7 a claude from an earlier launcher is still running (its process group is in <out>/<package>/child.pgid).
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';

const argv = process.argv.slice(2);
const split = argv.indexOf('--');
const own = split < 0 ? argv : argv.slice(0, split);
const extra = split < 0 ? [] : argv.slice(split + 1);
const arg = name => { const i = own.indexOf(name); return i < 0 ? null : own[i + 1]; };
const usage = text => { console.error(`run_package: ${text}`); process.exit(2); };

const name = arg('--package'), claude = arg('--claude') ?? 'claude';
if (!name || !arg('--out') || !arg('--in')) usage('--package, --out and --in are required');
const limits = JSON.parse(fs.readFileSync(path.join(import.meta.dirname, 'limits.json'), 'utf8'));
const limit = limits.packages[name] ?? usage(`no limits for ${name}`);
for (const key of ['tokens', 'usd', 'hours']) if (!(limit[key] > 0)) usage(`limits.json: ${name}.${key} must be above 0`);
if (extra.some(a => /^--(max-budget-usd|model|output-format|disallowed-?[tT]ools)/.test(a))) usage('that option is set by this script');
const dir = path.join(path.resolve(arg('--out')), name);
fs.mkdirSync(dir, { recursive: true });
const ledgerFile = path.join(dir, 'spent.json');
const ledger = fs.existsSync(ledgerFile) ? JSON.parse(fs.readFileSync(ledgerFile, 'utf8'))
  : { package: name, tokens: 0, usd: 0, rounds: [] };
const save = () => { fs.writeFileSync(`${ledgerFile}.tmp`, JSON.stringify(ledger, null, 2)); fs.renameSync(`${ledgerFile}.tmp`, ledgerFile); };
const say = text => { const line = `${new Date().toISOString()} ${name} ${text}`; console.log(line); fs.appendFileSync(path.join(dir, 'launcher.log'), line + '\n'); };
const fresh = u => (u.input_tokens ?? 0) + (u.output_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0);
if (arg('--stop-at') && !/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:\d\d)$/.test(arg('--stop-at')))
  usage('--stop-at needs a full time with a zone, e.g. 2026-12-25T07:00+01:00');
const stopAt = Math.min(Date.now() + limit.hours * 3_600_000, arg('--stop-at') ? Date.parse(arg('--stop-at')) : Infinity);
if (Number.isNaN(stopAt)) usage('--stop-at is not a time');

let current = null;
// A claude left running by a launcher that was killed hard: never start a second one beside it.
const pgidFile = path.join(dir, 'child.pgid');
if (fs.existsSync(pgidFile)) {
  const pgid = Number(fs.readFileSync(pgidFile, 'utf8'));
  let alive = false; try { process.kill(-pgid, 0); alive = true; } catch { /* gone */ }
  if (alive) {
    // Show what runs under that group, so the operator can tell an orphaned claude from an unrelated process with a reused number.
    const ps = spawnSync('ps', ['-eo', 'pid=,pgid=,command='], { encoding: 'utf8' }).stdout ?? '';
    const members = ps.split('\n').filter(l => l.trim().split(/\s+/)[1] === String(pgid)).map(l => l.trim()).join(' | ');
    say(`refusing to start: process group ${pgid} from an earlier round is still running: ${members || '(ps showed nothing)'}. `
      + `If that is the orphaned claude, stop the group; if it is unrelated, delete ${pgidFile}. Then restart.`);
    process.exit(7);
  }
  fs.unlinkSync(pgidFile);
}
// A launcher that died mid-round left its running count here: charge it before anything else.
if (ledger.running) {
  ledger.tokens += ledger.running.tokens; ledger.usd += ledger.running.tokens * limits.usdPerMillionIfUnknown / 1e6;
  ledger.rounds.push({ ...ledger.running, stopped: 'launcher died', costKnown: false });
  delete ledger.running; save();
}
const killGroup = signal => { try { process.kill(-current.pid, signal); } catch { /* already gone */ } };
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => { if (current) stopRound('signal'); else process.exit(143); });
let stopRound = () => {};

function round(number) {
  return new Promise(resolve => {
    const usdLeft = limit.usd - ledger.usd, tokensLeft = limit.tokens - ledger.tokens;
    const prompt = `You are package ${name} of the ${limits.queue ?? 'overnight'} queue. Read ${arg('--in')}/briefs/COMMON.md, then ${arg('--in')}/briefs/${name}.md, `
      + `and work until the package is done. Write only under ${dir}. If ${dir}/status.md exists, resume from it.`;
    const child = spawn(claude, ['-p', prompt, '--model', limits.model, '--output-format', 'stream-json', '--verbose',
      '--max-budget-usd', usdLeft.toFixed(2), '--disallowedTools', 'Workflow,WebFetch,WebSearch', ...extra],
      { detached: true, stdio: ['ignore', 'pipe', 'pipe'] });
    current = child;
    if (child.pid) fs.writeFileSync(pgidFile, String(child.pid));
    const log = fs.createWriteStream(path.join(dir, `round-${number}.jsonl`));
    child.stderr.pipe(fs.createWriteStream(path.join(dir, `round-${number}.err`)));
    const seen = new Map();
    let result = null, reason = null;
    const running = () => [...seen.values()].reduce((a, b) => a + b, 0);
    const stop = why => {
      if (reason) return;
      reason = why;
      say(`stopping round ${number}: ${why}`);
      killGroup('SIGTERM');
      setTimeout(() => killGroup('SIGKILL'), limits.killGraceSeconds * 1000).unref();
    };
    stopRound = stop;
    const clock = setInterval(() => {
      ledger.running = { round: number, tokens: running() }; save();
      if (Date.now() >= stopAt) stop('time');
    }, 1000);
    readline.createInterface({ input: child.stdout }).on('line', line => {
      log.write(line + '\n');
      let event; try { event = JSON.parse(line); } catch { return; }
      if (event.type === 'assistant' && event.message?.usage) {
        // One message can arrive in several events with the same id: keep the largest count.
        const id = event.message.id;
        seen.set(id, Math.max(seen.get(id) ?? 0, fresh(event.message.usage)));
        if (running() >= tokensLeft) stop('tokens');
      } else if (event.type === 'result') result = event;
    });
    let failed = null;
    child.on('error', error => { failed = error.message; finish(127); });
    child.on('close', finish);
    let finished = false;
    function finish(code) {
      if (finished) return;
      finished = true;
      clearInterval(clock); log.end(); current = null;
      try { fs.unlinkSync(pgidFile); } catch { /* not written */ }
      const counted = running();
      const reported = result ? Object.values(result.modelUsage ?? {}).reduce((a, m) =>
        a + (m.inputTokens ?? 0) + (m.outputTokens ?? 0) + (m.cacheCreationInputTokens ?? 0), 0) : 0;
      // The result line includes subagents the stream may not show. Without one, price the count high rather than low.
      const tokens = Math.max(counted, reported);
      const usd = result?.total_cost_usd ?? tokens * limits.usdPerMillionIfUnknown / 1e6;
      ledger.tokens += tokens; ledger.usd += usd;
      const entry = { round: number, code, stopped: reason, subtype: result?.subtype ?? null, isError: result?.is_error ?? null,
        apiError: result?.api_error_status ?? null, tokens, usd: Number(usd.toFixed(2)), costKnown: result?.total_cost_usd != null, failed };
      ledger.rounds.push(entry); delete ledger.running; save();
      say(`round ${number} ended ${JSON.stringify(entry)}`);
      resolve(entry);
    }
  });
}

const done = () => fs.existsSync(path.join(dir, 'DONE'));
const end = (code, text) => { save(); say(`${text}; total ${ledger.tokens} tokens, $${ledger.usd.toFixed(2)}`); process.exit(code); };
const progress = () => { try { return fs.readFileSync(path.join(dir, 'status.md'), 'utf8'); } catch { return ''; } };
let dead = 0;
say(`limits: ${limit.tokens} tokens, $${limit.usd}, until ${new Date(stopAt).toISOString()}`);
for (;;) {
  if (done()) end(0, 'done');
  if (ledger.tokens >= limit.tokens || ledger.usd >= limit.usd - 0.01) end(3, 'limit reached');
  if (Date.now() >= stopAt) end(4, 'stop time reached');
  if (dead >= 2) end(6, 'two rounds in a row without progress in status.md');
  const before = progress();
  const entry = await round(ledger.rounds.length + 1);
  if (entry.stopped === 'signal') end(143, 'stopped by a signal');
  if (entry.stopped === 'time') end(4, 'stop time reached');
  if (entry.stopped === 'tokens' || /budget/.test(entry.subtype ?? '')) end(3, 'limit reached');
  if (entry.apiError || entry.failed || entry.isError) end(5, `API, quota or start error: ${entry.apiError ?? entry.failed ?? entry.subtype}`);
  dead = done() || progress() !== before ? 0 : dead + 1;
}
