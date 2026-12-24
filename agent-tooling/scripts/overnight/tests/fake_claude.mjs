#!/usr/bin/env node
// Stands in for the claude command in launcher tests. FAKE_MODE picks the behaviour. Uses no tokens.
import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
const mode = process.env.FAKE_MODE, dir = process.env.FAKE_DIR;
fs.appendFileSync(path.join(dir, 'args.jsonl'), JSON.stringify(process.argv.slice(2)) + '\n');
const emit = o => console.log(JSON.stringify(o));
const message = (id, n) => emit({ type: 'assistant', message: { id, usage: { input_tokens: 10, output_tokens: 0, cache_creation_input_tokens: n - 10, cache_read_input_tokens: 9e9 } } });
const result = (tokens, usd, more = {}) => emit({ type: 'result', subtype: 'success', is_error: false, api_error_status: null, total_cost_usd: usd,
  modelUsage: { m: { inputTokens: tokens, outputTokens: 0, cacheCreationInputTokens: 0, cacheReadInputTokens: 9e9 } }, ...more });
const sleep = ms => new Promise(r => setTimeout(r, ms));
if (mode === 'done') { message('a', 100); message('a', 100); fs.writeFileSync(path.join(dir, 'DONE'), ''); result(500, 1); }
if (mode === 'runaway') {   // ignores SIGTERM and has a child process, which must die too
  process.on('SIGTERM', () => {});
  const c = spawn('sleep', ['300']); fs.writeFileSync(path.join(dir, 'child.pid'), String(c.pid));
  for (let i = 0; ; i++) { message('m' + i, 300); await sleep(50); }
}
if (mode === 'slow') { message('a', 400); await sleep(60_000); }
if (mode === 'idle') result(100, 0.1);
if (mode === 'progress') { fs.appendFileSync(path.join(dir, 'status.md'), 'x\n'); result(300, 0.1); }
if (mode === 'quota') result(100, 0.1, { is_error: true });
if (mode === 'budget') result(100, 9.99, { subtype: 'error_max_budget_usd', is_error: true });
