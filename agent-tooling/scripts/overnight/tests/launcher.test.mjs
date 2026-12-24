// node --test launcher.test.mjs     (no tokens, no network)
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';

const here = import.meta.dirname;
function setup(limit = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'launch-'));
  fs.copyFileSync(path.join(here, '../run_package.mjs'), path.join(root, 'run_package.mjs'));
  fs.writeFileSync(path.join(root, 'limits.json'), JSON.stringify({ model: 'test-model', killGraceSeconds: 1, usdPerMillionIfUnknown: 16,
    packages: { T1: { tokens: 1000, usd: 10, hours: 1, ...limit } } }));
  const dir = path.join(root, 'out/T1');
  fs.mkdirSync(dir, { recursive: true });
  return { root, dir };
}
function run({ root, dir }, mode, args = [], onStart) {
  return new Promise(resolve => {
    const child = spawn(process.execPath, [path.join(root, 'run_package.mjs'), '--package', 'T1', '--out', path.join(root, 'out'), '--in', '/in',
      '--claude', path.join(here, 'fake_claude.mjs'), ...args], { env: { ...process.env, FAKE_MODE: mode, FAKE_DIR: dir }, stdio: 'ignore' });
    onStart?.(child);
    child.on('exit', code => {
      const file = path.join(dir, 'spent.json');
      resolve({ code, spent: fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')) : null });
    });
  });
}
const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };
const until = async check => { for (let i = 0; i < 100 && !check(); i++) await new Promise(r => setTimeout(r, 100)); assert.ok(check()); };

test('a finished package ends with 0 and the reported total, cache reads left out', async () => {
  const s = setup(); const { code, spent } = await run(s, 'done');
  assert.equal(code, 0); assert.equal(spent.tokens, 500); assert.equal(spent.usd, 1);
});
test('a runaway round is killed at the token limit, with its child processes', async () => {
  const s = setup(); const { code, spent } = await run(s, 'runaway');
  assert.equal(code, 3); assert.ok(spent.tokens >= 1000); assert.equal(spent.rounds[0].stopped, 'tokens');
  const pid = Number(fs.readFileSync(path.join(s.dir, 'child.pid'), 'utf8'));
  await until(() => !alive(pid));
});
test('a restart does not reset the limit', async () => {
  const s = setup(); await run(s, 'runaway');
  const { code, spent } = await run(s, 'done');
  assert.equal(code, 3); assert.equal(spent.rounds.length, 1);
});
test('a launcher killed mid-round is charged for that round on restart', async () => {
  const s = setup();
  await run(s, 'slow', [], async child => { await until(() => { try { return JSON.parse(fs.readFileSync(path.join(s.dir, 'spent.json'), 'utf8')).running?.tokens === 400; } catch { return false; } }); child.kill('SIGKILL'); });
  // The orphaned claude outlives the launcher: a restart must refuse, not start a second one beside it.
  const pgid = Number(fs.readFileSync(path.join(s.dir, 'child.pgid'), 'utf8'));
  assert.ok(alive(pgid));
  assert.equal((await run(s, 'done')).code, 7);
  assert.match(fs.readFileSync(path.join(s.dir, 'launcher.log'), 'utf8'), new RegExp(`process group ${pgid} .*fake_claude`));
  process.kill(-pgid, 'SIGKILL'); await until(() => !alive(pgid));
  const { spent } = await run(s, 'done');
  assert.equal(spent.tokens, 900); assert.equal(spent.rounds[0].stopped, 'launcher died');
});
test('SIGTERM stops the round and records it', async () => {
  const s = setup();
  const { code, spent } = await run(s, 'slow', [], async child => { await until(() => fs.existsSync(path.join(s.dir, 'spent.json'))); child.kill('SIGTERM'); });
  assert.equal(code, 143); assert.equal(spent.tokens, 400); assert.equal(spent.rounds[0].stopped, 'signal');
});
test('the stop time ends a running round', async () => {
  const s = setup(); const { code } = await run(s, 'slow', ['--stop-at', new Date(Date.now() + 2500).toISOString()]);
  assert.equal(code, 4);
});
test('a stop time without a zone is refused', async () => {
  assert.equal((await run(setup(), 'done', ['--stop-at', '2026-12-25T07:00'])).code, 2);
  assert.equal((await run(setup(), 'done', ['--stop-at', '2026-12-25'])).code, 2);
  assert.equal((await run(setup(), 'done', ['--stop-at', '2099-12-25T07:00+01:00'])).code, 0);
});
test('two rounds without progress stop the package; rounds with progress go on until the limit', async () => {
  const idle = await run(setup(), 'idle');
  assert.equal(idle.code, 6); assert.equal(idle.spent.rounds.length, 2);
  const busy = await run(setup(), 'progress');
  assert.equal(busy.code, 3); assert.equal(busy.spent.rounds.length, 4);
});
test('a quota error is not retried', async () => {
  const { code, spent } = await run(setup(), 'quota');
  assert.equal(code, 5); assert.equal(spent.rounds.length, 1);
});
test('claude gets the remaining dollars, no Workflow tool, and the limit cannot be overridden', async () => {
  const s = setup(); const { code } = await run(s, 'budget');
  assert.equal(code, 3);
  const args = JSON.parse(fs.readFileSync(path.join(s.dir, 'args.jsonl'), 'utf8').split('\n')[0]);
  assert.equal(args[args.indexOf('--max-budget-usd') + 1], '10.00');
  assert.match(args[args.indexOf('--disallowedTools') + 1], /Workflow/);
  assert.equal((await run(setup(), 'done', ['--', '--max-budget-usd', '999'])).code, 2);
});
